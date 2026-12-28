"""High-level Bot facade passed to every plugin as ``ctx.bot``."""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from shinxbot.cq import trim
from shinxbot.models import MsgMeta

if TYPE_CHECKING:
    from shinxbot.runtime import BotRuntime

_admin_help_probe: ContextVar[bool] = ContextVar("shinxbot_admin_help_probe", default=False)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class BotFacade:
    def __init__(self, runtime: BotRuntime) -> None:
        self.runtime = runtime

    # ----------------------------------------------------------- basic info
    @property
    def qq(self) -> int:
        return int(self.runtime.bot_qq)

    @property
    def operators(self) -> frozenset[int]:
        return frozenset(self.runtime.config.admin.operators)

    @property
    def enabled(self) -> bool:
        return self.runtime.bot_enabled

    def is_op(self, user_id: int) -> bool:
        return int(user_id) in self.operators

    # -------------------------------------------------------------- OneBot API
    async def call(self, action: str, payload: Any = None, *, timeout: float | None = None) -> Any:
        """POST an arbitrary OneBot 11 action; returns parsed JSON (dict/list)."""

        if (
            action == "mark_msg_as_read"
            and isinstance(payload, dict)
            and not payload.get("group_id")
            and not payload.get("user_id")
            and isinstance(payload.get("message_id"), int)
        ):
            target = self.runtime.message_target(payload["message_id"])
            if target is not None:
                message_type, group_id, user_id = target
                enriched = dict(payload)
                if message_type == "group":
                    enriched["group_id"] = group_id
                elif user_id:
                    enriched["user_id"] = user_id
                if len(enriched) > len(payload):
                    payload = enriched
        if timeout is None:
            return await self.runtime.api.call(action, payload)
        return await self.runtime.api.call(action, payload, timeout=timeout)

    async def get(self, action: str, payload: Any = None, *, timeout: float | None = None) -> Any:
        if timeout is None:
            return await self.runtime.api.get(action, payload)
        return await self.runtime.api.get(action, payload, timeout=timeout)

    api_call = call
    api_get = get

    async def send(self, message: str, meta: MsgMeta) -> Any:
        """Send text/CQ to the chat described by ``meta`` (trimmed like C++)."""

        text = trim(message)
        if not text:
            return {"data": {"message_id": 0}}
        payload: dict[str, Any] = {"message": text, "message_type": meta.message_type}
        if meta.message_type == "group":
            payload["group_id"] = meta.group_id
            # Kept for compatibility with the original C++ request shape;
            # NapCat uses message_type/group_id to route group messages.
            payload["user_id"] = meta.user_id
        elif meta.message_type == "private":
            # NapCat rejects send_msg(private) when group_id=0 is present.
            payload["user_id"] = meta.user_id
        else:
            payload["user_id"] = meta.user_id
            if meta.group_id:
                payload["group_id"] = meta.group_id
        return await self.call("send_msg", payload)

    send_msg = send

    async def send_all_op(self, message: str) -> None:
        for user_id in sorted(self.runtime.config.admin.operators):
            try:
                await self.send(message, MsgMeta("private", user_id, 0, 0))
            except Exception as exc:
                self.runtime.log.warning(f"send_all_op to {user_id} failed: {exc}")

    # ----------------------------------------------------------- identity
    @staticmethod
    def _data(response: Any) -> Any:
        if isinstance(response, dict):
            return response.get("data")
        return None

    async def get_stranger_name(self, user_id: int) -> str:
        response = await self.call("get_stranger_info", {"user_id": int(user_id)})
        data = self._data(response)
        if not isinstance(data, dict):
            return ""
        return str(data.get("nickname") or "")

    async def get_group_member_info(self, group_id: int, user_id: int) -> dict[str, Any] | None:
        response = await self.call(
            "get_group_member_info", {"user_id": int(user_id), "group_id": int(group_id)}
        )
        data = self._data(response)
        return data if isinstance(data, dict) else None

    async def get_group_member_name(self, user_id: int, group_id: int) -> str:
        data = await self.get_group_member_info(group_id, user_id)
        if data is None:
            return await self.get_stranger_name(user_id)
        card = data.get("card")
        if isinstance(card, str) and card:
            return card
        return str(data.get("nickname") or "")

    async def get_username(self, user_id: int, group_id: int) -> str:
        if int(group_id) == 0:
            return await self.get_stranger_name(user_id)
        return await self.get_group_member_name(user_id, group_id)

    async def display_name_in_group(self, meta: MsgMeta, user_id: int) -> str:
        name = await self.get_username(user_id, meta.group_id)
        if trim(name):
            return name
        return f"用户{int(user_id)}"

    async def is_group_admin(self, group_id: int, user_id: int) -> bool:
        """True for group owner/admin according to OneBot's ``role`` field.

        Bot operators are a separate role; callers that accept either must OR
        ``is_op`` explicitly (as the original handlers did).
        """

        # Only help aggregation sets this task-local probe: it asks plugins
        # what extra guidance they would show to a group admin, without
        # granting any real group-management permission.
        if _admin_help_probe.get():
            return True
        if int(group_id) == 0:
            return False
        data = await self.get_group_member_info(group_id, user_id)
        if data is None:
            return False
        return str(data.get("role", "member")) != "member"

    @contextmanager
    def admin_help_probe(self):
        """Task-local hint used solely while collecting admin help text."""

        token = _admin_help_probe.set(True)
        try:
            yield
        finally:
            _admin_help_probe.reset(token)

    # C++ name
    is_group_op = is_group_admin

    async def is_group_member(self, group_id: int, user_id: int) -> bool:
        response = await self.call("get_group_member_list", {"group_id": int(group_id)})
        members = self._data(response)
        if not isinstance(members, list):
            return False
        target = int(user_id)
        return any(
            _as_int(item.get("user_id")) == target for item in members if isinstance(item, dict)
        )

    async def is_friend(self, user_id: int) -> bool:
        response = await self.get("get_friend_list")
        friends = self._data(response)
        if not isinstance(friends, list):
            return False
        target = int(user_id)
        return any(
            _as_int(item.get("user_id")) == target for item in friends if isinstance(item, dict)
        )

    # --------------------------------------------------------- file helpers
    async def send_file_private(self, user_id: int, path: str | Path) -> Any:
        file_path = Path(path)
        name = file_path.name if file_path.name else "unnamed"
        return await self.call(
            "upload_private_file",
            {"user_id": int(user_id), "file": str(file_path), "name": name},
            timeout=self.runtime.config.onebot.file_transfer_timeout_seconds,
        )

    async def upload_file_to_group(
        self, group_id: int, file_path: str | Path, folder_name: str = "backup"
    ) -> Any:
        """Upload to a group file folder, creating it when the bot is an admin."""

        path = Path(file_path).resolve()
        try:
            root = await self.call("get_group_root_files", {"group_id": int(group_id)})
            data = self._data(root) or {}
            folders = data.get("folders", []) if isinstance(data, dict) else []
            folder = next(
                (
                    item
                    for item in folders
                    if isinstance(item, dict) and item.get("folder_name") == folder_name
                ),
                None,
            )
            if folder is None and await self.is_group_admin(group_id, self.qq):
                await self.call(
                    "create_group_file_folder",
                    {"group_id": int(group_id), "name": folder_name},
                )
                root = await self.call("get_group_root_files", {"group_id": int(group_id)})
                data = self._data(root) or {}
                folders = data.get("folders", []) if isinstance(data, dict) else []
                folder = next(
                    (
                        item
                        for item in folders
                        if isinstance(item, dict) and item.get("folder_name") == folder_name
                    ),
                    None,
                )
            folder_id = str(folder.get("folder_id", "/")) if isinstance(folder, dict) else "/"
            response = await self.call(
                "upload_group_file",
                {
                    "group_id": int(group_id),
                    "file": str(path),
                    "name": path.name,
                    "folder": folder_id,
                },
                timeout=self.runtime.config.onebot.file_transfer_timeout_seconds,
            )
            if isinstance(response, dict) and "msg" in response:
                await self.send(
                    json.dumps(response, ensure_ascii=False),
                    MsgMeta("group", 0, int(group_id), 0),
                )
            return response
        except Exception:
            self.runtime.log.warning("File upload failed.")
            await self.send("File upload failed.", MsgMeta("group", 0, int(group_id), 0))
            return None

    # -------------------------------------------------------- event injection
    async def inject_message(
        self, payload: dict[str, Any], *, policy_exempt: tuple[str, ...] = ()
    ) -> None:
        """Re-enter the message pipeline (used for internal/welcome messages).

        Trusted built-in plugins may name an internal rendering dependency in
        ``policy_exempt`` so a group block on that user-facing trigger does not
        break the calling feature.
        """

        await self.runtime.inject_payload(payload, policy_exempt=policy_exempt)


__all__ = ["BotFacade"]
