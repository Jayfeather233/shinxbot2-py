#!/usr/bin/env python3
"""Run deterministic plugin scenarios against an isolated C++ oracle build.

This script is copied to the remote build host and executed there with plain
Python 3.11 (standard library only).  It is intentionally conservative about
what it is allowed to touch:

* the oracle binary must live in an *isolated* checkout whose parent directory
  is named ``shinxbot2-py-oracle.<suffix>`` directly under ``/tmp``;
* the production config directory is rejected before any file or process
  operation;
* every scenario gets a brand-new working directory below
  ``<staging>/runs/<scenario>-<pid>-<time>`` with its own freshly generated
  ``config/`` tree (synthetic ids and token only);
* the oracle is started with ``start_new_session=True`` and is always torn
  down with ``os.killpg(proc.pid, ...)`` -- only the process group created
  for that scenario is ever signalled.

The fake OneBot HTTP server is bound to loopback.  No external network calls
are made by the runner itself; scenarios avoid plugin commands that would make
the oracle contact a third-party service.
"""

from __future__ import annotations

import argparse
import copy
import http.server
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from parity import fake_response  # noqa: E402

PRODUCTION_PATHS = (
    Path("/home/jayf/shinxbot2/shinxbot2"),
    Path("/home/jayf/shinxbot2/shinxbot2/config"),
)
ORACLE_PARENT_PREFIX = "shinxbot2-py-oracle."
OPERATOR_IDS = [10001]
BOT_QQ = 10000
TOKEN = "golden-token"
DEFAULT_QUIET_MS = 300
DEFAULT_TIMEOUT_MS = 4000


