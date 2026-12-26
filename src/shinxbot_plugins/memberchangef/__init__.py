"""Group welcome messages with a 5 second debounce (``memberchangef``).

Original behaviour
------------------
* ``welcome.help``, ``设置入群消息 <text>`` and ``删除入群消息`` are manager
  commands (bot OP or group owner/admin); other users receive the original
  permission replies. ``{{username}}`` in a template is replaced with the
  joining member's name.
* When the ``memberchange`` event plugin injects an internal message with
  ``message_id == 1000`` the group's welcome text (or ``default`` from
  ``config/plugins/memberchangef/welcome_messages.json``) is formatted and
  queued. The queue is checked every 500 ms like the C++ timer; a welcome is
  sent once the group has been quiet for 5 seconds. New joins during that
  window only extend the deadline and keep the first queued member/text.
* After sending the welcome text, a synthetic group message with the exact
  same fields as the C++ plugin is re-injected through
  ``ctx.bot.inject_message``: ``post_type``, ``message_type``, ``group_id``,
  ``user_id``, ``message``/``raw_message`` = ``"$m_welcome"``, ``font`` 0 and
  ``sender.user_id``.

Notes
-----
The debounce uses a monotonic clock (``_monotonic``, injectable in tests);
the C++ plugin uses ``steady_clock``. Messages are saved on every change; a
new instance during hot reload reads the saved file. No save happens in
``teardown`` so an old instance cannot overwrite newer state with a stale
copy. ``reload_state`` re-reads the templates without dropping queued joins.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin, PluginContext
from shinxbot.cq import trim

CONFIG_FILENAME = "welcome_messages.json"
DEFAULT_CONFIG: dict[str, str] = {"default": ""}
TIMER_INTERVAL = 0.5
DEBOUNCE_SECONDS = 5.0

_WELCOME_INTERNAL_ID = 1000
_SET_PREFIX = "设置入群消息"
_DELETE_PREFIX = "删除入群消息"

_WELCOME_HELP = (
    "入群欢迎词帮助\n"
    "welcome.help\n"
    "设置入群消息 [后接入群提示消息，{{username}}代表用户名]\n"
    "删除入群消息"
)
_NO_PERMISSION_HELP = "入群欢迎词为管理员功能"
_NO_PERMISSION_SET = "你没有权限设置入群消息"
_DELETE_SUCCESS = "删除入群消息成功"
_SET_SUCCESS = "设置入群消息成功!\n{preview}"
_UNKNOWN_COMMAND = "未知命令，请使用 '设置入群消息 [消息内容]'"
_PLACEHOLDER = "{{username}}"
_FAKE_WELCOME_TEXT = "$m_welcome"

_UINT64_MAX = (1 << 64) - 1
_UINT_KEY_RE = re.compile(r"^[ \t\r\n\v\f]*\+?([0-9]+)")


@dataclass
class _GroupState:
    last_join: float = 0.0
    timer_running: bool = False
    welcome_message: str = ""
    user_id: int = 0
    group_id: int = 0
    message_id: int = 0


@dataclass(frozen=True, slots=True)
class _PendingWelcome:
    """Immutable snapshot of a due welcome (the C++ ``pending_msg`` copy)."""

    welcome_message: str
    user_id: int
    group_id: int
    message_id: int


def _parse_group_key(key: Any) -> int | None:
    if not isinstance(key, str):
        return None
    match = _UINT_KEY_RE.match(key)
    if match is None:
        return None
    value = int(match.group(1))
    return value if value <= _UINT64_MAX else None


class MemberChangeWelcome(Plugin):
    name = "memberchangef"
    version = "2.0.0"
    description = "入群欢迎词（welcome.help/设置入群消息/删除入群消息，5 秒防抖）"
    kind = "function"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._group_messages: dict[int, str] = {}
        self._default_message = ""
        self._group_state: dict[int, _GroupState] = {}

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        try:
            self._load_messages()
        except (OSError, ValueError) as exc:
            self.ctx.logger.warning(f"无法读取 {CONFIG_FILENAME}: {exc}；使用空欢迎词")
            self._group_messages = {}
            self._default_message = ""
        self.ctx.every(TIMER_INTERVAL, self._flush_welcome_queue)

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        # Re-read templates only; pending debounce state is left untouched.
        self._load_messages()
        return True

    def _monotonic(self) -> float:
        return time.monotonic()

    # ---------------------------------------------------------------- storage
    def _load_messages(self) -> None:
        data = self.ctx.load_config(dict(DEFAULT_CONFIG), CONFIG_FILENAME)
        if not isinstance(data, dict):
            self.ctx.logger.warning(f"{CONFIG_FILENAME} 顶层不是对象，忽略其内容")
            self._group_messages = {}
            self._default_message = ""
            return
        group_messages: dict[int, str] = {}
        default_message = ""
        for key, value in data.items():
            if key == "default":
                default_message = value if isinstance(value, str) else ""
                continue
            group_id = _parse_group_key(key)
            if group_id is None:
                continue
            if isinstance(value, str):
                group_messages[group_id] = value
            else:
                self.ctx.logger.warning(f"忽略群 {key} 的非字符串欢迎词")
        self._group_messages = group_messages
        self._default_message = default_message

    def _save_messages(self) -> None:
        payload: dict[str, str] = {}
        for group_id in sorted(self._group_messages):
            payload[str(group_id)] = self._group_messages[group_id]
        payload["default"] = self._default_message
        self.ctx.save_config(payload, CONFIG_FILENAME)

    def _get_welcome_message(self, group_id: int) -> str:
        if group_id in self._group_messages:
            return self._group_messages[group_id]
        return self._default_message

    async def _format_message(self, template: str, meta: MsgMeta) -> str:
        if _PLACEHOLDER not in template:
            return template
        username = await self.ctx.bot.get_username(meta.user_id, meta.group_id)
        # One pass, unlike the C++ loop that could spin forever on a username
        # that itself contains the placeholder.
        return template.replace(_PLACEHOLDER, username)

    async def _can_manage(self, meta: MsgMeta) -> bool:
        return self.ctx.bot.is_op(meta.user_id) or await self.ctx.bot.is_group_admin(
            meta.group_id, meta.user_id
        )

    # --------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        if not int(meta.group_id):
            return
        text = message.text
        if text == "welcome.help":
            await self._handle_help(meta)
            return
        internal_trigger = (
            meta.message_type == "internal" and meta.message_id == _WELCOME_INTERNAL_ID
        )
        if not (
            internal_trigger or text.startswith(_SET_PREFIX) or text.startswith(_DELETE_PREFIX)
        ):
            return
        if meta.message_type == "internal":
            await self._enqueue_welcome(meta)
            return
        await self._handle_group_command(text, meta)

    async def _handle_help(self, meta: MsgMeta) -> None:
        if not await self._can_manage(meta):
            await self.ctx.bot.send(_NO_PERMISSION_HELP, meta)
            return
        await self.ctx.bot.send(_WELCOME_HELP, meta)

    async def _handle_group_command(self, text: str, meta: MsgMeta) -> None:
        if not await self._can_manage(meta):
            await self.ctx.bot.send(_NO_PERMISSION_SET, meta)
            return
        group_id = int(meta.group_id)
        if text.startswith(_SET_PREFIX):
            new_message = trim(text[len(_SET_PREFIX) :])
            self._group_messages[group_id] = new_message
            self._save_messages()
            self.ctx.logger.info(f"{group_id} 设置入群消息: {new_message}")
            template = self._get_welcome_message(group_id)
            preview = trim(await self._format_message(template, meta))
            await self.ctx.bot.send(_SET_SUCCESS.format(preview=preview), meta)
            return
        if text.startswith(_DELETE_PREFIX):
            self._group_messages[group_id] = ""
            self._save_messages()
            self.ctx.logger.info(f"{group_id} 删除入群消息")
            await self.ctx.bot.send(_DELETE_SUCCESS, meta)
            return
        await self.ctx.bot.send(_UNKNOWN_COMMAND, meta)

    async def _enqueue_welcome(self, meta: MsgMeta) -> None:
        group_id = int(meta.group_id)
        template = self._get_welcome_message(group_id)
        welcome = trim(await self._format_message(template, meta))
        if not welcome:
            return
        state = self._group_state.get(group_id)
        if state is None:
            state = _GroupState()
            self._group_state[group_id] = state
        state.last_join = self._monotonic()
        # Once a debounce timer is active only the deadline moves; the first
        # queued payload (member, message id, text) is kept.
        if state.timer_running:
            return
        state.timer_running = True
        state.welcome_message = welcome
        state.user_id = int(meta.user_id)
        state.group_id = group_id
        state.message_id = int(meta.message_id)

    # ------------------------------------------------------------------ timer
    async def _flush_welcome_queue(self) -> None:
        now = self._monotonic()
        pending: list[_PendingWelcome] = []
        # Collect and disarm synchronously so overlapping ticks never send the
        # same pending welcome twice. Copy the fields: a member joining while
        # the network send is in flight starts a new cycle on the live state.
        for state in self._group_state.values():
            if not state.timer_running:
                continue
            if now - state.last_join >= DEBOUNCE_SECONDS:
                state.timer_running = False
                pending.append(
                    _PendingWelcome(
                        welcome_message=state.welcome_message,
                        user_id=state.user_id,
                        group_id=state.group_id,
                        message_id=state.message_id,
                    )
                )
        for state in pending:
            if state.welcome_message:
                meta = MsgMeta("group", state.user_id, state.group_id, state.message_id)
                try:
                    await self.ctx.bot.send(state.welcome_message, meta)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.ctx.logger.warning(f"发送入群欢迎消息失败: {exc!r}")
            synthetic: dict[str, Any] = {
                "post_type": "message",
                "message_type": "group",
                "group_id": state.group_id,
                "user_id": state.user_id,
                "message": _FAKE_WELCOME_TEXT,
                "raw_message": _FAKE_WELCOME_TEXT,
                "font": 0,
                "sender": {"user_id": state.user_id},
            }
            try:
                await self.ctx.bot.inject_message(synthetic)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ctx.logger.warning(f"注入入群后续消息失败: {exc!r}")

    # ------------------------------------------------------------------- help
    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        if level == HelpLevel.BOT_ADMIN:
            return "入群欢迎词管理（管理员）。帮助：welcome.help"
        if (
            level == HelpLevel.GROUP_ADMIN
            and meta is not None
            and meta.message_type == "group"
            and await self.ctx.bot.is_group_admin(meta.group_id, meta.user_id)
        ):
            return "入群欢迎词管理（管理员）。帮助：welcome.help"
        return ""


PLUGIN = MemberChangeWelcome

__all__ = ["PLUGIN", "MemberChangeWelcome"]
