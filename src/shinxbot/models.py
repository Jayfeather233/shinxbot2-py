"""Small value objects shared by the runtime and plugins."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class HelpLevel(StrEnum):
    """Who is asking for help."""

    PUBLIC_ONLY = "public_only"
    GROUP_ADMIN = "group_admin"
    BOT_ADMIN = "bot_admin"


@dataclass(slots=True)
class MsgMeta:
    """Where a message came from.

    ``message_type`` is one of ``group``, ``private`` or ``internal``.
    ``message_id`` is the OneBot message id for ordinary messages and a small
    synthetic id for internal messages (see :mod:`shinxbot.internal`).
    """

    message_type: str = ""
    user_id: int = 0
    group_id: int = 0
    message_id: int = 0

    def for_user(self, user_id: int) -> MsgMeta:
        return MsgMeta("private", int(user_id), 0, 0)

    def for_group(self, group_id: int, user_id: int = 0) -> MsgMeta:
        return MsgMeta("group", int(user_id), int(group_id), 0)


@dataclass(slots=True)
class Message:
    """A normalized incoming message.

    ``text`` is the CQ-code string used by most ported plugins. ``segments`` is
    the OneBot message-segment array (always a list, even when the incoming
    message was a CQ string). ``raw`` keeps the original event as received.
    """

    text: str
    meta: MsgMeta
    segments: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    raw_message: str | None = None

    @property
    def message_type(self) -> str:
        return self.meta.message_type

    @property
    def user_id(self) -> int:
        return self.meta.user_id

    @property
    def group_id(self) -> int:
        return self.meta.group_id

    @property
    def message_id(self) -> int:
        return self.meta.message_id


@dataclass(slots=True)
class CommandResult:
    """Result of a plugin-management operation, suitable for chat replies."""

    ok: bool
    message: str


__all__ = ["CommandResult", "HelpLevel", "Message", "MsgMeta"]
