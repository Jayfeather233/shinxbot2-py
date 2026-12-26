"""Automatic friend-request / group-invite approval (port of ``auto_approve``).

Behaviour kept from the C++ plugin
----------------------------------
* Internal messages (``message_type == "internal"``) with ``message_id`` 1001
  (friend request) and 1002 (group invite) carry the OneBot request ``flag``
  in their text. When the matching switch is on the flag is approved through
  ``set_friend_add_request`` / ``set_group_add_request``.
* The OP-only commands ``approve``, ``approve.help``, ``approve.status`` and
  ``approve.friend on|off`` / ``approve.invite on|off`` keep the original
  triggers, replies and silence for non-OP users.
* Config lives in ``config/plugins/auto_approve/auto_approve.json`` and can be
  re-read with ``reload_state`` (``/plugin reload-config auto_approve``).

Robustness
----------
Empty flags are ignored instead of sending an approval without a flag, and
malformed config values fall back to the documented defaults. A corrupt
config file is logged at startup and keeps the defaults; during
``reload_state`` the error is reported to the reload caller and the previous
switches stay active.
"""

from __future__ import annotations

from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin, PluginContext
from shinxbot.cq import trim

CONFIG_FILENAME = "auto_approve.json"
DEFAULT_CONFIG: dict[str, bool] = {"auto_friend": True, "auto_group_invite": True}

# ``shinxbot.internal.InternalType`` values (kept numeric so the plugin also
# works against older shinxbot versions without the enum).
_FRIEND_REQUEST_ID = 1001
_GROUP_INVITE_ID = 1002

_APPROVE_USAGE = (
    "Approve controls (OP only):\n"
    "approve.help\n"
    "approve.status\n"
    "approve.friend on|off\n"
    "approve.invite on|off"
)

_EXACT_COMMANDS = frozenset({"approve", "approve.help", "approve.status"})
_PREFIX_COMMANDS = ("approve.friend", "approve.invite")


def _as_bool(value: Any, default: bool) -> bool:
    """Best-effort JSON bool conversion; unknown types keep ``default``."""

    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1"}:
            return True
        if lowered in {"false", "0"}:
            return False
    return default


def _parse_switch(raw: str) -> bool | None:
    value = trim(raw)
    if value in {"on", "true", "1"}:
        return True
    if value in {"off", "false", "0"}:
        return False
    return None


def _state_to_text(state: bool) -> str:
    return "on" if state else "off"


def _is_command(text: str) -> bool:
    return text in _EXACT_COMMANDS or text.startswith(_PREFIX_COMMANDS)


class AutoApprove(Plugin):
    name = "auto_approve"
    version = "2.0.0"
    description = "自动同意好友请求与群邀请，提供 approve.* 开关"
    kind = "function"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._auto_friend = True
        self._auto_group_invite = True

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        try:
            self._load_config()
        except (OSError, ValueError) as exc:
            self.ctx.logger.warning(f"无法读取 {CONFIG_FILENAME}: {exc}；使用默认配置")
            self._auto_friend = True
            self._auto_group_invite = True

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        # The file is created from defaults on first read; invalid JSON raises
        # so the reload command reports the problem and old switches stay put.
        self._load_config()
        return True

    # ---------------------------------------------------------------- config
    def _load_config(self) -> None:
        data = self.ctx.load_config(dict(DEFAULT_CONFIG), CONFIG_FILENAME)
        if not isinstance(data, dict):
            # The C++ loader resets both switches to true for non-object JSON.
            self._auto_friend = True
            self._auto_group_invite = True
            return
        self._auto_friend = _as_bool(data.get("auto_friend", True), True)
        self._auto_group_invite = _as_bool(data.get("auto_group_invite", True), True)

    def _save_config(self) -> None:
        self.ctx.save_config(
            {
                "auto_friend": self._auto_friend,
                "auto_group_invite": self._auto_group_invite,
            },
            CONFIG_FILENAME,
        )

    # --------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = trim(message.text)
        if meta.message_type == "internal":
            await self._handle_internal(text, meta)
            return
        if not _is_command(text):
            return
        if not self.ctx.bot.is_op(meta.user_id):
            # Mirrors the C++ ``require_op`` middleware: the command is
            # consumed by this plugin but non-OP users receive no reply.
            return
        if text in {"approve", "approve.help"}:
            await self.ctx.bot.send(_APPROVE_USAGE, meta)
        elif text == "approve.status":
            await self.ctx.bot.send(
                "auto friend: "
                + _state_to_text(self._auto_friend)
                + "\nauto invite: "
                + _state_to_text(self._auto_group_invite),
                meta,
            )
        elif text.startswith("approve.friend"):
            await self._set_switch(text[len("approve.friend") :], friend=True, meta=meta)
        elif text.startswith("approve.invite"):
            await self._set_switch(text[len("approve.invite") :], friend=False, meta=meta)

    async def _handle_internal(self, flag: str, meta: MsgMeta) -> None:
        if meta.message_id == _FRIEND_REQUEST_ID:
            if not self._auto_friend or not flag:
                return
            await self.ctx.bot.call(
                "set_friend_add_request",
                {"flag": flag, "sub_type": "add", "approve": True},
            )
            self.ctx.logger.info(f"friend add approved by {meta.user_id}")
            return
        if meta.message_id == _GROUP_INVITE_ID:
            if not self._auto_group_invite or not flag:
                return
            await self.ctx.bot.call(
                "set_group_add_request",
                {"flag": flag, "sub_type": "invite", "approve": True},
            )
            self.ctx.logger.info(
                f"group invite approved in group {meta.group_id} by {meta.user_id}"
            )

    async def _set_switch(self, raw_value: str, *, friend: bool, meta: MsgMeta) -> None:
        state = _parse_switch(raw_value)
        if state is None:
            await self.ctx.bot.send("Invalid value. Use: on|off", meta)
            return
        attribute = "_auto_friend" if friend else "_auto_group_invite"
        label = "auto friend" if friend else "auto invite"
        previous = getattr(self, attribute)
        setattr(self, attribute, state)
        try:
            self._save_config()
        except Exception:
            setattr(self, attribute, previous)
            raise
        await self.ctx.bot.send(f"{label} set to: {_state_to_text(state)}", meta)

    # ------------------------------------------------------------------- help
    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        if (
            level != HelpLevel.BOT_ADMIN
            or meta is None
            or meta.message_type != "private"
            or not self.ctx.bot.is_op(meta.user_id)
        ):
            return ""
        return "approve: OP-only auto approve controls. Use approve.help for full usage."


PLUGIN = AutoApprove

__all__ = ["PLUGIN", "AutoApprove"]
