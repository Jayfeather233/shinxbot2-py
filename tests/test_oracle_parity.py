"""Parity tests driven by raw transcripts from the compiled C++ oracle.

Every file in ``tests/golden/cpp`` is a self-contained scenario: the synthetic
config preset, the exact OneBot events that were POSTed to the isolated C++
reference, and the raw outbound OneBot API calls observed for each event.
The test replays those events through the real Python ``BotRuntime`` with the
matching built-in plugin enabled and an in-process fake OneBot transport.

Comparison is on observable API behaviour only (action + payload).  See
``tools/cpp_oracle/parity.py`` for the two documented normalisation classes:

* transport noise (HTTP method/auth/arrival time) is ignored;
* a small set of scenario-listed, narrow regex rules handles genuinely
  random output (dice) or values that depend on today's date (jrrp);
* the intentional legacy literal-``\\n`` display artifact is repaired to a
  real newline in chat text fields.

Logs, stdout, timestamps and log wording are never compared.  Goldens with a
plugin whose Python package does not exist yet are skipped with an explicit
reason instead of silently passing.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from shinxbot.config import AppConfig  # noqa: E402
from shinxbot.paths import RuntimePaths  # noqa: E402
from shinxbot.runtime import BotRuntime  # noqa: E402
from tools.cpp_oracle.parity import (  # noqa: E402
    canonical_json,
    fake_response,
    normalize_calls,
)

GOLDEN_DIR = Path(__file__).resolve().parent / "golden" / "cpp"
GOLDEN_FILES = sorted(GOLDEN_DIR.glob("*.json"))


class LocalFakeOneBot:
    """In-process OneBot HTTP transport using the shared fake-response spec."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.calls: list[dict[str, Any]] = []
        self.port = 0
        self.host = "127.0.0.1"
        self._runner: web.AppRunner | None = None

    @property
    def api_base(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{action}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, 0)
        await site.start()
        self.port = int(site._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle(self, request: web.Request) -> web.Response:
        action = request.match_info["action"]
        payload: Any
        if request.method == "POST":
            raw = await request.read()
            if raw:
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    payload = raw.decode("utf-8", "replace")
            else:
                payload = {}
        else:
            payload = dict(request.query) if request.query else None
        self.calls.append(
            {
                "method": request.method,
                "action": action,
                "payload": payload,
                "auth": request.headers.get("Authorization"),
                "at": time.monotonic(),
            }
        )
        return web.json_response(fake_response(action, payload, self.spec))


def _plugin_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(f"shinxbot_plugins.{name}") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _load_golden(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


GOLDENS = [(path.stem, _load_golden(path)) for path in GOLDEN_FILES]


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def _settle(
    fake: LocalFakeOneBot,
    before: int,
    *,
    min_calls: int,
    quiet_ms: int,
    timeout_ms: int,
) -> None:
    """Wait for the expected calls, then for a short quiet period."""

    loop = asyncio.get_running_loop()
    start = loop.time()
    # submit_event() already awaits processing for synchronous plugins, so the
    # local replay only needs a short settle window for spawned tasks while
    # still honouring the oracle's expected-call anticipation budget.
    quiet_s = max(1, min(quiet_ms, 150)) / 1000.0
    deadline = start + max(1, timeout_ms) / 1000.0
    last_count = len(fake.calls)
    last_change = start
    while True:
        now = loop.time()
        count = len(fake.calls)
        if count != last_count:
            last_count = count
            last_change = now
        if count - before >= min_calls and now - last_change >= quiet_s:
            return
        if now >= deadline:
            return
        await asyncio.sleep(0.01)


def _format_mismatch(
    index: int,
    name: str,
    expected: list[dict[str, Any]],
    actual: list[dict[str, Any]],
) -> str:
    exp = json.dumps(expected, ensure_ascii=False, indent=2, sort_keys=True)
    act = json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True)
    limit = 5000
    if len(exp) > limit:
        exp = exp[:limit] + "\n… (truncated)"
    if len(act) > limit:
        act = act[:limit] + "\n… (truncated)"
    return (
        f"event[{index}] {name!r} API trace differs\n"
        f"--- oracle (normalized) ---\n{exp}\n"
        f"+++ python (normalized) +++\n{act}"
    )


async def _replay(golden: dict[str, Any], root: Path) -> None:
    plugin = golden["plugin"]
    paths = RuntimePaths.at(root)
    paths.ensure_runtime_dirs()
    _write_json(
        paths.core_data_dir / "plugins.json",
        {"version": 1, "enabled": [plugin], "external": {}},
    )
    config_data = golden.get("config") or {}
    for relative, data in (config_data.get("plugin_config") or {}).items():
        _write_json(paths.plugin_config_dir / relative, data)
    for relative, data in (config_data.get("state") or {}).items():
        _write_json(paths.plugin_data_dir / relative, data)

    fake = LocalFakeOneBot(copy.deepcopy(golden.get("fake") or {}))
    await fake.start()
    config = AppConfig()
    config.bot.timezone = "Asia/Shanghai"
    config.onebot.api_base = fake.api_base
    config.onebot.listen_port = 0
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.access_token = "golden-token"
    config.onebot.request_timeout = 10.0
    config.admin.operators = list(golden.get("operators", [10001]))
    config.recovery.enabled = False
    config.backup.enabled = False

    runtime = BotRuntime(paths, config)
    try:
        await runtime.start()
        try:
            assert plugin in runtime.manager.active, (
                f"plugin {plugin!r} did not load; registry errors: {runtime.manager.errors}"
            )
            # Startup ("Love you!" + get_login_info) is core, not plugin
            # behaviour; the raw startup trace is kept in the golden but not
            # compared here.
            fake.calls.clear()
            failures: list[str] = []
            for event_item, expected_item in zip(
                golden["events"], golden["interactions"], strict=True
            ):
                before = len(fake.calls)
                expect = event_item.get("expect") or {}
                await runtime.submit_event(copy.deepcopy(event_item["payload"]))
                await _settle(
                    fake,
                    before,
                    min_calls=int(expect.get("min_calls", 0)),
                    quiet_ms=int(expect.get("quiet_ms", 300)),
                    timeout_ms=int(expect.get("timeout_ms", 4000)),
                )
                raw_actual = fake.calls[before:]
                actual = normalize_calls(raw_actual, golden.get("normalize"))
                expected = normalize_calls(expected_item["calls"], golden.get("normalize"))
                if actual != expected:
                    failures.append(
                        _format_mismatch(
                            expected_item["index"], expected_item["name"], expected, actual
                        )
                    )
            if failures:
                pytest.fail("\n\n".join(failures))
        finally:
            await runtime.stop()
    finally:
        await fake.stop()


@pytest.mark.parametrize(
    ("scenario_name", "golden"),
    GOLDENS,
    ids=[name for name, _golden in GOLDENS],
)
async def test_oracle_parity(scenario_name: str, golden: dict[str, Any], tmp_path: Path) -> None:
    plugin = golden["plugin"]
    if not _plugin_available(plugin):
        pytest.skip(f"built-in Python plugin package {plugin!r} is not ported yet")
    await _replay(golden, tmp_path)


def test_golden_directory_is_complete_and_well_formed() -> None:
    """Structural checks so a broken capture cannot silently weaken the suite."""

    assert GOLDEN_FILES, "no oracle goldens found"
    seen: set[str] = set()
    for path, (scenario_name, golden) in zip(GOLDEN_FILES, GOLDENS, strict=True):
        assert path.stem == scenario_name == golden["scenario"]
        assert scenario_name not in seen
        seen.add(scenario_name)
        assert golden["schema"] == 1
        assert golden["plugin"]
        assert golden["events"], f"{scenario_name}: no events"
        assert len(golden["events"]) == len(golden["interactions"]), (
            f"{scenario_name}: events/interactions length mismatch"
        )
        for index, (event_item, interaction) in enumerate(
            zip(golden["events"], golden["interactions"], strict=True)
        ):
            assert interaction["index"] == index
            assert interaction["http_status"] == 200, f"{scenario_name}[{index}]"
            assert interaction["timed_out"] is False, f"{scenario_name}[{index}]"
            assert interaction["calls"] or event_item["expect"].get("min_calls", 0) == 0
        for call in golden.get("startup_calls", []):
            assert call["action"] == "get_login_info" or call["action"] == "send_msg"
        # Normalisers must be a supported, explicit list of rules.
        normalize_calls([], golden.get("normalize") or [])
        # Raw calls must be canonicalisable JSON with the recorded synthetic token.
        canonical_json(golden)
