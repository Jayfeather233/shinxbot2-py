"""Default ``groupinvite`` event plugin: forward group invites to ``auto_approve``.

Port of the C++ ``events/groupinvite`` plugin.  Group invitation requests are
injected into the message pipeline as internal ``APPROVE_GROUP_INVITE`` (1002)
messages; ``auto_approve`` performs the actual approval.
"""

from __future__ import annotations

import math
from typing import Any

from shinxbot import Plugin
from shinxbot.internal import InternalType, make_internal_message

__all__ = ["PLUGIN", "GroupInvite"]


def _as_id(value: Any) -> int:
    """Best-effort ``asUInt64`` replacement that never raises on bad input."""

    try:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return max(value, 0)
        if isinstance(value, float):
            return max(int(value), 0) if math.isfinite(value) else 0
        if isinstance(value, str):
            return max(int(value.strip()), 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return 0


def _flag_text(value: Any) -> str:
    """Convert a request flag to the string payload accepted by auto_approve."""

    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return ""


class GroupInvite(Plugin):
    name = "groupinvite"
    version = "1.0.0"
    description = "转发群邀请请求给 auto_approve（内部消息 1002）"
    kind = "event"

    async def on_event(self, event: dict[str, Any]) -> None:
        # Mirrors groupinvite::check: post_type=request, request_type=group,
        # sub_type=invite and a present flag.  A missing flag makes the C++
        # process() return early as well.
        if event.get("post_type") != "request":
            return
        if event.get("request_type") != "group" or event.get("sub_type") != "invite":
            return
        if "flag" not in event:
            return
        await self.ctx.bot.inject_message(
            make_internal_message(
                InternalType.APPROVE_GROUP_INVITE,
                _flag_text(event.get("flag")),
                _as_id(event.get("group_id")),
                _as_id(event.get("user_id")),
            )
        )


PLUGIN = GroupInvite
