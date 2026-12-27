from __future__ import annotations

import random
from collections import deque
from typing import Any

import pytest

import shinxbot_plugins.auto114 as auto114_module
from shinxbot import Message, MsgMeta, Plugin
from shinxbot_plugins.auto114 import (
    PACKAGE_HOMODATA_PATH,
    getans,
    load_homodata,
    parse_int64_prefix,
)
from shinxbot_plugins.auto114 import PLUGIN as AUTO114_PLUGIN
from shinxbot_plugins.dice import PLUGIN as DICE_PLUGIN
from shinxbot_plugins.dice import check_trigger
from shinxbot_plugins.dice.tokenizer import Parser, format_reply, reduce_all


class ScriptedRng:
    """Deterministic RNG accepted by the injectable dice random source."""

    def __init__(
        self,
        ints: tuple[int, ...] = (),
        floats: tuple[float, ...] = (),
        normal: Any = None,
    ) -> None:
        self.ints = deque(ints)
        self.floats = deque(floats)
        self.normal = normal
        self.int_ranges: list[tuple[int, int]] = []
        self.normal_calls: list[tuple[float, float]] = []
        self.random_calls = 0

    def randint(self, low: int, high: int) -> int:
        self.int_ranges.append((low, high))
        if self.ints:
            value = self.ints.popleft()
            assert low <= value <= high, f"scripted roll {value} outside [{low}, {high}]"
            return value
        return low

    def random(self) -> float:
        self.random_calls += 1
        return self.floats.popleft() if self.floats else 0.5

    def normalvariate(self, mu: float, sigma: float) -> float:
        self.normal_calls.append((mu, sigma))
        return self.normal(mu, sigma) if self.normal else mu


class RecordingBot:
    def __init__(self) -> None:
        self.sent: list[tuple[str, MsgMeta]] = []
        self.actions: list[tuple[str, Any]] = []

    async def send(self, text: str, meta: MsgMeta) -> dict[str, Any]:
        self.sent.append((text, meta))
        return {"status": "ok", "retcode": 0, "data": {"message_id": 1}}

    async def call(self, action: str, payload: Any = None) -> dict[str, Any]:
        self.actions.append((action, payload))
        return {"status": "ok", "retcode": 0, "data": None}


class RecordingLogger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.errors: list[str] = []

    def info(self, message: str) -> None:
        self.infos.append(message)

    def error(self, message: str) -> None:
        self.errors.append(message)


class FakeCtx:
    def __init__(self, root: Any) -> None:
        self.root = root
        self.resource_root = root / "resource"
        self.bot = RecordingBot()
        self.logger = RecordingLogger()


def _meta(message_id: int = 77) -> MsgMeta:
    return MsgMeta("group", 20001, 30001, message_id)


def _message(text: str, message_id: int = 77) -> tuple[Message, MsgMeta]:
    meta = _meta(message_id)
    return Message(text, meta), meta


# --------------------------------------------------------------------- dice


@pytest.mark.parametrize(
    ("expression", "canonical"),
    [
        ("2+3*4", "2+3*4"),
        ("(2+3)*4", "(2+3)*4"),
        ("2*(3+4)", "2*(3+4)"),
        ("10-3-2", "10-3-2"),
        ("2^3^2", "2^3^2"),
        ("-2*3", "(-2)*3"),
        ("2*-3", "2*(-3)"),
        ("min(1+2)", "min(1+2)"),
        ("min(1,2,3)", "min(1,2,3)"),
        ("max(1,max(2,3))", "max(1,2,3)"),
        ("d(2d6)", "d2d6"),
        ("(1d6)d6", "1d6d6"),
    ],
)
def test_dice_parser_canonical_output(expression: str, canonical: str) -> None:
    assert Parser(expression).parse().output() == canonical


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("1+2*3", "1+2*3\n=7"),
        ("(1+2)*3", "(1+2)*3\n=9"),
        ("10-3-2", "10-3-2\n=5"),
        ("2^3^2", "2^3^2\n=64"),
        ("1/3", "1/3\n=0.333333"),
        ("2/3", "2/3\n=0.666667"),
        ("(-5)/2", "(-5)/2\n=-2.500000"),
        ("5/(-2)", "5/(-2)\n=-2.500000"),
        ("1/0", "1/0\n=0"),
        ("-2*3", "(-2)*3\n=-6"),
        ("2*-3", "2*(-3)\n=-6"),
    ],
)
def test_dice_arithmetic_precedence_and_number_formatting(expression: str, expected: str) -> None:
    assert format_reply(expression, ScriptedRng()) == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        # Outside int32 use shortest round-trip notation, never fixed 99999....
        ("100^100", "100^100\n=1e200"),
        ("2^100", "2^100\n=1.2676506002282294e30"),
        ("100^15", "100^15\n=1e30"),
        ("(-100)^99", "(-100)^99\n=-1e198"),
        ("10^10", "10^10\n=10000000000"),
        # Small values keep the historical C++ six-decimal rendering.
        ("1/3", "1/3\n=0.333333"),
        ("2^30", "2^30\n=1073741824"),
    ],
)
def test_dice_large_numbers_use_concise_decimal_notation(expression: str, expected: str) -> None:
    assert format_reply(expression, ScriptedRng()) == expected


