"""Default ``luck`` function plugin: today's luck value (``jrrp``).

The C++ reference computes::

    std::mt19937 rng(conf.user_id + date_int);
    std::uniform_int_distribution<int> dist(1, 100);
    int luck_val = dist(rng);

``std::mt19937`` is the standard 32-bit Mersenne Twister and the seed passed
to the engine is reduced modulo 2**32.  The reference container is Debian 12
(libstdc++ from GCC 12) whose ``uniform_int_distribution<int>(1, 100)`` uses
Lemire's nearly divisionless algorithm for a full 32-bit generator, with a
64-bit product and a rejection threshold of ``(-100) % 100 == 96`` in uint32
arithmetic.  Both pieces are implemented in pure Python below so the result is
identical to the C++ plugin on every platform.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import trim

__all__ = [
    "ALIASES",
    "BEIJING_TZ",
    "MT19937",
    "PLUGIN",
    "Luck",
    "beijing_date_int",
    "luck_value",
    "uniform_int_1_100",
]

BEIJING_TZ = timezone(timedelta(hours=8))
ALIASES = frozenset({"jrrp", ".jrrp", "今日人品", ".今日人品"})

# std::mt19937 parameters (N3337 / cppreference).
_N = 624
_M = 397
_MATRIX_A = 0x9908B0DF
_UPPER_MASK = 0x80000000
_LOWER_MASK = 0x7FFFFFFF
_TEMPERING_MASK_B = 0x9D2C5680
_TEMPERING_MASK_C = 0xEFC60000
_INIT_MULTIPLIER = 1812433253
_U32_MASK = 0xFFFFFFFF

# libstdc++ GCC 12 _S_nd<64-bit, 32-bit> rejection threshold for range 100.
_UNIFORM_RANGE = 100
_UNIFORM_THRESHOLD = ((1 << 32) - _UNIFORM_RANGE) % _UNIFORM_RANGE  # 96


class MT19937:
    """Pure Python ``std::mt19937`` with the standard 32-bit seeding.

    ``seed`` follows ``mersenne_twister_engine::seed(result_type)``: only the
    low 32 bits are used and the state is initialized with multiplier
    1812433253.  ``next_uint32`` returns the tempered output.
    """

    __slots__ = ("_state", "_index")

    def __init__(self, seed: int = 5489) -> None:
        self._state = [0] * _N
        self._index = _N
        self.seed(seed)

    def seed(self, seed: int) -> None:
        x = int(seed) & _U32_MASK
        state = self._state
        state[0] = x
        for i in range(1, _N):
            x = (_INIT_MULTIPLIER * (x ^ (x >> 30)) + i) & _U32_MASK
            state[i] = x
        self._index = _N

    def _twist(self) -> None:
        state = self._state
        for i in range(_N):
            y = (state[i] & _UPPER_MASK) | (state[(i + 1) % _N] & _LOWER_MASK)
            value = state[(i + _M) % _N] ^ (y >> 1)
            if y & 1:
                value ^= _MATRIX_A
            state[i] = value & _U32_MASK
        self._index = 0

    def next_uint32(self) -> int:
        if self._index >= _N:
            self._twist()
        y = self._state[self._index]
        self._index += 1
        y ^= y >> 11
        y ^= (y << 7) & _TEMPERING_MASK_B
        y ^= (y << 15) & _TEMPERING_MASK_C
        y ^= y >> 18
        return y & _U32_MASK

    def __call__(self) -> int:
        return self.next_uint32()


def uniform_int_1_100(rng: Callable[[], int]) -> int:
    """libstdc++ (GCC 12) ``uniform_int_distribution<int>(1, 100)(rng)``.

    ``rng`` must be a full-range 32-bit generator such as :class:`MT19937`.
    For a 32-bit generator this is Lemire's nearly divisionless algorithm:
    multiply the draw by 100 in 64 bits, reject only when the low 32 bits are
    below the threshold after a first low-word check, then return the high
    word plus one.
    """

    while True:
        product = (int(rng()) & _U32_MASK) * _UNIFORM_RANGE
        low = product & _U32_MASK
        if low < _UNIFORM_RANGE and low < _UNIFORM_THRESHOLD:
            continue
        return (product >> 32) + 1


def luck_value(user_id: int, date_int: int) -> int:
    """Return today's value in ``[1, 100]`` for ``user_id`` on ``YYYYMMDD``."""

    seed = (int(user_id) + int(date_int)) & _U32_MASK
    return uniform_int_1_100(MT19937(seed))


def _utcnow() -> datetime:
    return datetime.now(UTC)


def beijing_date_int(now: datetime | None = None) -> int:
    """Return the Beijing (UTC+8) calendar date as ``YYYYMMDD``.

    The C++ plugin adds eight hours to the system clock and reads ``gmtime``,
    so it always uses UTC+8 regardless of the bot's configured timezone.
    Naive datetimes are interpreted as UTC.
    """

    if now is None:
        now = _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    beijing = now.astimezone(BEIJING_TZ)
    return beijing.year * 10000 + beijing.month * 100 + beijing.day


class Luck(Plugin):
    name = "luck"
    version = "1.0.0"
    description = "今日人品：查看今天的人品值"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        # Tests may inject a clock returning a datetime (aware or naive UTC).
        self.now: Callable[[], datetime] | None = None

    def _date_int(self) -> int:
        return beijing_date_int(self.now() if self.now is not None else None)

    @staticmethod
    def check(message: str) -> bool:
        return trim(message) in ALIASES

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        if not self.check(message.text):
            return
        date_int = self._date_int()
        value = luck_value(meta.user_id, date_int)
        reply = f"[CQ:reply,id={meta.message_id}]你今天的人品值是{value}"
        await self.ctx.bot.send(reply, meta)
        self.ctx.logger.info(f"luck_module: user {meta.user_id} got {value}")

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return "今日人品：查看今天的人品值"

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        return False


PLUGIN = Luck
