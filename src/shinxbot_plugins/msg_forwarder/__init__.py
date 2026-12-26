"""Default ``msg_forwarder`` function plugin (port of ``forwarder``).

Rules are stored in ``config/plugins/msg_forwarder/forwarder.json`` as a JSON
array of ``{"from": {"group_id", "user_id"}, "to": {"group_id", "user_id"}}``
objects (legacy filename kept from C++).

A rule matches an incoming message when ``from.group_id`` is the chat's group
(or 0 for any chat) and ``from.user_id`` is the sender (or 0 for any sender).
``to.group_id == 0`` delivers to the private chat of ``to.user_id``; otherwise
the message is delivered to the group ``to.group_id``.

Commands (parsed from the trimmed message):
``forward.help``, ``forward.set G U G U`` and ``forward.del G U G U``.
Replies keep the reference template: ``done with code: N`` where N is 1 when a
rule was added/removed, 0 on rejection/no-op and -1 for an unknown
``forward.*`` command.

Security model (differs from the reference)
-------------------------------------------
* Only bot operators, or group administrators of both the source group and
  the destination group, may add rules. A non-operator may target their own
  private chat instead of a destination group.
* Rules with a wildcard source group (``from.group_id == 0``) are rejected
  for everybody and ignored when loading old config files: they matched every
  private chat and every group, leaking other users' messages to the rule
  owner.
* At least one concrete destination is required and a group may not forward
  back into itself. Messages authored by the bot are not forwarded again,
  which breaks forwarding feedback loops.
"""

from __future__ import annotations

import math
import re
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import my_string_to_uint64, trim
from shinxbot.storage import read_json, write_json

__all__ = [
    "CONFIG_FILENAME",
    "FULL_MESSAGE_PREFIXES",
    "HELP_TEXT",
    "PLUGIN",
    "MsgForwarder",
    "is_full_msg",
]

CONFIG_FILENAME = "forwarder.json"

HELP_TEXT = (
    "forwarder.[set/del] src_group_id src_user_id dst_group_id dst_user_id\n"
    "If src_group_id == 0, that means all the message by that user\n"
    "If src_user_id == 0, that means all the message in that group\n"
    "If dst_group_id == 0, that means forward to private chat\n"
    "Else then forward to group chat.\n"
    "You can only forward msg from the group you manage to yourself or "
    "another group you manage."
)

# Message types the reference forwards through the OneBot "forward message"
# API instead of sending their text directly.  "vedio" is the reference typo.
FULL_MESSAGE_PREFIXES: tuple[str, ...] = (
    "[CQ:vedio",
    "[CQ:record",
    "[CQ:share",
    "[CQ:contact",
    "[CQ:location",
    "[CQ:forward",
    "[CQ:xml",
    "[CQ:json",
)

_UINT64_MAX = (1 << 64) - 1
_WS_SPLIT_RE = re.compile(r"[ \t\r\n\v\f]+")
_UINT_TOKEN_RE = re.compile(r"\+?[0-9]+")
# C++ ``cmd_strip_prefix`` prefixes (no mandatory space after the command).
_SET_PREFIX = "forward.set"
_DEL_PREFIX = "forward.del"

Rule = tuple[int, int, int, int]


def is_full_msg(message: str) -> bool:
    """True for message types that must be forwarded with the forward API."""

    return message.startswith(FULL_MESSAGE_PREFIXES)


def _stored_uint(value: Any) -> int | None:
    """Convert a stored JSON id; ``None`` marks a malformed (rejected) value.

    Missing/null fields behave like jsoncpp's ``asUInt64()`` default of zero.
    Negative numbers are rejected instead of silently widening a sender filter
    to "all messages" via zero.
    """

    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if math.isfinite(value) and value >= 0:
            return int(value)
        return None
    if isinstance(value, str):
        if "-" in value:
            return None
        return my_string_to_uint64(value)
    return None


def _parse_uint_token(token: str) -> int | None:
    if _UINT_TOKEN_RE.fullmatch(token) is None:
        return None
    value = int(token)
    if value > _UINT64_MAX:
        return None
    return value


def _ws_tokens(text: str) -> list[str]:
    return [item for item in _WS_SPLIT_RE.split(text) if item]


