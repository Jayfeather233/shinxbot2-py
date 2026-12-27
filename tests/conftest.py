from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FakeOneBot:
    """Tiny in-process OneBot HTTP API backed by aiohttp."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.roles: dict[tuple[int, int], str] = {}
        self.members: dict[int, list[int]] = {}
        self.friends: set[int] = set()
        self.nicknames: dict[int, str] = {}
        self.cards: dict[tuple[int, int], str] = {}
        self.next_message_id = 1000
        self.fail_actions: set[str] = set()
        self.response_delays: dict[str, float] = {}
        self._runner: web.AppRunner | None = None
        self.port = 0
        self.host = "127.0.0.1"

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
        self.port = site._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle(self, request: web.Request) -> web.Response:
        action = request.match_info["action"]
        if request.method == "POST":
            try:
                payload = await request.json()
            except Exception:
                payload = None
        else:
            payload = dict(request.query)
        self.calls.append(
            {
                "method": request.method,
                "action": action,
                "payload": payload,
                "authorization": request.headers.get("Authorization"),
            }
        )
        delay = self.response_delays.get(action)
        if delay:
            await asyncio.sleep(delay)
        if action in self.fail_actions:
            return web.json_response({"status": "failed", "retcode": 1, "data": None})
        if action == "get_login_info":
            return web.json_response(
                {"status": "ok", "retcode": 0, "data": {"user_id": 10000, "nickname": "TestBot"}}
            )
        if action in {"send_msg", "send_private_msg", "send_group_msg"}:
            self.next_message_id += 1
            return web.json_response(
                {"status": "ok", "retcode": 0, "data": {"message_id": self.next_message_id}}
            )
        if action == "get_group_member_info":
            uid = int(payload.get("user_id", 0))
            gid = int(payload.get("group_id", 0))
            if (gid, uid) not in self.roles:
                return web.json_response({"status": "failed", "retcode": 1, "data": None})
            return web.json_response(
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": {
                        "user_id": uid,
                        "group_id": gid,
                        "nickname": self.nicknames.get(uid, f"nick{uid}"),
                        "card": self.cards.get((gid, uid), ""),
                        "role": self.roles[(gid, uid)],
                    },
                }
            )
        if action == "get_stranger_info":
            uid = int(payload.get("user_id", 0))
            return web.json_response(
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"user_id": uid, "nickname": self.nicknames.get(uid, f"user{uid}")},
                }
            )
        if action == "get_group_member_list":
            gid = int(payload.get("group_id", 0))
            data = [
                {"user_id": uid, "group_id": gid, "nickname": self.nicknames.get(uid, f"nick{uid}")}
                for uid in self.members.get(gid, [])
            ]
            return web.json_response({"status": "ok", "retcode": 0, "data": data})
        if action == "get_friend_list":
            data = [
                {"user_id": uid, "nickname": self.nicknames.get(uid, f"user{uid}")}
                for uid in sorted(self.friends)
            ]
            return web.json_response({"status": "ok", "retcode": 0, "data": data})
        if action == "get_group_root_files":
            return web.json_response(
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"folders": [{"folder_name": "backup", "folder_id": "/backup-id"}]},
                }
            )
        return web.json_response({"status": "ok", "retcode": 0, "data": {"message_id": 1}})

    def sent_messages(self) -> list[dict[str, Any]]:
        return [
            call["payload"]
            for call in self.calls
            if call["action"] == "send_msg" and isinstance(call["payload"], dict)
        ]

    def clear(self) -> None:
        self.calls.clear()

    def find(self, action: str, **payload: Any) -> list[dict[str, Any]]:
        found = []
        for call in self.calls:
            if call["action"] != action:
                continue
            data = call["payload"]
            if isinstance(data, dict) and all(
                data.get(key) == value for key, value in payload.items()
            ):
                found.append(data)
        return found


@pytest.fixture
async def fake_onebot():
    server = FakeOneBot()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    return tmp_path


def write_plugin(root: Path, code: str, name: str = "demo") -> Path:
    directory = root / "plugins" / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "plugin.py"
    path.write_text(code, encoding="utf-8")
    return path


async def wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached before timeout")
        await asyncio.sleep(0.01)
