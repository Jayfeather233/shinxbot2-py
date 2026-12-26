"""Group gray list: first mention warns, the second one kicks (``op_gray``).

Original behaviour
------------------
Group administrators trigger it with ``加入灰名单 ...`` or ``添加灰名单 ...``
(any text starting with those prefixes; the target is the first numeric run
inside the message, e.g. the ``qq`` of an ``[CQ:at,qq=...]`` segment).
* First occurrence: reply ``将 <name> 添加进灰名单`` in the group and append the
  target id to the group's list in ``data/plugins/op_gray/g_list.json``.
* Second occurrence: call ``set_group_kick`` for the target, reply
  ``两次添加灰名单，踢出 <name>`` and remove one matching entry again.

Security / robustness fixes
--------------------------
* The C++ failure notices were sent as "private" messages with invalid group
  ids (-1 / 0). They are now sent as regular private messages to the
  requester (``group_id == 0``), keeping the original wording.
* A message without any resolvable numeric target used to store/kick user 0
  and call OneBot with an invalid user id. Such requests are refused with a
  hint and leave the state untouched.
* Malformed state entries are ignored, and ``reload_state`` re-reads the list.
"""

from __future__ import annotations

import re
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin, PluginContext
from shinxbot.cq import my_string_to_uint64, trim

STATE_FILENAME = "g_list.json"
_TRIGGER_PREFIXES = ("添加灰名单", "加入灰名单")

_ADD_NOTICE = "将 {name} 添加进灰名单"
_ADD_NOTICE_FAILED = "将 {name} 添加进灰名单\nmsg: {wording}"
_KICK_NOTICE = "两次添加灰名单，踢出 {name}"
_KICK_FAILED = "无法踢出\nmsg: {wording}"
_INVALID_TARGET = "无法识别目标用户，请使用 加入灰名单 @xxx"

_UINT64_MAX = (1 << 64) - 1
_UINT_KEY_RE = re.compile(r"^[ \t\r\n\v\f]*\+?([0-9]+)")


def _parse_uint_key(key: Any) -> int | None:
    if not isinstance(key, str):
        return None
    match = _UINT_KEY_RE.match(key)
    if match is None:
        return None
    value = int(match.group(1))
    return value if value <= _UINT64_MAX else None


def _coerce_user_id(value: Any) -> int | None:
    """Accept the integer-ish list entries the C++ ``asUInt64`` accepted."""

    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() and value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _response_failed(response: Any) -> bool:
    return isinstance(response, dict) and response.get("status") == "failed"


def _response_wording(response: Any) -> str:
    if not isinstance(response, dict):
        return ""
    wording = response.get("wording")
    return wording if isinstance(wording, str) else ""


class OpGray(Plugin):
    name = "op_gray"
    version = "2.0.0"
    description = "群灰名单：第一次提醒，第二次踢出（加入灰名单/添加灰名单）"
    kind = "function"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._gray: dict[int, list[int]] = {}

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        try:
            self._gray = self._read_state()
        except (OSError, ValueError) as exc:
            self.ctx.logger.warning(f"无法读取 {STATE_FILENAME}: {exc}；以空灰名单启动")
            self._gray = {}

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        self._gray = self._read_state()
        return True

    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        return "群灰名单：使用 加入灰名单 @xxx 使用"

    # ---------------------------------------------------------------- storage
    def _read_state(self) -> dict[int, list[int]]:
        raw = self.ctx.load_data(STATE_FILENAME, {})
        gray: dict[int, list[int]] = {}
        if not isinstance(raw, dict):
            self.ctx.logger.warning(f"{STATE_FILENAME} 顶层不是对象，忽略其内容")
            return gray
        for group_key, group_value in raw.items():
            group_id = _parse_uint_key(group_key)
            if group_id is None or not isinstance(group_value, list):
                continue
            entries: list[int] = []
            for item in group_value:
                user_id = _coerce_user_id(item)
                if user_id is not None:
                    entries.append(user_id)
            gray[group_id] = entries
        return gray

    def _save_state(self) -> None:
        payload = {str(group_id): list(entries) for group_id, entries in sorted(self._gray.items())}
        self.ctx.save_data(STATE_FILENAME, payload)

    # --------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = trim(message.text)
        if not text.startswith(_TRIGGER_PREFIXES):
            return
        if meta.message_type != "group":
            return
        if not await self.ctx.bot.is_group_admin(meta.group_id, meta.user_id):
            return
        await self._process(text, meta)

    async def _process(self, text: str, meta: MsgMeta) -> None:
        target_id = my_string_to_uint64(text)
        if target_id == 0:
            # Never store or kick user 0: that is not a real QQ account.
            await self.ctx.bot.send(_INVALID_TARGET, meta)
            return
        user_name = await self.ctx.bot.get_username(target_id, meta.group_id)
        entries = self._gray.setdefault(meta.group_id, [])
        if target_id in entries:
            response = await self.ctx.bot.call(
                "set_group_kick", {"group_id": int(meta.group_id), "user_id": target_id}
            )
            if _response_failed(response):
                await self.ctx.bot.send(
                    _KICK_FAILED.format(wording=_response_wording(response)),
                    meta.for_user(meta.user_id),
                )
            else:
                await self.ctx.bot.send(_KICK_NOTICE.format(name=user_name), meta)
            # Remove one matching entry (the C++ removeIndex(ind)), re-locating
            # it in case the list changed while the OneBot call was in flight.
            if target_id in entries:
                entries.remove(target_id)
        else:
            notice = _ADD_NOTICE.format(name=user_name)
            response = await self.ctx.bot.send(notice, meta)
            if _response_failed(response):
                await self.ctx.bot.send(
                    _ADD_NOTICE_FAILED.format(name=user_name, wording=_response_wording(response)),
                    meta.for_user(meta.user_id),
                )
            entries.append(target_id)
        self._save_state()


PLUGIN = OpGray

__all__ = ["PLUGIN", "OpGray"]
