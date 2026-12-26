"""Default ``friendadd`` event plugin: forward friend requests to ``auto_approve``.

Port of the C++ ``events/friendadd`` plugin.  Every friend request carrying a
``flag`` is injected into the normal message pipeline as an internal
``APPROVE_FRIEND_REQUEST`` (1001) message; ``auto_approve`` decides whether
the request is actually approved.
"""

from __future__ import annotations

import math
from typing import Any

from shinxbot import Plugin
from shinxbot.internal import InternalType, make_internal_message

__all__ = ["PLUGIN", "FriendAdd"]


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


class FriendAdd(Plugin):
    name = "friendadd"
    version = "1.0.0"
    description = "转发好友请求给 auto_approve（内部消息 1001）"
    kind = "event"

    async def on_event(self, event: dict[str, Any]) -> None:
        # Same predicate as the C++ friendadd::check plus the flag guard from
        # friendadd::process (a matching request without a flag is ignored).
        if event.get("post_type") != "request" or event.get("request_type") != "friend":
            return
        if "flag" not in event:
            return
        await self.ctx.bot.inject_message(
            make_internal_message(
                InternalType.APPROVE_FRIEND_REQUEST,
                _flag_text(event.get("flag")),
                0,
                _as_id(event.get("user_id")),
            )
        )


PLUGIN = FriendAdd
