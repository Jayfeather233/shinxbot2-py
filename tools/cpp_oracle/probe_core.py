"""Run the isolated, freshly built C++ reference against a fake OneBot server.

This script is intentionally dependency-free: the remote build host only needs
the standard library.  It must only be pointed at a copied oracle checkout,
never at the live production directory.
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakeState:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.lock = threading.Lock()
        self.next_id = 5000

    def add(self, record: dict) -> None:
        with self.lock:
            self.calls.append(record)


def make_handler(state: FakeState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):  # silence
            pass

        def _respond(self, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            action = self.path.lstrip("/")
            state.add(
                {
                    "method": "GET",
                    "action": action,
                    "payload": None,
                    "auth": self.headers.get("Authorization"),
                }
            )
            if action == "get_login_info":
                self._respond(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "data": {"user_id": 10000, "nickname": "OracleBot"},
                    }
                )
            elif action == "get_friend_list":
                self._respond({"status": "ok", "retcode": 0, "data": []})
            else:
                self._respond({"status": "ok", "retcode": 0, "data": None})

        def do_POST(self):
            action = self.path.lstrip("/")
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                payload = raw.decode("utf-8", "replace")
            state.add(
                {
                    "method": "POST",
                    "action": action,
                    "payload": payload,
                    "auth": self.headers.get("Authorization"),
                }
            )
            if action == "send_msg":
                state.next_id += 1
                self._respond({"status": "ok", "retcode": 0, "data": {"message_id": state.next_id}})
            elif action == "get_group_member_info":
                user_id = int(payload.get("user_id", 0))
                group_id = int(payload.get("group_id", 0))
                self._respond(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "data": {
                            "user_id": user_id,
                            "group_id": group_id,
                            "nickname": f"nick{user_id}",
                            "card": f"card{user_id}",
                            "role": "admin" if user_id == 20001 else "member",
                        },
                    }
                )
            elif action == "get_stranger_info":
                user_id = int(payload.get("user_id", 0))
                self._respond(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "data": {"user_id": user_id, "nickname": f"nick{user_id}"},
                    }
                )
            else:
                self._respond({"status": "ok", "retcode": 0, "data": {"message_id": state.next_id}})

    return Handler


def wait_for(predicate, timeout: float = 30.0, interval: float = 0.05) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def post_event(port: int, event: dict) -> int:
    data = json.dumps(event, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        return response.status


def message_event(text: str, *, uid: int, gid: int = 0, mid: int = 1) -> dict:
    event = {
        "post_type": "message",
        "message_type": "group" if gid else "private",
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }
    if gid:
        event["group_id"] = gid
    return event


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo")
    args = parser.parse_args()
    repo = Path(args.repo).resolve()
    if repo == Path("/home/jayf/shinxbot2/shinxbot2").resolve():
        raise SystemExit("refusing to run against the live production directory")
    if not (repo / "build" / "shinxbot").is_file():
        raise SystemExit(f"oracle binary missing in {repo}")
    api_port = free_port()
    receive_port = free_port()
    state = FakeState()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", api_port), make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    (repo / "config" / "core").mkdir(parents=True, exist_ok=True)
    (repo / "config" / "port.txt").write_text(
        f"{api_port} {receive_port} oracle-token\n", encoding="utf-8"
    )
    (repo / "config" / "core" / "op_list.json").write_text("[10001]\n", encoding="utf-8")
    log_path = repo / "oracle-core-output.log"
    out = log_path.open("wb")
    proc = subprocess.Popen(
        [str(repo / "build" / "shinxbot")],
        cwd=str(repo),
        stdout=out,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    results: list[dict] = []
    try:
        login_seen = wait_for(
            lambda: any(call["action"] == "get_login_info" for call in state.calls), timeout=30
        )
        port_ready = wait_for(lambda: _port_open(receive_port), timeout=15)
        if not (login_seen and port_ready):
            raise RuntimeError(f"oracle did not start: login={login_seen} port={port_ready}")
        # Startup sends "Love you!" to operators.
        time.sleep(0.3)
        with state.lock:
            startup = list(state.calls)
        results.append({"name": "startup", "calls": startup})

        def run(name: str, event: dict, wait_calls: int = 1) -> None:
            with state.lock:
                before = len(state.calls)
            status = post_event(receive_port, event)
            wait_for(lambda: len(state.calls) >= before + wait_calls, timeout=2.0)
            time.sleep(0.08)
            with state.lock:
                new_calls = list(state.calls[before:])
                state.calls.clear()
            results.append({"name": name, "status": status, "calls": new_calls})

        run("op_progress", message_event("bot.progress", uid=10001))
        run("op_list_module", message_event("bot.list_module", uid=10001))
        run("op_help_private", message_event("bot.op_help", uid=10001))
        run("public_help_private", message_event("bot.help", uid=10001))
        run("unauthorized_off", message_event("bot.off", uid=20002), wait_calls=0)
        run("off", message_event("bot.off", uid=10001))
        run("message_while_off", message_event("bot.progress", uid=10001), wait_calls=0)
        run("on", message_event("bot.on", uid=10001))
        run("group_help_public", message_event("bot.help", uid=20002, gid=30001))
        run("group_op_help_not_private", message_event("bot.op_help", uid=10001, gid=30001))
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
        out.close()
        server.shutdown()
        server.server_close()
    print(
        json.dumps(
            {
                "results": results,
                "log_tail": log_path.read_text(encoding="utf-8", errors="replace")[-3000:],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