class MsgForwarder(Plugin):
    name = "msg_forwarder"
    version = "1.0.0"
    description = "消息转发器（forward.set/del/help，仅管理员可配置）"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._rules: set[Rule] = set()
        self._loaded = False

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        try:
            self._load_config()
        except (OSError, ValueError) as exc:
            self.ctx.logger.warning(
                f"msg_forwarder: cannot read {CONFIG_FILENAME}: {exc}; starting with no rules"
            )
            self._rules = set()
        self._loaded = True

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        # Raises on invalid JSON so the old in-memory rules stay active.
        self._load_config()
        self._loaded = True
        return True

    async def teardown(self) -> None:
        self._rules.clear()
        self._loaded = False

    # ---------------------------------------------------------------- storage
    def _config_path(self) -> Any:
        return self.ctx.config_dir / CONFIG_FILENAME

    def _load_config(self) -> None:
        data = read_json(self._config_path(), [], create_default=True)
        if not isinstance(data, list):
            self.ctx.logger.warning(f"msg_forwarder: {CONFIG_FILENAME} is not a list; ignoring it")
            data = []
        rules: set[Rule] = set()
        for item in data:
            if not isinstance(item, dict):
                self.ctx.logger.warning(f"msg_forwarder: ignoring invalid rule entry: {item!r}")
                continue
            source = item.get("from")
            target = item.get("to")
            if not isinstance(source, dict) or not isinstance(target, dict):
                self.ctx.logger.warning(f"msg_forwarder: ignoring rule without from/to: {item!r}")
                continue
            from_group = _stored_uint(source.get("group_id"))
            from_user = _stored_uint(source.get("user_id"))
            to_group = _stored_uint(target.get("group_id"))
            to_user = _stored_uint(target.get("user_id"))
            if from_group is None or from_user is None or to_group is None or to_user is None:
                self.ctx.logger.warning(
                    f"msg_forwarder: ignoring rule with malformed ids: {item!r}"
                )
                continue
            rule: Rule = (from_group, from_user, to_group, to_user)
            if not self._rule_shape_valid(*rule):
                self.ctx.logger.warning(
                    f"msg_forwarder: ignoring unsafe or invalid stored rule {rule}"
                )
                continue
            rules.add(rule)
        self._rules = rules

    def _save(self) -> None:
        payload = [
            {
                "from": {"group_id": from_group, "user_id": from_user},
                "to": {"group_id": to_group, "user_id": to_user},
            }
            for from_group, from_user, to_group, to_user in sorted(self._rules)
        ]
        write_json(self._config_path(), payload, pretty=True)

    # ------------------------------------------------------------- validation
    @staticmethod
    def _rule_shape_valid(from_group: int, from_user: int, to_group: int, to_user: int) -> bool:
        if from_group <= 0 or from_user < 0 or to_group < 0 or to_user < 0:
            # A zero source group would match every chat, including other
            # users' private messages and unrelated groups.
            return False
        if to_group == 0:
            if to_user <= 0:
                return False
        elif to_group == from_group:
            # Forwarding a group into itself is a feedback loop.
            return False
        return True

    async def _is_group_admin(self, group_id: int, user_id: int) -> bool:
        if group_id <= 0 or user_id <= 0:
            return False
        checker = getattr(self.ctx.bot, "is_group_admin", None)
        if checker is None:
            checker = getattr(self.ctx.bot, "is_group_op", None)
        if checker is None:
            return False
        try:
            return bool(await checker(int(group_id), int(user_id)))
        except Exception as exc:
            self.ctx.logger.warning(f"msg_forwarder: failed to query group role: {exc}")
            return False

    async def _has_permission(
        self, meta: MsgMeta, from_group: int, from_user: int, to_group: int, to_user: int
    ) -> bool:
        user_id = int(meta.user_id)
        if user_id <= 0:
            return False
        if self.ctx.bot.is_op(user_id):
            return True
        # Non-operators must administer the source group and either the
        # destination group or their own private chat.
        if from_group <= 0 or not await self._is_group_admin(from_group, user_id):
            return False
        if to_group == 0:
            return to_user == user_id
        return await self._is_group_admin(to_group, user_id)

    # --------------------------------------------------------------- commands
    async def _configure(self, normalized: str, meta: MsgMeta) -> int:
        if normalized.startswith(_SET_PREFIX):
            is_set = True
            args = trim(normalized[len(_SET_PREFIX) :])
        elif normalized.startswith(_DEL_PREFIX):
            is_set = False
            args = trim(normalized[len(_DEL_PREFIX) :])
        else:
            return -1

        tokens = _ws_tokens(args)
        if len(tokens) < 4:
            return 0
        numbers: list[int] = []
        for token in tokens[:4]:
            value = _parse_uint_token(token)
            if value is None:
                return 0
            numbers.append(value)
        from_group, from_user, to_group, to_user = numbers

        if not self._rule_shape_valid(from_group, from_user, to_group, to_user):
            return 0
        if not await self._has_permission(meta, from_group, from_user, to_group, to_user):
            return 0

        rule: Rule = (from_group, from_user, to_group, to_user)
        if is_set:
            changed = rule not in self._rules
            self._rules.add(rule)
        else:
            changed = rule in self._rules
            self._rules.discard(rule)
        try:
            self._save()
        except OSError as exc:
            self.ctx.logger.error(f"msg_forwarder: cannot save {CONFIG_FILENAME}: {exc}")
        return 1 if changed else 0

    # -------------------------------------------------------------- forwarding
    async def _group_name(self, group_id: int) -> str:
        try:
            response = await self.ctx.bot.call("get_group_info", {"group_id": int(group_id)})
        except Exception as exc:
            self.ctx.logger.warning(f"msg_forwarder: get_group_info({group_id}) failed: {exc}")
            return ""
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            return ""
        value = data.get("group_name")
        if value is None:
            return ""
        return value if isinstance(value, str) else str(value)

    async def _username(self, user_id: int, group_id: int) -> str:
        try:
            name = await self.ctx.bot.get_username(int(user_id), int(group_id))
        except Exception as exc:
            self.ctx.logger.warning(
                f"msg_forwarder: get_username({user_id}, {group_id}) failed: {exc}"
            )
            return ""
        if name is None:
            return ""
        return name if isinstance(name, str) else str(name)

    async def _forward(self, message: str, meta: MsgMeta) -> None:
        if not self._rules:
            return
        user_id = int(meta.user_id)
        group_id = int(meta.group_id)
        bot_qq = int(getattr(self.ctx.bot, "qq", 0) or 0)
        if bot_qq and user_id == bot_qq:
            # Do not bounce the bot's own forwarded output back into rules
            # (prevents group-to-group forwarding cycles).
            return

        group_name = ""
        group_name_fetched = False
        for rule in sorted(self._rules):
            from_group, from_user, to_group, to_user = rule
            if from_group != 0 and from_group != group_id:
                continue
            if from_user != 0 and from_user != user_id:
                continue
            if not group_name_fetched and from_group != 0:
                group_name = await self._group_name(from_group)
                group_name_fetched = True
            display_name = await self._username(user_id, group_id)
            user_name = f"{display_name}({user_id}): "
            all_msg = user_name if from_group == 0 else group_name + " " + user_name

            if is_full_msg(message):
                nodes = [{"type": "node", "data": {"id": meta.message_id}}]
                if to_group == 0:
                    await self.ctx.bot.send(all_msg, MsgMeta("private", to_user, 0, 0))
                    await self.ctx.bot.call(
                        "send_private_forward_msg", {"user_id": to_user, "messages": nodes}
                    )
                else:
                    await self.ctx.bot.send(all_msg, MsgMeta("group", 0, to_group, 0))
                    await self.ctx.bot.call(
                        "send_group_forward_msg", {"group_id": to_group, "messages": nodes}
                    )
            else:
                if to_group == 0:
                    target = MsgMeta("private", to_user, 0, 0)
                else:
                    target = MsgMeta("group", 0, to_group, 0)
                await self.ctx.bot.send(all_msg + message, target)

    # --------------------------------------------------------------- messages
    def check(self, message: str, meta: MsgMeta | None = None) -> bool:
        # The reference listen-everything plugin never filters messages.
        return True

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        if not self._loaded:
            try:
                self._load_config()
            except (OSError, ValueError) as exc:
                self.ctx.logger.warning(f"msg_forwarder: cannot read {CONFIG_FILENAME}: {exc}")
                self._rules = set()
            self._loaded = True

        raw = message.text or ""
        normalized = trim(raw)
        if normalized == "forward.help":
            await self.ctx.bot.send(HELP_TEXT, meta)
            return
        if normalized.startswith("forward."):
            code = await self._configure(normalized, meta)
            await self.ctx.bot.send(f"done with code: {code}", meta)
            return
        await self._forward(raw, meta)

    # ------------------------------------------------------------------- meta
    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return ""


PLUGIN = MsgForwarder