@pytest.mark.parametrize(
    ("expression", "rolls", "expected", "ranges"),
    [
        (
            "d20",
            (5,),
            "d20\n=(d20=5)\n=5",
            [(1, 20)],
        ),
        (
            "3d6",
            (4, 2, 5),
            "3d6\n=(3d6=11=(4+2+5))\n=11",
            [(1, 6), (1, 6), (1, 6)],
        ),
        (
            "3d6+5",
            (4, 2, 5),
            "3d6+5\n=(3d6=11=(4+2+5))+5\n=16",
            [(1, 6), (1, 6), (1, 6)],
        ),
        (
            "2d6+2d4+3",
            (2, 5, 1, 3),
            "2d6+2d4+3\n=(2d6=7=(2+5))+(2d4=4=(1+3))+3\n=14",
            [(1, 6), (1, 6), (1, 4), (1, 4)],
        ),
    ],
)
def test_dice_trace_with_injected_rng(
    expression: str,
    rolls: tuple[int, ...],
    expected: str,
    ranges: list[tuple[int, int]],
) -> None:
    rng = ScriptedRng(rolls)
    assert format_reply(expression, rng) == expected
    assert rng.int_ranges == ranges


def test_dice_accepts_seeded_stdlib_random() -> None:
    rng = random.Random(123)
    assert format_reply("2d6+1", rng) == "2d6+1\n=(2d6=4=(1+3))+1\n=5"
    assert format_reply("2d6+1", random.Random(123)) == ("2d6+1\n=(2d6=4=(1+3))+1\n=5")


@pytest.mark.parametrize(
    ("expression", "rolls", "expected"),
    [
        (
            "min(3d6)",
            (4, 2, 5),
            "min(3d6)\n=(3d6min=2=(4,2,5))\n=2",
        ),
        (
            "max(2d6)",
            (2, 5),
            "max(2d6)\n=(2d6max=5=(2,5))\n=5",
        ),
        (
            "min(2d6,3d4)",
            (3, 4, 1, 2, 1),
            "min(2d6,3d4)\n=min((2d6=7=(3+4)),(3d4=4=(1+2+1)))\n=min(7,4)=4\n=4",
        ),
        (
            "min(3d6)+max(2d4)",
            (4, 2, 5, 1, 4),
            "min(3d6)+max(2d4)\n=(3d6min=2=(4,2,5))+(2d4max=4=(1,4))\n=6",
        ),
        (
            "min(max(3d6))",
            (4, 2, 5),
            "min(max(3d6))\n=min((3d6max=5=(4,2,5)))\n=5",
        ),
        (
            "min(d6)",
            (4,),
            "min(d6)\n=(d6=4)\n=4",
        ),
        (
            "d(2d6)",
            (3, 4, 2),
            "d2d6\n=d(2d6=7=(3+4))\n=(d7=2)\n=2",
        ),
        (
            "(1d6)d6",
            (3, 2, 5, 1),
            "1d6d6\n=(1d6=3)d6\n=(3d6=8=(2+5+1))\n=8",
        ),
        (
            "min(1,2)",
            (),
            "min(1,2)\n=min(1,2)=1\n=1",
        ),
        (
            "2*min(1,2)",
            (),
            "2*min(1,2)\n=2*(min(1,2)=1)\n=2",
        ),
    ],
)
def test_dice_nested_min_max_and_dice_rendering(
    expression: str, rolls: tuple[int, ...], expected: str
) -> None:
    assert format_reply(expression, ScriptedRng(rolls)) == expected


