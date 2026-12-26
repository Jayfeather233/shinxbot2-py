#!/usr/bin/env python3
"""Regenerate the committed C++ oracle goldens from the isolated remote build.

Usage (from the Python project root, with SSH host ``bot`` configured)::

    python tools/cpp_oracle/capture_goldens.py
    python tools/cpp_oracle/capture_goldens.py --only auto114_homo_group --only dice_random_shape
    python tools/cpp_oracle/capture_goldens.py --list

The script copies ``remote_runner.py``, ``parity.py`` and a JSON bundle of the
scenario definitions into the *staging parent* of the isolated oracle checkout
(``/tmp/shinxbot2-py-oracle.<suffix>/``), runs the runner there through SSH,
and copies the raw result back.  Only that staging directory is written on the
remote host.  The production instance at ``/home/jayf/shinxbot2/shinxbot2`` is
never contacted; the path is rejected by both this driver and the remote
runner.

Goldens land in ``tests/golden/cpp/<scenario>.json``.  They keep the raw API
calls (method/action/payload/auth and arrival timing) and the exact synthetic
event payloads that were POSTed to the oracle.  Normalisation is applied only
for comparison in ``tests/test_oracle_parity.py``.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parents[1]
GOLDEN_DIR = PROJECT_ROOT / "tests" / "golden" / "cpp"
DEFAULT_REMOTE_REPO = "/tmp/shinxbot2-py-oracle.rO4m6I/repo"
DEFAULT_SSH_HOST = "bot"
REMOTE_REPO_RE = re.compile(r"^/tmp/shinxbot2-py-oracle\.[A-Za-z0-9]+/repo$")
FORBIDDEN_REMOTE_PREFIXES = ("/home/",)

sys.path.insert(0, str(HERE))
from scenarios import SCENARIOS  # noqa: E402


def validate_remote_repo(raw: str) -> str:
    value = raw.rstrip("/")
    for forbidden in FORBIDDEN_REMOTE_PREFIXES:
        if value.startswith(forbidden):
            raise SystemExit(f"refusing remote path outside /tmp staging: {value}")
    if not REMOTE_REPO_RE.match(value):
        raise SystemExit(
            "refusing remote repo path: expected an isolated copy at "
            f"/tmp/shinxbot2-py-oracle.<suffix>/repo, got {value!r}"
        )
    return value


def run_checked(
    command: list[str], *, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess:
    print("+", " ".join(shlex.quote(part) for part in command), flush=True)
    completed = subprocess.run(command, input=input_bytes, capture_output=True)
    if completed.stdout:
        sys.stdout.write(completed.stdout.decode("utf-8", "replace"))
        sys.stdout.flush()
    if completed.stderr:
        sys.stderr.write(completed.stderr.decode("utf-8", "replace"))
        sys.stderr.flush()
    if completed.returncode != 0:
        raise SystemExit(f"command failed with exit code {completed.returncode}: {command[0]}")
    return completed


def build_golden(
    scenario: dict[str, Any], result: dict[str, Any], captured_at: str
) -> dict[str, Any]:
    interactions: list[dict[str, Any]] = []
    for raw in result.get("interactions", []):
        interactions.append(
            {
                "index": raw["index"],
                "name": raw["name"],
                "http_status": raw["http_status"],
                "elapsed_ms": raw["elapsed_ms"],
                "timed_out": raw["timed_out"],
                "calls": raw["calls"],
            }
        )
    return {
        "schema": 1,
        "scenario": scenario["name"],
        "plugin": scenario["plugin"],
        "description": scenario["description"],
        "captured_at": captured_at,
        "captured_on": captured_at[:10],
        "oracle": {
            "kind": "isolated compiled C++ reference (fresh sandbox cwd per scenario)",
            "remote_repo_tail": "/".join(Path(result.get("repo", DEFAULT_REMOTE_REPO)).parts[-3:]),
            "runner_version": 1,
        },
        "operators": [10001],
        "bot_qq": 10000,
        "config": {
            "plugin_config": scenario.get("plugin_config", {}),
            "state": scenario.get("state", {}),
        },
        "fake": scenario.get("fake", {}),
        "normalize": scenario.get("normalize", []),
        "excluded": scenario.get("excluded", ""),
        "events": scenario["events"],
        "startup_calls": result.get("startup_calls", []),
        "interactions": interactions,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--ssh-host", default=DEFAULT_SSH_HOST)
    parser.add_argument("--remote-repo", default=DEFAULT_REMOTE_REPO)
    parser.add_argument("--only", action="append", default=[], help="scenario name (repeatable)")
    parser.add_argument("--list", action="store_true", help="list scenario names and exit")
    parser.add_argument("--golden-dir", default=str(GOLDEN_DIR))
    args = parser.parse_args(argv)

    remote_repo = validate_remote_repo(args.remote_repo)
    if args.list:
        for item in SCENARIOS:
            print(f"{item['name']}\t{item['plugin']}\t{len(item['events'])} events")
        return 0

    by_name = {item["name"]: item for item in SCENARIOS}
    if args.only:
        unknown = [name for name in args.only if name not in by_name]
        if unknown:
            raise SystemExit(f"unknown scenario(s): {', '.join(unknown)}")
        selected = [by_name[name] for name in args.only]
    else:
        selected = list(SCENARIOS)

    staging = remote_repo.rsplit("/repo", 1)[0]
    bundle = {"scenarios": selected}
    with tempfile.TemporaryDirectory(prefix="shinxbot-oracle-capture-") as tmp:
        tmp_dir = Path(tmp)
        bundle_file = tmp_dir / "bundle.json"
        bundle_file.write_text(
            json.dumps(bundle, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        result_file = tmp_dir / "result.json"

        for local_name in ("remote_runner.py", "parity.py", "bundle.json"):
            local_path = bundle_file if local_name == "bundle.json" else HERE / local_name
            remote_path = f"{staging}/{local_name}"
            run_checked(["scp", local_path.as_posix(), f"{args.ssh_host}:{remote_path}"])

        remote_cmd = (
            f"python3 {shlex.quote(staging + '/remote_runner.py')} "
            f"--repo {shlex.quote(remote_repo)} "
            f"--scenarios {shlex.quote(staging + '/bundle.json')} "
            f"--out {shlex.quote(staging + '/capture_result.json')}"
        )
        run_checked(["ssh", args.ssh_host, remote_cmd])
        run_checked(
            [
                "scp",
                f"{args.ssh_host}:{staging}/capture_result.json",
                result_file.as_posix(),
            ]
        )
        payload = json.loads(result_file.read_text(encoding="utf-8"))

    golden_dir = Path(args.golden_dir)
    golden_dir.mkdir(parents=True, exist_ok=True)
    captured_at = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    failures: list[str] = []
    results = payload.get("results", [])
    for result in results:
        name = result.get("name", "<unknown>")
        if not result.get("ok") or result.get("error"):
            failures.append(name)
            print(
                f"CAPTURE FAILED {name}: ok={result.get('ok')} "
                f"timed_out={result.get('timed_out')} error={result.get('error', '')}",
                file=sys.stderr,
            )
            if result.get("log_tail"):
                print(result["log_tail"], file=sys.stderr)
            continue
        scenario = by_name[name]
        golden = build_golden(scenario, result, captured_at)
        destination = golden_dir / f"{name}.json"
        destination.write_text(
            json.dumps(golden, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        call_count = sum(len(item["calls"]) for item in golden["interactions"])
        try:
            shown_path = destination.relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            shown_path = str(destination)
        print(f"wrote {shown_path}: {len(golden['events'])} events, {call_count} API calls")
    if failures:
        print(f"{len(failures)} scenario(s) failed: {', '.join(failures)}", file=sys.stderr)
        return 1
    print(f"captured {len(results)} scenario(s) from isolated oracle into {golden_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
