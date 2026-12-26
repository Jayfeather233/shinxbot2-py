"""Default ``poke`` event plugin: poke back when the bot is poked in a group.

Port of the C++ ``events/poke`` plugin:

* configuration lives in ``config/plugins/poke/poke.json``::

      {"users": [], "groups": []}

  ``users`` are QQ ids that must not be poked back; ``groups`` are group ids
  where the bot never reacts.
* only group pokes whose ``target_id`` is the bot itself are answered;
* a single global 3 second cooldown (``steady_clock`` in C++,
  ``time.monotonic`` here) throttles all answers;
* the answer is the ``group_poke`` OneBot action followed by the message
  ``给你一拳`` in the group.

Unlike the C++ plugin (which lets failures bubble into the global event
handler) a failing or unsupported ``group_poke`` is logged and never prevents
the text reply from being attempted.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from typing import Any

from shinxbot import MsgMeta, Plugin

__all__ = ["PLUGIN", "Poke"]

DEFAULT_CONFIG: dict[str, list[int]] = {"users": [], "groups": []}
COOLDOWN_SECONDS = 3.0
REPLY_TEXT = "给你一拳"


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value) if math.isfinite(value) else default
        if isinstance(value, str):
            return int(value.strip())
    except (TypeError, ValueError, OverflowError):
        return default
    return default


def _parse_ids(value: Any) -> frozenset[int]:
    """Parse an exclusion list (array of ids, tolerating numeric strings)."""

    if isinstance(value, bool):
        return frozenset()
    if isinstance(value, (list, tuple, set, frozenset)):
        items: Any = value
    else:
        # Be forgiving about a single id instead of a list.
        items = [value] if isinstance(value, (int, str)) else []
    ids: set[int] = set()
    for item in items:
        if isinstance(item, bool):
            continue
        number = _as_int(item, 0)
        if number > 0:
            ids.add(number)
    return frozenset(ids)


class Poke(Plugin):
    name = "poke"
    version = "1.0.0"
    description = "群内被戳一戳时回戳并回复“给你一拳”（可配置用户/群排除，3 秒冷却）"
    kind = "event"

    cooldown_seconds = COOLDOWN_SECONDS

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self.no_poke_users: frozenset[int] = frozenset()
        self.no_poke_groups: frozenset[int] = frozenset()
        self._config_loaded = False
        self._last_poke: float | None = None
        # Injectable monotonic clock; when left as None, time.monotonic() is
        # looked up on every call (so monkeypatching time.monotonic works).
        self._clock: Callable[[], float] | None = None

    def _now(self) -> float:
        if self._clock is not None:
            return float(self._clock())
        return time.monotonic()

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        self._load_state()

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        self._load_state()
        return True

    # ---------------------------------------------------------------- config
    def _load_state(self) -> None:
        try:
            data = self.ctx.load_config({"users": [], "groups": []}, "poke.json")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a broken config must not kill events
            self.ctx.logger.warning(f"failed to load poke.json: {exc}")
            if not self._config_loaded:
                self.no_poke_users = frozenset()
                self.no_poke_groups = frozenset()
                self._config_loaded = True
            return
        if not isinstance(data, dict):
            self.ctx.logger.warning("poke.json must be a JSON object; using no exclusions")
            data = {}
        self.no_poke_users = _parse_ids(data.get("users"))
        self.no_poke_groups = _parse_ids(data.get("groups"))
        self._config_loaded = True

    # ---------------------------------------------------------------- events
    async def on_event(self, event: dict[str, Any]) -> None:
        if not self._config_loaded:
            # Allows the plugin to work even if setup() was not awaited.
            self._load_state()

        # Mirrors poke::check: a group poke whose target is the bot, minus the
        # configured users/groups.
        if "group_id" not in event or event.get("sub_type") != "poke":
            return
        group_id = _as_int(event.get("group_id"))
        user_id = _as_int(event.get("user_id"))
        target_id = _as_int(event.get("target_id"))
        bot_qq = _as_int(self.ctx.bot.qq)
        if group_id <= 0 or bot_qq <= 0 or target_id != bot_qq:
            return
        if user_id in self.no_poke_users or group_id in self.no_poke_groups:
            return

        # Global cooldown.  The timestamp is consumed before the API calls,
        # exactly like the C++ plugin, so a failing poke still starts it.
        now = self._now()
        if self._last_poke is not None and now - self._last_poke < self.cooldown_seconds:
            return
        self._last_poke = now

        try:
            response = await self.ctx.bot.call(
                "group_poke", {"group_id": group_id, "user_id": user_id}
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - unsupported/failed action is non-fatal
            self.ctx.logger.warning(f"group_poke failed: {exc}")
        else:
            if isinstance(response, dict):
                status = response.get("status")
                retcode = _as_int(response.get("retcode", 0))
                if status == "failed" or retcode != 0:
                    detail = (
                        response.get("wording")
                        or response.get("msg")
                        or response.get("retcode")
                        or status
                    )
                    self.ctx.logger.warning(f"group_poke was rejected: {detail}")

        try:
            await self.ctx.bot.send(REPLY_TEXT, MsgMeta("group", 0, group_id, 0))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never bubble to the event dispatcher
            self.ctx.logger.warning(f"failed to send poke reply: {exc}")


PLUGIN = Poke