def test_dice_roll_count_thresholds_and_normal_approximation() -> None:
    # 19 dice: every roll appears in the trace.
    rng = ScriptedRng((1,) * 19)
    out = format_reply("19d6", rng)
    assert out == ("19d6\n=(19d6=19=(" + "+".join(["1"] * 19) + "))\n=19")
    assert len(rng.int_ranges) == 19

    # 20 dice: still rolled individually, but the trace only keeps the sum.
    rng = ScriptedRng((1,) * 20)
    assert format_reply("20d6", rng) == "20d6\n=(20d6=20)\n=20"
    assert len(rng.int_ranges) == 20

    # 100 dice in SUM mode use the normal approximation: one normal sample.
    rng = ScriptedRng(normal=lambda mu, sigma: mu)
    assert format_reply("100d6", rng) == "100d6\n=(100d6=350)\n=350"
    assert rng.int_ranges == []
    assert len(rng.normal_calls) == 1
    mean, stddev = rng.normal_calls[0]
    assert mean == 350.0
    assert stddev == pytest.approx(17.07825127659933)


@pytest.mark.parametrize(
    ("sample", "expected_total"),
    [
        (350.4, 350),
        (350.5, 351),  # std::round is half away from zero
        (-1000.0, 100),  # clamped to at least num
        (9999.0, 600),  # clamped to at most num * sides
    ],
)
def test_dice_normal_approximation_rounding_and_clamping(
    sample: float, expected_total: int
) -> None:
    rng = ScriptedRng(normal=lambda mu, sigma: sample)
    assert format_reply("100d6", rng) == (f"100d6\n=(100d6={expected_total})\n={expected_total}")


def test_dice_order_statistic_thresholds() -> None:
    rolls = (5, 2, 6) + (4,) * 17
    rng = ScriptedRng(rolls)
    assert format_reply("min(20d6)", rng) == "min(20d6)\n=(20d6min=2)\n=2"
    assert len(rng.int_ranges) == 20
    assert rng.normal_calls == []

    rolls = (5, 6, 2) + (4,) * 17
    rng = ScriptedRng(rolls)
    assert format_reply("max(20d6)", rng) == "max(20d6)\n=(20d6max=6)\n=6"
    assert len(rng.int_ranges) == 20

    # 100+ dice in min/max mode use one order-statistic uniform sample.
    rng = ScriptedRng(floats=(0.25,))
    assert format_reply("min(100d6)", rng) == "min(100d6)\n=(100d6min=1)\n=1"
    assert rng.random_calls == 1
    assert rng.int_ranges == []

    rng = ScriptedRng(floats=(0.25,))
    assert format_reply("max(100d6)", rng) == "max(100d6)\n=(100d6max=6)\n=6"
    assert rng.random_calls == 1
    assert rng.int_ranges == []

    # Invalid side counts produce zero without sampling or crashing.
    rng = ScriptedRng()
    assert format_reply("100d0", rng) == "100d0\n=(100d0=0)\n=0"
    assert rng.normal_calls == []
    assert rng.int_ranges == []

    rng = ScriptedRng()
    assert format_reply("min(100d0)", rng) == "min(100d0)\n=(100d0min=0)\n=0"
    assert rng.random_calls == 0


def test_dice_trace_truncation_at_300_chars() -> None:
    five_terms = "+".join(["19d6"] * 5)
    six_terms = "+".join(["19d6"] * 6)

    five_tree = Parser(five_terms).parse()
    five_trace_len = sum(2 + len(step) for step in reduce_all(five_tree, ScriptedRng()))
    six_tree = Parser(six_terms).parse()
    six_trace_len = sum(2 + len(step) for step in reduce_all(six_tree, ScriptedRng()))
    assert five_trace_len == 255 < 300
    assert six_trace_len == 306 >= 300

    expanded = format_reply(five_terms, ScriptedRng())
    assert "\n=(19d6=19=(" in expanded
    assert expanded.endswith("\n=95")

    compact = format_reply(six_terms, ScriptedRng())
    assert "\n=" not in compact
    assert compact == six_terms + " = 114"