class Refused(RuntimeError):
    """Raised when a path fails the production/staging safety guard."""


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def validate_repo(raw: str) -> Path:
    repo = Path(raw).expanduser().resolve()
    for forbidden in PRODUCTION_PATHS:
        if repo == forbidden or _is_within(repo, forbidden):
            raise Refused(f"refusing production path: {repo}")
    if repo.name != "repo" or not repo.parent.name.startswith(ORACLE_PARENT_PREFIX):
        raise Refused(
            "refusing to run: --repo must be an isolated copy at "
            f"/tmp/{ORACLE_PARENT_PREFIX}<suffix>/repo (got {repo})"
        )
    if not _is_within(repo, Path("/tmp")):
        raise Refused(f"refusing to run outside /tmp staging: {repo}")
    if not (repo / "build" / "shinxbot").is_file():
        raise Refused(f"oracle binary missing: {repo / 'build' / 'shinxbot'}")
    if not (repo / "lib" / "functions").is_dir():
        raise Refused(f"oracle plugin libraries missing: {repo / 'lib' / 'functions'}")
    if repo == Path("/home/jayf/shinxbot2/shinxbot2"):
        raise Refused("refusing the production instance")
    return repo


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def port_open(port: int, timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


class FakeState:
    def __init__(self, spec: dict[str, Any], origin: float) -> None:
        self.spec = spec
        self.origin = origin
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.next_seq = 1

    def add(self, record: dict[str, Any]) -> int:
        with self.lock:
            seq = self.next_seq
            self.next_seq += 1
            record["seq"] = seq
            record["at_ms"] = round((time.monotonic() - self.origin) * 1000, 1)
            self.calls.append(record)
            return seq

    def count(self) -> int:
        with self.lock:
            return len(self.calls)

    def snapshot(self, start: int = 0) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(self.calls[start:])


def make_handler(state: FakeState):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # silence the fake server
            pass

        def _respond(self, body: Any) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _handle(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            action = parsed.path.lstrip("/")
            payload: Any = None
            if self.command == "POST":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b""
                if raw:
                    try:
                        payload = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        payload = raw.decode("utf-8", "replace")
                # OneBot POST with an empty body is treated like an empty object.
                if payload is None:
                    payload = {}
            else:
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                if query:
                    payload = {key: values[-1] for key, values in query.items()}
            record = {
                "method": self.command,
                "action": action,
                "payload": payload,
                "auth": self.headers.get("Authorization"),
            }
            state.add(record)
            try:
                response = fake_response(action, payload, state.spec)
            except Exception as exc:  # keep the fake server alive for teardown
                response = {"status": "failed", "retcode": 1, "data": None, "error": str(exc)}
            self._respond(response)

        def do_GET(self) -> None:  # noqa: N802 - stdlib hook
            self._handle()

        def do_POST(self) -> None:  # noqa: N802 - stdlib hook
            self._handle()

    return Handler


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def wait_for(predicate, timeout: float, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def wait_quiescent(
    state: FakeState,
    since: int,
    *,
    min_calls: int,
    quiet_ms: int,
    timeout_ms: int,
) -> bool:
    """Wait until at least ``min_calls`` arrived and the trace is quiet."""

    start = time.monotonic()
    quiet_s = max(1, quiet_ms) / 1000.0
    deadline = start + max(1, timeout_ms) / 1000.0
    last_count = state.count()
    last_change = start
    while True:
        now = time.monotonic()
        count = state.count()
        if count != last_count:
            last_count = count
            last_change = now
        if count - since >= min_calls and now - last_change >= quiet_s:
            return True
        if now >= deadline:
            return False
        time.sleep(0.015)


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def post_event(port: int, event: dict[str, Any], timeout: float = 15.0) -> int:
    data = json.dumps(event, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read()
        return int(response.status)


def prepare_workdir(repo: Path, scenario: dict[str, Any], runs_root: Path) -> Path:
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(scenario["name"]))[:80] or "scenario"
    workdir = runs_root / f"{safe_name}-{os.getpid()}-{int(time.time() * 1000)}"
    workdir.mkdir(parents=True, exist_ok=False)

    # Read-only shared plugin libraries; copied resources so any plugin that
    # (re)creates cache directories only touches this run's sandbox.
    os.symlink(repo / "lib", workdir / "lib", target_is_directory=True)
    shutil.copytree(repo / "resource", workdir / "resource", symlinks=False)

    config = workdir / "config"
    core = config / "core"
    core.mkdir(parents=True, exist_ok=True)
    write_json(core / "module_load.json", {"functions": [scenario["plugin"]], "events": []})
    write_json(core / "op_list.json", OPERATOR_IDS)
    write_json(core / "blocklist.json", {})
    write_json(core / "recover.json", {"commands": []})
    # Some constructors open a fixed path relative to their feature directory;
    # make sure that directory exists even when the scenario seeds no file.
    (config / "features" / str(scenario["plugin"])).mkdir(parents=True, exist_ok=True)
    for rel, data in (scenario.get("plugin_config") or {}).items():
        write_json(config / "features" / rel, data)
    for rel, data in (scenario.get("state") or {}).items():
        # The C++ plugins keep their mutable state in config/features as well.
        write_json(config / "features" / rel, data)
    return workdir


def kill_own_group(proc: subprocess.Popen, receive_port: int) -> list[str]:
    """Terminate only the process group started for this scenario."""

    notes: list[str] = []
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        notes.append("SIGTERM")
    except ProcessLookupError:
        notes.append("already-exited")
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            notes.append("SIGKILL")
        except ProcessLookupError:
            notes.append("exited-before-SIGKILL")
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            notes.append("parent-not-reaped")
    # The forked worker may briefly outlive its parent after SIGTERM.  Signal
    # the same private process group again if its reverse port is still open.
    for _ in range(20):
        if not port_open(receive_port, timeout=0.1):
            break
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            notes.append("SIGKILL-group")
        except ProcessLookupError:
            break
        time.sleep(0.1)
    return notes


def run_scenario(repo: Path, scenario: dict[str, Any], runs_root: Path) -> dict[str, Any]:
    name = str(scenario["name"])
    result: dict[str, Any] = {
        "name": name,
        "plugin": scenario.get("plugin"),
        "ok": False,
        "startup_calls": [],
        "interactions": [],
        "timed_out": [],
        "teardown": [],
    }
    origin = time.monotonic()
    state = FakeState(copy.deepcopy(scenario.get("fake") or {}), origin)
    api_port = free_port()
    receive_port = free_port()
    server = Server(("127.0.0.1", api_port), make_handler(state))
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    workdir: Path | None = None
    proc: subprocess.Popen | None = None
    log_file = None
    try:
        workdir = prepare_workdir(repo, scenario, runs_root)
        result["workdir"] = str(workdir)
        config = workdir / "config"
        (config / "port.txt").write_text(f"{api_port} {receive_port} {TOKEN}\n", encoding="utf-8")
        log_path = workdir / "oracle.log"
        log_file = log_path.open("wb")
        env = os.environ.copy()
        env["TZ"] = "Asia/Shanghai"
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [str(repo / "build" / "shinxbot")],
            cwd=str(workdir),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        result["pid"] = proc.pid

        login_seen = wait_for(
            lambda: any(call["action"] == "get_login_info" for call in state.snapshot()),
            timeout=30.0,
        )
        port_ready = wait_for(lambda: port_open(receive_port), timeout=20.0)
        if proc.poll() is not None or not login_seen or not port_ready:
            raise RuntimeError(
                f"oracle did not start: exited={proc.poll()} login={login_seen} port={port_ready}"
            )
        # Let startup notifications (the operator "Love you!" message) land.
        wait_quiescent(state, 0, min_calls=1, quiet_ms=600, timeout_ms=8000)
        result["startup_calls"] = state.snapshot(0)

        for index, item in enumerate(scenario.get("events", [])):
            event = copy.deepcopy(item["payload"])
            expect = item.get("expect") or {}
            min_calls = int(expect.get("min_calls", 0))
            quiet_ms = int(expect.get("quiet_ms", scenario.get("quiet_ms", DEFAULT_QUIET_MS)))
            timeout_ms = int(
                expect.get("timeout_ms", scenario.get("timeout_ms", DEFAULT_TIMEOUT_MS))
            )
            before = state.count()
            started = time.monotonic()
            status = post_event(receive_port, event)
            reached = wait_quiescent(
                state,
                before,
                min_calls=min_calls,
                quiet_ms=quiet_ms,
                timeout_ms=timeout_ms,
            )
            elapsed_ms = round((time.monotonic() - started) * 1000, 1)
            calls = state.snapshot(before)
            # Guard against a very late call overtaking the snapshot boundary.
            # (Nothing is dropped: any extra call shows up in a later slice.)
            timed_out = not reached
            if timed_out:
                result["timed_out"].append(index)
            result["interactions"].append(
                {
                    "index": index,
                    "name": item.get("name", f"event-{index}"),
                    "http_status": status,
                    "elapsed_ms": elapsed_ms,
                    "timed_out": timed_out,
                    "calls": calls,
                }
            )
        result["ok"] = not result["timed_out"]
    except Exception as exc:  # report a structured failure; never hide it
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if proc is not None:
            result["teardown"] = kill_own_group(proc, receive_port)
        if log_file is not None:
            try:
                log_file.flush()
                log_file.close()
            except OSError:
                pass
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)
        if result.get("ok") and workdir is not None and workdir.exists():
            # Keep the sandbox on failures for post-mortem; successful runs
            # leave no config behind that another run could accidentally reuse.
            shutil.rmtree(workdir, ignore_errors=True)
            result["workdir_removed"] = True
        elif workdir is not None and (workdir / "oracle.log").exists():
            try:
                text = (workdir / "oracle.log").read_text(encoding="utf-8", errors="replace")
                result["log_tail"] = text[-2000:]
            except OSError:
                pass
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="isolated oracle checkout (…/repo)")
    parser.add_argument("--scenarios", required=True, help="JSON file with scenario definitions")
    parser.add_argument("--out", required=True, help="where to write raw scenario results")
    parser.add_argument("--only", action="append", default=[], help="scenario name filter")
    args = parser.parse_args(argv)

    try:
        repo = validate_repo(args.repo)
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2

    bundle = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
    scenarios = bundle["scenarios"] if isinstance(bundle, dict) else bundle
    if args.only:
        wanted = set(args.only)
        scenarios = [item for item in scenarios if item["name"] in wanted]
    runs_root = repo.parent / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, Any]] = []
    for scenario in scenarios:
        print(f"[oracle] starting {scenario['name']}", flush=True)
        one = run_scenario(repo, scenario, runs_root)
        print(
            f"[oracle] {scenario['name']}: ok={one.get('ok')} "
            f"events={len(one.get('interactions', []))} "
            f"timed_out={one.get('timed_out')} error={one.get('error', '')}",
            flush=True,
        )
        results.append(one)
    payload = {
        "repo": str(repo),
        "runner_version": 1,
        "results": results,
    }
    out_path = Path(args.out)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
