"""Default ``talkative`` event plugin: announce the group's "龙王" honour.

Port of the C++ ``events/talkative`` plugin.  When a notice carries
``honor_type == "talkative"`` the group is told who earned the talkative
dragon badge.
"""

from __future__ import annotations

import math
from typing import Any

from shinxbot import MsgMeta, Plugin

__all__ = ["PLUGIN", "Talkative"]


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


class Talkative(Plugin):
    name = "talkative"
    version = "1.0.0"
    description = "群龙王标识提醒"
    kind = "event"

    async def on_event(self, event: dict[str, Any]) -> None:
        # talkative::check only looks at honor_type (no post_type/notice_type
        # requirement); the runtime has already restricted us to request/notice.
        if event.get("honor_type") != "talkative":
            return
        group_id = _as_id(event.get("group_id"))
        user_id = _as_id(event.get("user_id"))
        self.ctx.logger.info(f"talkative at group {group_id}")
        await self.ctx.bot.send(
            f"[CQ:at,qq={user_id}] 获得了龙王标识！",
            MsgMeta("group", 0, group_id, 0),
        )


PLUGIN = Talkative