def test_dice_trigger_check_semantics() -> None:
    assert check_trigger("d20")
    assert check_trigger("D20")
    assert check_trigger("hello d")
    assert check_trigger(".5")
    assert not check_trigger(".")
    assert not check_trigger("hello")
    assert not check_trigger(" .5")
    assert not check_trigger("")


@pytest.mark.asyncio
async def test_dice_plugin_cq_reply_and_silent_malformed_handling(tmp_path) -> None:
    ctx = FakeCtx(tmp_path)
    plugin = DICE_PLUGIN(ctx)
    assert plugin.name == "dice"
    assert plugin.check("d20")
    plugin.rng = ScriptedRng((4,))

    message, meta = _message("  .d6  ", 77)
    await plugin.on_message(message, meta)
    assert ctx.bot.sent == [("[CQ:reply,id=77]d6\n=(d6=4)\n=4", meta)]
    assert ctx.logger.infos == ["dice_module: user 20001 rolled d6"]
    assert ctx.logger.errors == []

    # Non-triggering messages and malformed expressions send nothing.
    for text in ("hello", ".", "d", "1d", "d6+", "1+", "min(1,2", ".@", "3d"):
        message, meta = _message(text, 78)
        await plugin.on_message(message, meta)
    assert len(ctx.bot.sent) == 1
    assert ctx.logger.errors == []


# ------------------------------------------------------------------ auto114


def test_auto114_homodata_packaged_table() -> None:
    table = load_homodata(PACKAGE_HOMODATA_PATH)
    assert len(table) == 520
    assert table[0] == (114514, "114514")
    assert table[1] == (58596, "114*514")
    assert table[-3:] == [
        (1, "11/(45-1)*4"),
        (0, "(1-1)*4514"),
        (-1, "11-4-5+1-4"),
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "(1-1)*4514"),
        (1, "11/(45-1)*4"),
        (10, "-11/4+51/4"),
        (42, "11+45-14"),
        (114, "11*4+5*14"),
        (58596, "114*514"),
        (114514, "114514"),
        (114515, "114514+11/(45-1)*4"),
        (229028, "(-11+4-5+14)*(114514)+(1-1)*4514"),
        (
            10**12,
            "((1+1+4+5*14)*(114514)+114*51*4+114*51+4+(1+1)*4*51+4+1-14+5+14)*"
            "(114514)+114*514+114*51*4+(1+1451)/4+11/(45-1)*4",
        ),
        (-1, "(11-4-5+1-4)*(11/(45-1)*4)"),
        (-10, "(11-4-5+1-4)*(-11/4+51/4)"),
        (-114514, "(11-4-5+1-4)*(114514)"),
        (
            -229028,
            "(11-4-5+1-4)*((-11+4-5+14)*(114514)+(1-1)*4514)",
        ),
        (-(1 << 63), "No bigInt"),
    ],
)
def test_auto114_getans_known_values(value: int, expected: str) -> None:
    assert getans(value, load_homodata(PACKAGE_HOMODATA_PATH)) == expected


def test_auto114_getans_missing_table_is_graceful() -> None:
    assert getans(0, []) == "Unexpected error"
    assert getans(114514, []) == "Unexpected error"
    assert getans(-1, []) == "(11-4-5+1-4)*(Unexpected error)"
    assert getans(-5, []) == "(11-4-5+1-4)*(Unexpected error)"
    assert getans(-(1 << 63), []) == "No bigInt"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("   ", 0),
        ("123", 123),
        ("  -42xyz", -42),
        ("+17", 17),
        ("12.9", 12),
        ("abc", 0),
        ("+", 0),
        ("-", 0),
        ("\t\n-0", 0),
        ("9223372036854775807", (1 << 63) - 1),
        ("9223372036854775808", (1 << 63) - 1),
        ("99999999999999999999999999", (1 << 63) - 1),
        ("-9223372036854775808", -(1 << 63)),
        ("-9223372036854775809", -(1 << 63)),
    ],
)
def test_auto114_int64_stream_prefix_parsing(text: str, expected: int) -> None:
    assert parse_int64_prefix(text) == expected


@pytest.mark.asyncio
async def test_auto114_plugin_prefix_special_reply_and_mark_read(tmp_path) -> None:
    ctx = FakeCtx(tmp_path)
    plugin = AUTO114_PLUGIN(ctx)
    assert plugin.name == "auto114"
    await plugin.setup()
    assert ctx.logger.errors == []

    cases = [
        ("*homo 114514", "这么臭的数字有必要论证吗（恼）"),
        ("homo 0", "0=(1-1)*4514"),
        ("homo -10", "-10=(11-4-5+1-4)*(-11/4+51/4)"),
        ("*homo   42extra", "42=11+45-14"),
        ("homo 114515", "114515=114514+11/(45-1)*4"),
        ("homo -9223372036854775808", "-9223372036854775808=No bigInt"),
        ("homo ", "0=(1-1)*4514"),
    ]
    for message_id, (text, expected_reply) in enumerate(cases, start=80):
        message, meta = _message(text, message_id)
        await plugin.on_message(message, meta)
        assert ctx.bot.actions[-1] == (
            "mark_msg_as_read",
            {"message_id": message_id},
        )
        assert ctx.bot.sent[-1] == (expected_reply, meta)

    assert len(ctx.bot.sent) == len(cases)
    assert ctx.logger.infos == ["auto114 at group 30001 by user 20001" for _ in cases]

    # Prefix matching is exact and case-sensitive; nothing is sent or marked read.
    sent_before = len(ctx.bot.sent)
    actions_before = len(ctx.bot.actions)
    infos_before = len(ctx.logger.infos)
    for text in (
        " homo 1",
        "homo",
        "homo1",
        "*homo",
        "HOMO 1",
        "xhomo 1",
        "homo\t1",
    ):
        message, meta = _message(text, 99)
        await plugin.on_message(message, meta)
    assert len(ctx.bot.sent) == sent_before
    assert len(ctx.bot.actions) == actions_before
    assert len(ctx.logger.infos) == infos_before


@pytest.mark.asyncio
async def test_auto114_plugin_resource_fallback_and_missing_resource(tmp_path, monkeypatch) -> None:
    packaged_missing = tmp_path / "no-package-homodata.txt"

    fallback_root = tmp_path / "fallback"
    fallback_file = fallback_root / "resource" / "auto114" / "homodata.txt"
    fallback_file.parent.mkdir(parents=True)
    fallback_file.write_text("100 HUNDRED\n0 ZERO\n", encoding="utf-8")
    monkeypatch.setattr(auto114_module, "PACKAGE_HOMODATA_PATH", packaged_missing)
    ctx = FakeCtx(fallback_root)
    plugin = AUTO114_PLUGIN(ctx)
    await plugin.setup()
    assert ctx.logger.errors == []
    message, meta = _message("homo 100", 90)
    await plugin.on_message(message, meta)
    assert ctx.bot.sent[-1] == ("100=HUNDRED", meta)
    assert len(plugin._ensure_table()) == 2

    # Neither package data nor resource data: log once and stay usable but empty.
    empty_root = tmp_path / "empty"
    ctx = FakeCtx(empty_root)
    plugin = AUTO114_PLUGIN(ctx)
    await plugin.setup()
    expected_missing = empty_root / "resource" / "auto114" / "homodata.txt"
    assert ctx.logger.errors == [f"Missing file: {expected_missing}"]
    message, meta = _message("homo 5", 91)
    await plugin.on_message(message, meta)
    assert ctx.bot.sent[-1] == ("5=Unexpected error", meta)
    message, meta = _message("homo -9223372036854775808", 92)
    await plugin.on_message(message, meta)
    assert ctx.bot.sent[-1] == ("-9223372036854775808=No bigInt", meta)
    assert len(ctx.logger.errors) == 1


@pytest.mark.asyncio
async def test_plugin_identity_and_help(tmp_path) -> None:
    assert issubclass(DICE_PLUGIN, Plugin)
    assert issubclass(AUTO114_PLUGIN, Plugin)
    dice = DICE_PLUGIN(FakeCtx(tmp_path))
    auto114 = AUTO114_PLUGIN(FakeCtx(tmp_path))
    assert await dice.help(None) == (
        "骰子投掷：输入如 d20、3d6、3d6+5、2d6+2d4+3、"
        "min(3d6)、max(2d6)、.2d6+2d4+3 的表达式进行投掷"
    )
    assert await auto114.help(None) == "恶臭数字论证器：*homo <数字>"
