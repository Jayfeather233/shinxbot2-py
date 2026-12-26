"""Tests for the ``cat``, ``msg_forwarder`` and ``forwardgenerator`` plugins.

No test touches the real network: OneBot calls go to the in-process
``FakeOneBot`` HTTP server and forward-generator downloads use an in-memory
fake HTTP client plus an injected public-IP resolver.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from conftest import FakeOneBot

import shinxbot_plugins.cat as cat_module
import shinxbot_plugins.forwardgenerator as generator_module
import shinxbot_plugins.msg_forwarder as forwarder_module
from shinxbot import Message, MsgMeta, Plugin
from shinxbot.config import AppConfig
from shinxbot.cq import trim
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime

OP = 10001
ADMIN_A = 10002
ADMIN_AB = 10003
OTHER = 20002
GROUP_A = 30001
GROUP_B = 30002
GROUP_C = 30003
BOT_QQ = 10000

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CAT_TEXT = json.loads(
    (PROJECT_ROOT / "resource" / "cat" / "cat_text.json").read_text(encoding="utf-8")
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
class NamedGroupOneBot(FakeOneBot):
    """FakeOneBot that also answers ``get_group_info`` for named groups."""

    def __init__(self) -> None:
        super().__init__()
        self.group_names: dict[int, str] = {}

    async def _handle(self, request: web.Request) -> web.Response:
        action = request.match_info["action"]
        if action == "get_group_info":
            if request.method == "POST":
                try:
                    payload = await request.json()
                except Exception:
                    payload = None
            else:
                payload = dict(request.query)
            self.calls.append(
                {
                    "method": request.method,
                    "action": action,
                    "payload": payload,
                    "authorization": request.headers.get("Authorization"),
                }
            )
            group_id = int((payload or {}).get("group_id", 0))
            name = self.group_names.get(group_id)
            if name is None:
                return web.json_response({"status": "failed", "retcode": 1, "data": None})
            return web.json_response(
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"group_id": group_id, "group_name": name},
                }
            )
        return await super()._handle(request)


@pytest.fixture
async def onebot() -> AsyncIterator[NamedGroupOneBot]:
    server = NamedGroupOneBot()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


def make_config(fake: FakeOneBot, operators: list[int] | None = None) -> AppConfig:
    config = AppConfig()
    config.onebot.api_base = fake.api_base
    config.onebot.listen_port = 0
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.request_timeout = 5.0
    config.admin.operators = operators or [OP]
    config.recovery.enabled = False
    return config


async def start_runtime(fake: FakeOneBot, root: Path, plugins: list[str]) -> BotRuntime:
    paths = RuntimePaths.at(root)
    core = root / "data" / "core"
    core.mkdir(parents=True, exist_ok=True)
    (core / "plugins.json").write_text(
        json.dumps({"version": 1, "enabled": list(plugins), "external": {}}),
        encoding="utf-8",
    )
    runtime = BotRuntime(paths, make_config(fake))
    await runtime.start()
    return runtime


@asynccontextmanager
async def running(fake: FakeOneBot, root: Path, plugins: list[str]) -> AsyncIterator[BotRuntime]:
    runtime = await start_runtime(fake, root, plugins)
    try:
        yield runtime
    finally:
        await runtime.stop()


def private_event(text: str, uid: int, mid: int = 1) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "message_id": mid,
        "user_id": uid,
        "group_id": 0,
        "message": text,
        "raw_message": text,
    }


def group_event(text: str, uid: int, gid: int, mid: int = 1) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "message_id": mid,
        "user_id": uid,
        "group_id": gid,
        "message": text,
        "raw_message": text,
    }


def last_sent(fake: FakeOneBot) -> str:
    return fake.sent_messages()[-1]["message"]


class SeqRng:
    """Scripted ``randrange`` provider; returns 0 when the script is exhausted."""

    def __init__(self, values: list[int] | None = None) -> None:
        self.values = list(values or [])
        self.calls: list[int] = []

    def randrange(self, limit: int) -> int:
        self.calls.append(limit)
        if limit <= 0:
            return 0
        value = self.values.pop(0) if self.values else 0
        return value % limit


class Clock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ===========================================================================
# cat
# ===========================================================================
def cat_data_dir(root: Path) -> Path:
    return root / "data" / "plugins" / "cat"


def seed_cat(root: Path, user_id: int, state: dict[str, Any]) -> None:
    data_dir = cat_data_dir(root)
    users = data_dir / "users"
    users.mkdir(parents=True, exist_ok=True)
    (users / f"{user_id}.json").write_text(json.dumps(state), encoding="utf-8")
    (data_dir / "user_list.json").write_text(json.dumps([user_id]), encoding="utf-8")


def read_cat(root: Path, user_id: int) -> dict[str, Any]:
    path = cat_data_dir(root) / "users" / f"{user_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def base_cat(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "name": "Whiskers",
        "color": "black",
        "pattern": "solid",
        "food": 50,
        "water": 50,
        "affection": 50,
        "visit": int(time.time()),
        "place": 0,
    }
    state.update(overrides)
    return state


def rendered(items: list[str], name: str) -> set[str]:
    return {item.replace("{cat_name}", name) for item in items}


def test_cat_exports() -> None:
    assert issubclass(cat_module.PLUGIN, Plugin)
    assert cat_module.PLUGIN.name == "cat"
    assert cat_module.PLUGIN.kind == "function"
    assert cat_module.PLUGIN.description


async def test_cat_default_random_and_clock_work(tmp_path: Path, onebot: NamedGroupOneBot) -> None:
    seeded = base_cat(name="Lucky", affection=60, visit=int(time.time()))
    seed_cat(tmp_path, OTHER, seeded)
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        assert plugin._clock is time.time
        await runtime.submit_event(private_event("*cat.feed", OTHER, 1))
        assert last_sent(onebot) in rendered(CAT_TEXT["feed"]["hungry"], "Lucky")
        state = read_cat(tmp_path, OTHER)
        assert (state["food"], state["water"], state["affection"]) == (60, 55, 65)
        assert abs(state["visit"] - time.time()) < 30

        # Adopting with the default RNG still yields one of the configured templates.
        await runtime.submit_event(private_event("*cat.adopt Lucky", 10008, 2))
        reply = last_sent(onebot)
        assert reply.split("\n", 1)[0] in rendered(CAT_TEXT["adopt"], "Lucky")
        assert "\nname:\tLucky\n" in reply
        state = read_cat(tmp_path, 10008)
        assert state["color"] in cat_module.COLORS
        assert state["pattern"] in cat_module.PATTERNS
        assert 0 <= state["place"] < 4


async def test_cat_help_adopt_rename_and_restart_persistence(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    data_dir = cat_data_dir(tmp_path)
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        # place=2 (bedroom), color=white, pattern=calico, adopt template #0
        plugin._rng = SeqRng([2, 1, 3, 0])

        await runtime.submit_event(private_event("*cat.help", OTHER, 1))
        assert last_sent(onebot) == cat_module.HELP_TEXT
        assert not (data_dir / "users").exists()
        assert json.loads((data_dir / "user_list.json").read_text(encoding="utf-8")) == []

        # Leading/trailing ASCII whitespace is trimmed, like cmd_strip_prefix.
        await runtime.submit_event(private_event("  *cat.help  ", OTHER, 2))
        assert last_sent(onebot) == cat_module.HELP_TEXT

        await runtime.submit_event(private_event("*cat.pat", OTHER, 3))
        assert last_sent(onebot) == cat_module.NO_CAT_TEXT

        await runtime.submit_event(private_event("*cat.adopt", OTHER, 4))
        assert last_sent(onebot) == "Please give it a name"

        await runtime.submit_event(private_event("*cat.adopt Whiskers", OTHER, 5))
        reply = last_sent(onebot)
        assert reply.split("\n", 1)[0] == "You adopted a new cat named Whiskers!"
        assert "\n".join(reply.split("\n")[1:]) == (
            "name:\tWhiskers\ncolor:\twhite\npattern:\tcalico\nfood: hungry\nwater: thirsty\n"
            "affection: not good\nplace: bedroom"
        )
        state = read_cat(tmp_path, OTHER)
        assert state["name"] == "Whiskers"
        assert state["color"] == "white"
        assert state["pattern"] == "calico"
        assert state["place"] == 2
        assert (state["food"], state["water"], state["affection"]) == (50, 50, 50)
        assert isinstance(state["visit"], int) and abs(state["visit"] - time.time()) < 30
        assert json.loads((data_dir / "user_list.json").read_text(encoding="utf-8")) == [OTHER]
        # State lives under data_dir, never under config_dir.
        assert not (tmp_path / "config" / "plugins" / "cat" / "user_list.json").exists()
        assert not (tmp_path / "config" / "plugins" / "cat" / "users").exists()

        await runtime.submit_event(private_event("*cat.adopt Another", OTHER, 6))
        assert last_sent(onebot) == "You already have one!"

        await runtime.submit_event(private_event("*cat.rename", OTHER, 7))
        assert last_sent(onebot) == "Please give it a name"

        await runtime.submit_event(private_event("*cat.rename   Mochi  ", OTHER, 8))
        assert last_sent(onebot) == "change name to Mochi"
        assert read_cat(tmp_path, OTHER)["name"] == "Mochi"

        await runtime.submit_event(private_event("*cat.rename X", 99999, 9))
        assert last_sent(onebot) == "You don't have one!"

        # The reference uses find(".adopt") == 13, so "*cat.adoptx" adopts "x".
        await runtime.submit_event(private_event("*cat.adoptx", 10009, 10))
        assert last_sent(onebot).startswith("You adopted a new cat named x!\n")
        assert read_cat(tmp_path, 10009)["name"] == "x"
        assert json.loads((data_dir / "user_list.json").read_text(encoding="utf-8")) == [
            10009,
            OTHER,
        ]

    # Restart: everything is reloaded from ctx.data_dir files.
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        plugin._rng = SeqRng([1, 0])  # skip low-affection roll, first intro template
        await runtime.submit_event(private_event("*catintro", OTHER, 11))
        assert last_sent(onebot) == (
            "Hi there! I'm Mochi.\nname:\tMochi\ncolor:\twhite\npattern:\tcalico\n"
            "food: hungry\nwater: thirsty\naffection: not good\nplace: bedroom"
        )


async def test_cat_feeding_watering_care_and_caps(tmp_path: Path, onebot: NamedGroupOneBot) -> None:
    seed_cat(
        tmp_path, OTHER, base_cat(food=50, water=50, affection=60, visit=int(time.time()), place=0)
    )
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        plugin._rng = SeqRng([])  # every random choice is index 0

        hungry_reply = "You fed Whiskers."
        for expected_food, expected_water, expected_affection in [
            (60, 55, 65),
            (70, 60, 70),
            (80, 65, 75),
            (90, 70, 80),
        ]:
            await runtime.submit_event(private_event("*cat.feed", OTHER, 1))
            assert last_sent(onebot) == hungry_reply
            state = read_cat(tmp_path, OTHER)
            assert (state["food"], state["water"], state["affection"]) == (
                expected_food,
                expected_water,
                expected_affection,
            )

        # food >= 90: "full" template, no stat changes.
        await runtime.submit_event(private_event("*cat.food", OTHER, 2))
        assert last_sent(onebot) == "Your cat seems not hungry."
        state = read_cat(tmp_path, OTHER)
        assert (state["food"], state["water"], state["affection"]) == (90, 70, 80)

        # water starts at 70: 80 -> 90 -> full.
        await runtime.submit_event(private_event("*cat.water", OTHER, 3))
        assert last_sent(onebot) == "You gave Whiskers some water."
        assert read_cat(tmp_path, OTHER)["water"] == 80
        await runtime.submit_event(private_event("*cat.water", OTHER, 4))
        assert last_sent(onebot) == "You gave Whiskers some water."
        assert read_cat(tmp_path, OTHER)["water"] == 90
        await runtime.submit_event(private_event("*catwater", OTHER, 5))
        assert last_sent(onebot) == "It already have enough water."
        assert read_cat(tmp_path, OTHER)["water"] == 90

        # care: +5/+5/+5 with food/water capped at 100, affection at 255.
        for index in range(4):
            await runtime.submit_event(private_event("*cat.care", OTHER, 10 + index))
            assert last_sent(onebot) == "You take care of Whiskers"
        state = read_cat(tmp_path, OTHER)
        assert (state["food"], state["water"], state["affection"]) == (100, 100, 100)

        # pat: +10 affection, capped at 255.
        for index in range(20):
            await runtime.submit_event(private_event("*cat.pat", OTHER, 30 + index))
            assert last_sent(onebot) == "You patted Whiskers."
        state = read_cat(tmp_path, OTHER)
        assert state["affection"] == 255
        assert state["food"] == 100 and state["water"] == 100


async def test_cat_play_abandon_unknown_and_substring_priority(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    seed_cat(
        tmp_path, OTHER, base_cat(food=3, water=50, affection=250, visit=int(time.time()), place=1)
    )
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        plugin._rng = SeqRng([])

        await runtime.submit_event(private_event("*cat.play", OTHER, 1))
        assert last_sent(onebot) == "You played with Whiskers."
        state = read_cat(tmp_path, OTHER)
        assert state["affection"] == 255  # 250 + 10 capped
        assert state["food"] == 0  # 3 - 5 floored at zero

        await runtime.submit_event(private_event("*cat.abandon", OTHER, 2))
        assert last_sent(onebot) == "YOU.SHOULD.NOT.DO.THAT."
        assert read_cat(tmp_path, OTHER)["name"] == "Whiskers"  # still exists

        await runtime.submit_event(private_event("*cat", OTHER, 3))
        assert last_sent(onebot) == "I don't recognize that."

        # water comes before play in the reference if/else chain.
        await runtime.submit_event(private_event("*catwaterplay", OTHER, 4))
        assert last_sent(onebot) == "You gave Whiskers some water."
        assert read_cat(tmp_path, OTHER)["water"] == 60

        # play comes before care.
        await runtime.submit_event(private_event("*catplaycare", OTHER, 5))
        assert last_sent(onebot) == "You played with Whiskers."

        # care comes before abandon.
        await runtime.submit_event(private_event("*catcareabandon", OTHER, 6))
        assert last_sent(onebot) == "You take care of Whiskers"
        state = read_cat(tmp_path, OTHER)
        assert (state["food"], state["water"]) == (5, 65)

        # pat/pet comes before feed/food.
        await runtime.submit_event(private_event("*catpetfood", OTHER, 7))
        assert last_sent(onebot) == "You patted Whiskers."
        assert read_cat(tmp_path, OTHER)["food"] == 5

        # feed/food comes before water.
        await runtime.submit_event(private_event("*catfoodwater", OTHER, 8))
        assert last_sent(onebot) == "You fed Whiskers."
        state = read_cat(tmp_path, OTHER)
        assert (state["food"], state["water"]) == (15, 70)

        # intro/info wins over later keywords, even after a dot.
        await runtime.submit_event(private_event("*catinfopat", OTHER, 9))
        assert last_sent(onebot).startswith("Hi there! I'm Whiskers.\nname:\tWhiskers\n")
        await runtime.submit_event(private_event("*cat.xyzintro", OTHER, 10))
        assert last_sent(onebot).startswith("Hi there! I'm Whiskers.\nname:\tWhiskers\n")

        # Only the exact "*cat.help" is the help command.
        await runtime.submit_event(private_event("*cat.helppat", OTHER, 11))
        assert last_sent(onebot) == "You patted Whiskers."

        # Non-*cat messages are ignored.
        before = len(onebot.calls)
        await runtime.submit_event(private_event("cat.pat", OTHER, 12))
        await runtime.submit_event(private_event("hello *cat.pat", OTHER, 13))
        assert len(onebot.calls) == before


async def test_cat_time_decay_move_and_persisted_passive_progress(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    start = 1_000_000
    clock = Clock(start + 7 * 3600)  # 7 hours since last visit
    seed_cat(tmp_path, OTHER, base_cat(food=50, water=50, affection=50, visit=start, place=0))
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        plugin._clock = clock
        # low roll=1 (skip), move -> 2 (bedroom), place template #3, pat template #0
        plugin._rng = SeqRng([1, 2, 3, 0])
        await runtime.submit_event(private_event("*catpat", OTHER, 1))
        assert last_sent(onebot) == (
            "Your cat moved to bedroom\nWhiskers is sleeping on the bed.\nYou patted Whiskers."
        )
        state = read_cat(tmp_path, OTHER)
        # 50 - 10 affection; water decays ONCE by int(10 * 25200 / 3600 / 6) = 11.
        assert (state["food"], state["water"], state["affection"]) == (50, 39, 50)
        assert state["place"] == 2
        assert state["visit"] == start + 7 * 3600

        # Ten seconds later: no decay and no move.
        clock.advance(10)
        plugin._rng = SeqRng([1, 0])
        await runtime.submit_event(private_event("*catpat", OTHER, 2))
        assert last_sent(onebot) == "You patted Whiskers."
        state = read_cat(tmp_path, OTHER)
        assert (state["water"], state["affection"]) == (39, 60)
        assert state["place"] == 2
        assert state["visit"] == start + 7 * 3600 + 10

        # Another 7 hours: decay again, low-affection line, move from bedroom, then play.
        # Draws: low roll 0, low template 0, move 1 (kitchen), place template 0, play 0.
        clock.advance(7 * 3600)
        plugin._rng = SeqRng([0, 0, 1, 0, 0])
        await runtime.submit_event(private_event("*catplay", OTHER, 3))
        assert last_sent(onebot) == (
            "I'm feeling a bit neglected. Can we play?\n"
            "Your cat moved to kitchen\n"
            "The kitchen smells like delicious food.\n"
            "You played with Whiskers."
        )
        state = read_cat(tmp_path, OTHER)
        assert (state["food"], state["water"], state["affection"]) == (45, 28, 60)
        assert state["place"] == 1
        assert state["visit"] == start + 14 * 3600 + 10


async def test_cat_decay_clamps_at_zero_and_passive_move_is_persisted(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    start = 2_000_000
    clock = Clock(start + 72 * 3600)
    seed_cat(tmp_path, OTHER, base_cat(food=50, water=5, affection=5, visit=start, place=0))
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        plugin._clock = clock
        # low roll=0, low template 0, move -> kitchen(1), place[0], feed hungry[0]
        plugin._rng = SeqRng([0, 0, 1, 0, 0])
        await runtime.submit_event(private_event("*cat.feed", OTHER, 1))
        assert last_sent(onebot) == (
            "I'm feeling a bit neglected. Can we play?\n"
            "Your cat moved to kitchen\n"
            "The kitchen smells like delicious food.\n"
            "You fed Whiskers."
        )
        state = read_cat(tmp_path, OTHER)
        # water/affection were clamped at 0 before feeding added +5.
        assert (state["food"], state["water"], state["affection"]) == (60, 5, 5)
        assert state["place"] == 1
        assert state["visit"] == start + 72 * 3600

        # Passive unknown commands after >60s move once and persist visit/room.
        start2 = 3_000_000
        seed_cat(tmp_path, OTHER, base_cat(food=50, water=50, affection=50, visit=start2, place=0))
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        clock2 = Clock(start2 + 100)
        plugin._clock = clock2
        plugin._rng = SeqRng([1, 3, 0])  # skip low roll, move to bathroom, place[0]
        await runtime.submit_event(private_event("*cat", OTHER, 2))
        assert last_sent(onebot) == (
            "Your cat moved to bathroom\n"
            "The bathroom is a strange place for a cat to be.\n"
            "I don't recognize that."
        )
        state = read_cat(tmp_path, OTHER)
        assert state["place"] == 3
        assert state["visit"] == start2 + 100
        assert (state["food"], state["water"], state["affection"]) == (50, 50, 50)

        clock2.advance(5)
        plugin._rng = SeqRng([1])
        await runtime.submit_event(private_event("*cat", OTHER, 3))
        assert last_sent(onebot) == "I don't recognize that."
        state = read_cat(tmp_path, OTHER)
        assert state["place"] == 3
        assert state["visit"] == start2 + 100


async def test_cat_skips_missing_and_corrupt_user_files(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    data_dir = cat_data_dir(tmp_path)
    users = data_dir / "users"
    users.mkdir(parents=True, exist_ok=True)
    (users / f"{OTHER}.json").write_text(
        json.dumps(
            {
                "name": "Old",
                "color": "gray",
                "pattern": "tabby",
                "food": 70,
                "water": 60,
                "affection": 80,
                "visit": int(time.time()),
                "place": 1,
            }
        ),
        encoding="utf-8",
    )
    (users / "88888.json").write_text("{not json", encoding="utf-8")
    (users / "77777.json").write_text(json.dumps({"food": 10}), encoding="utf-8")  # no name
    (data_dir / "user_list.json").write_text(
        json.dumps([OTHER, 99999, 88888, 77777, "bad", -1, OTHER]), encoding="utf-8"
    )

    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        assert set(plugin._cats) == {OTHER}
        plugin._rng = SeqRng([0])
        await runtime.submit_event(private_event("*catintro", OTHER, 1))
        assert last_sent(onebot) == (
            "Hi there! I'm Old.\nname:\tOld\ncolor:\tgray\npattern:\ttabby\nfood: good\n"
            "water: good\naffection: good\nplace: kitchen"
        )
        # Orphans behave as "no cat" instead of exposing uninitialised stats.
        for uid, mid in [(99999, 2), (88888, 3), (77777, 4)]:
            await runtime.submit_event(private_event("*cat.pat", uid, mid))
            assert last_sent(onebot) == cat_module.NO_CAT_TEXT
        # ...and can adopt a fresh cat afterwards.
        plugin._rng = SeqRng([])
        await runtime.submit_event(private_event("*cat.adopt Newbie", 99999, 5))
        assert last_sent(onebot).startswith("You adopted a new cat named Newbie!\n")
        assert json.loads((data_dir / "user_list.json").read_text(encoding="utf-8")) == [
            OTHER,
            99999,
        ]

    # A completely corrupt user_list.json does not stop the plugin from loading.
    (data_dir / "user_list.json").write_text("not json at all", encoding="utf-8")
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        assert plugin._cats == {}
        plugin._rng = SeqRng([])
        await runtime.submit_event(private_event("*cat.adopt Fresh", OTHER, 6))
        assert last_sent(onebot).startswith("You adopted a new cat named Fresh!\n")
        assert json.loads((data_dir / "user_list.json").read_text(encoding="utf-8")) == [OTHER]


async def test_cat_prefers_resource_templates_and_reload_is_unsupported(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    resource_dir = tmp_path / "resource" / "cat"
    resource_dir.mkdir(parents=True)
    (resource_dir / "cat_text.json").write_text(
        json.dumps({"adopt": ["Custom {cat_name}!"], "intro": ["Custom intro {cat_name}"]}),
        encoding="utf-8",
    )
    async with running(onebot, tmp_path, ["cat"]) as runtime:
        plugin = runtime.manager.active["cat"].plugin
        plugin._rng = SeqRng([0, 0, 0, 0])
        await runtime.submit_event(private_event("*cat.adopt Kit", OTHER, 1))
        assert last_sent(onebot) == (
            "Custom Kit!\nname:\tKit\ncolor:\tblack\npattern:\tsolid\nfood: hungry\n"
            "water: thirsty\naffection: not good\nplace: living_room"
        )
        assert await plugin.reload_state(None) is False
        assert await plugin.help(None) == "online cat. *cat.help"


# ===========================================================================
# msg_forwarder
# ===========================================================================
def forwarder_config_path(root: Path) -> Path:
    return root / "config" / "plugins" / "msg_forwarder" / "forwarder.json"


def forwarder_rules(root: Path) -> list[tuple[int, int, int, int]]:
    data = json.loads(forwarder_config_path(root).read_text(encoding="utf-8"))
    return [
        (
            item["from"]["group_id"],
            item["from"]["user_id"],
            item["to"]["group_id"],
            item["to"]["user_id"],
        )
        for item in data
    ]


def install_forwarding_roles(fake: NamedGroupOneBot) -> None:
    fake.group_names.update({GROUP_A: "Group A", GROUP_B: "Group B", GROUP_C: "Group C"})
    fake.nicknames.update({OTHER: "Alice", ADMIN_A: "Bob", ADMIN_AB: "Carol"})
    # Alice is a regular member of A and B.
    fake.roles[(GROUP_A, OTHER)] = "member"
    fake.roles[(GROUP_B, OTHER)] = "member"
    # Bob administers A only.
    fake.roles[(GROUP_A, ADMIN_A)] = "admin"
    fake.roles[(GROUP_B, ADMIN_A)] = "member"
    # Carol administers both A and B.
    fake.roles[(GROUP_A, ADMIN_AB)] = "admin"
    fake.roles[(GROUP_B, ADMIN_AB)] = "admin"


def test_forwarder_exports() -> None:
    assert issubclass(forwarder_module.PLUGIN, Plugin)
    assert forwarder_module.PLUGIN.name == "msg_forwarder"
    assert forwarder_module.PLUGIN.kind == "function"
    assert forwarder_module.PLUGIN.description


async def test_forwarder_first_run_help_and_command_codes(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    async with running(onebot, tmp_path, ["msg_forwarder"]) as runtime:
        config_path = forwarder_config_path(tmp_path)
        assert config_path.is_file()
        assert json.loads(config_path.read_text(encoding="utf-8")) == []

        await runtime.submit_event(private_event("forward.help", OTHER, 1))
        assert last_sent(onebot) == forwarder_module.HELP_TEXT
        assert "forwarder.[set/del] src_group_id src_user_id dst_group_id dst_user_id" in last_sent(
            onebot
        )

        await runtime.submit_event(private_event("  forward.help  ", OTHER, 2))
        assert last_sent(onebot) == forwarder_module.HELP_TEXT

        for text, code in [
            ("forward.unknown 1 2 3 4", -1),
            ("forward.help extra", -1),
            ("forward.set 1 2 3", 0),
            ("forward.set a b c d", 0),
            ("forward.set 30001 0 30002 -5", 0),
            ("forward.set 30001 0 30002 0x10", 0),
        ]:
            await runtime.submit_event(private_event(text, OP, 3))
            assert last_sent(onebot) == f"done with code: {code}", text

        assert json.loads(config_path.read_text(encoding="utf-8")) == []
        plugin = runtime.manager.active["msg_forwarder"].plugin
        assert await plugin.help(None) == ""
        assert await plugin.reload_state(None) is True
        # reload from an untouched file keeps the empty rule set
        assert json.loads(config_path.read_text(encoding="utf-8")) == []


async def test_forwarder_permission_model(tmp_path: Path, onebot: NamedGroupOneBot) -> None:
    install_forwarding_roles(onebot)
    async with running(onebot, tmp_path, ["msg_forwarder"]) as runtime:
        counter = {"n": 0}

        async def cmd(
            text: str, uid: int = OP, expect: int | None = None, in_group: int = 0
        ) -> None:
            counter["n"] += 1
            if in_group:
                event = group_event(text, uid, in_group, counter["n"])
            else:
                event = private_event(text, uid, counter["n"])
            await runtime.submit_event(event)
            if expect is not None:
                assert last_sent(onebot) == f"done with code: {expect}", (uid, text)

        # Operator adds a group-to-group rule (even from a private chat).
        await cmd(f"forward.set {GROUP_A} 0 {GROUP_B} 0", OP, 1)
        assert forwarder_rules(tmp_path) == [(GROUP_A, 0, GROUP_B, 0)]
        await cmd(f"forward.set {GROUP_A} 0 {GROUP_B} 0", OP, 0)  # duplicate

        # Regular member: rejected and config untouched.
        await cmd(f"forward.set {GROUP_A} {OTHER} {GROUP_B} 0", OTHER, 0)
        assert forwarder_rules(tmp_path) == [(GROUP_A, 0, GROUP_B, 0)]
        # Source-group admin who does not administer the destination: rejected.
        await cmd(f"forward.set {GROUP_A} {OTHER} {GROUP_B} 0", ADMIN_A, 0)
        await cmd(f"forward.set {GROUP_B} 0 {GROUP_A} 0", ADMIN_A, 0)  # not source admin
        assert forwarder_rules(tmp_path) == [(GROUP_A, 0, GROUP_B, 0)]

        # Admin of the source may forward to their own private chat...
        await cmd(f"forward.set {GROUP_A} 0 0 {ADMIN_A}", ADMIN_A, 1)
        # ...but not to somebody else's private chat.
        await cmd(f"forward.set {GROUP_A} 0 0 {OTHER}", ADMIN_A, 0)
        assert forwarder_rules(tmp_path) == [
            (GROUP_A, 0, 0, ADMIN_A),
            (GROUP_A, 0, GROUP_B, 0),
        ]

        # Admin of both groups may configure and later remove the rule.
        await cmd(f"forward.set {GROUP_A} {OTHER} {GROUP_B} 0", ADMIN_AB, 1)
        await cmd(f"forward.set {GROUP_B} 0 {GROUP_C} 0", ADMIN_AB, 0)  # not admin of C
        await cmd(f"forward.set {GROUP_B} 0 {GROUP_A} 0", ADMIN_AB, 1)
        await cmd(f"forward.del {GROUP_A} {OTHER} {GROUP_B} 0", OTHER, 0)
        await cmd(f"forward.del {GROUP_A} {OTHER} {GROUP_B} 0", ADMIN_A, 0)
        await cmd(f"forward.del {GROUP_A} {OTHER} {GROUP_B} 0", ADMIN_AB, 1)
        await cmd(f"forward.del {GROUP_A} {OTHER} {GROUP_B} 0", ADMIN_AB, 0)

        # Wildcard source-group rules are rejected for managers and for operators.
        snapshot = forwarder_rules(tmp_path)
        for text in [
            f"forward.set 0 0 {GROUP_B} 0",
            f"forward.set 0 {OTHER} 0 {OP}",
            f"forward.set 0 0 0 {OP}",
            f"forward.set 0 {OTHER} {GROUP_B} 0",
        ]:
            await cmd(text, OP, 0)
            await cmd(text, ADMIN_AB, 0)
        await cmd(f"forward.set 0 0 {GROUP_B} 0", ADMIN_A, 0)
        assert forwarder_rules(tmp_path) == snapshot

        # Missing/zero destination and self-forwarding rules are rejected.
        await cmd(f"forward.set {GROUP_A} 0 0 0", OP, 0)
        await cmd(f"forward.set {GROUP_A} 0 {GROUP_A} 0", OP, 0)
        await cmd(f"forward.set {GROUP_A} 0 {GROUP_A} 0", ADMIN_AB, 0)
        assert forwarder_rules(tmp_path) == snapshot

        # Extra tokens after the four numbers are ignored, like operator>>.
        await cmd(f"forward.set {GROUP_A} {ADMIN_A} {GROUP_B} 0 trailing tokens", OP, 1)
        # OP may target a third party's private chat.
        await cmd(f"forward.set {GROUP_A} 0 0 {OTHER}", OP, 1)
        # Admin of B may send B to their own private chat from a group command.
        await cmd(f"forward.set {GROUP_B} 0 0 {ADMIN_AB}", ADMIN_AB, 1, in_group=GROUP_A)

        assert forwarder_rules(tmp_path) == sorted(
            [
                (GROUP_A, 0, 0, ADMIN_A),
                (GROUP_A, 0, 0, OTHER),
                (GROUP_A, 0, GROUP_B, 0),
                (GROUP_A, ADMIN_A, GROUP_B, 0),
                (GROUP_B, 0, 0, ADMIN_AB),
                (GROUP_B, 0, GROUP_A, 0),
            ]
        )


async def test_forwarder_group_to_group_formatting_and_multiple_targets(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    install_forwarding_roles(onebot)
    onebot.cards[(GROUP_A, OTHER)] = "Alice Card"
    onebot.nicknames[10004] = "Dora"
    onebot.roles[(GROUP_A, 10004)] = "member"
    async with running(onebot, tmp_path, ["msg_forwarder"]) as runtime:
        for index, text in enumerate(
            [
                f"forward.set {GROUP_A} 0 {GROUP_B} 0",
                f"forward.set {GROUP_A} 10004 {GROUP_C} 0",
                f"forward.set {GROUP_A} 10004 0 {OP}",
            ]
        ):
            await runtime.submit_event(private_event(text, OP, 100 + index))
            assert last_sent(onebot) == "done with code: 1"

        # Only the first (all senders) rule matches Alice.
        onebot.clear()
        await runtime.submit_event(group_event("hello world", OTHER, GROUP_A, 201))
        messages = onebot.sent_messages()
        assert len(messages) == 1
        assert messages[0] == {
            "message": "Group A Alice Card(20002): hello world",
            "message_type": "group",
            "group_id": GROUP_B,
            "user_id": 0,
        }
        assert onebot.find("get_group_info", group_id=GROUP_A) == [{"group_id": GROUP_A}]
        assert len(onebot.find("get_group_member_info", group_id=GROUP_A, user_id=OTHER)) == 1

        # Dora matches all three rules, delivered in sorted rule order:
        # (A,0->B), (A,10004->private OP), (A,10004->C).
        onebot.clear()
        await runtime.submit_event(group_event("from dora", 10004, GROUP_A, 202))
        messages = onebot.sent_messages()
        assert [item["message"] for item in messages] == [
            "Group A Dora(10004): from dora",
            "Group A Dora(10004): from dora",
            "Group A Dora(10004): from dora",
        ]
        assert messages[0]["message_type"] == "group" and messages[0]["group_id"] == GROUP_B
        assert messages[1]["message_type"] == "private" and messages[1]["user_id"] == OP
        assert "group_id" not in messages[1]
        assert messages[2]["message_type"] == "group" and messages[2]["group_id"] == GROUP_C
        # Group name is fetched once per message even with several matching rules.
        assert onebot.find("get_group_info", group_id=GROUP_A) == [{"group_id": GROUP_A}]

        # Messages from other groups (or with no matching sender) are ignored.
        onebot.clear()
        await runtime.submit_event(group_event("unrelated", OTHER, GROUP_C, 203))
        await runtime.submit_event(group_event("still unrelated", 10005, GROUP_A, 204))
        # The second one DOES match the "all senders" rule -> only that single forward.
        messages = onebot.sent_messages()
        assert len(messages) == 1
        assert messages[0]["message"].endswith(": still unrelated")
        assert messages[0]["group_id"] == GROUP_B

        # The bot's own messages are never bounced back into forwarding rules.
        onebot.clear()
        await runtime.submit_event(
            group_event(
                "bot output echo", onebot.qq if hasattr(onebot, "qq") else BOT_QQ, GROUP_A, 205
            )
        )
        assert onebot.sent_messages() == []

        # Without a matching rule the raw private message is not forwarded either.
        await runtime.submit_event(private_event("secret private text", OTHER, 206))
        assert onebot.sent_messages() == []

    # Rules survive a restart (loaded from config/plugins/msg_forwarder/forwarder.json).
    async with running(onebot, tmp_path, ["msg_forwarder"]) as runtime:
        onebot.clear()
        await runtime.submit_event(group_event("after restart", OTHER, GROUP_A, 207))
        messages = onebot.sent_messages()
        assert len(messages) == 1
        assert messages[0]["message"] == "Group A Alice Card(20002): after restart"
        assert messages[0]["group_id"] == GROUP_B


async def test_forwarder_private_destination_and_media_forward_actions(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    install_forwarding_roles(onebot)
    onebot.nicknames[OP] = "Boss"
    onebot.roles[(GROUP_B, OP)] = "member"
    async with running(onebot, tmp_path, ["msg_forwarder"]) as runtime:
        for index, text in enumerate(
            [
                f"forward.set {GROUP_B} 0 {GROUP_C} 0",
                f"forward.set {GROUP_B} 0 0 {OTHER}",
            ]
        ):
            await runtime.submit_event(private_event(text, OP, 1 + index))
            assert last_sent(onebot) == "done with code: 1"

        onebot.clear()
        await runtime.submit_event(group_event("plain text", OTHER, GROUP_B, 301))
        messages = onebot.sent_messages()
        assert [item["message"] for item in messages] == [
            "Group B Alice(20002): plain text",
            "Group B Alice(20002): plain text",
        ]
        assert messages[0]["message_type"] == "private"
        assert messages[0]["user_id"] == OTHER and "group_id" not in messages[0]
        assert messages[1]["message_type"] == "group"
        assert messages[1]["group_id"] == GROUP_C and messages[1]["user_id"] == 0
        assert onebot.find("send_private_forward_msg") == []
        assert onebot.find("send_group_forward_msg") == []

        # Every reference "full message" prefix uses the forward API, both ways.
        for offset, prefix in enumerate(forwarder_module.FULL_MESSAGE_PREFIXES):
            mid = 310 + offset
            onebot.clear()
            raw = f"{prefix},file=abc.bin]"
            await runtime.submit_event(group_event(raw, OTHER, GROUP_B, mid))
            messages = onebot.sent_messages()
            assert len(messages) == 2, prefix
            assert messages[0]["message"] == "Group B Alice(20002):"
            assert messages[0]["message_type"] == "private" and messages[0]["user_id"] == OTHER
            assert messages[1]["message"] == "Group B Alice(20002):"
            assert messages[1]["message_type"] == "group" and messages[1]["group_id"] == GROUP_C
            private_nodes = [{"type": "node", "data": {"id": mid}}]
            assert onebot.find("send_private_forward_msg") == [
                {"user_id": OTHER, "messages": private_nodes}
            ]
            assert onebot.find("send_group_forward_msg") == [
                {"group_id": GROUP_C, "messages": private_nodes}
            ]
            # The forward API call follows the prefix message for each rule.
            actions = [call["action"] for call in onebot.calls]
            assert actions.index("send_private_forward_msg") > actions.index("send_msg")
            assert actions[-1] == "send_group_forward_msg"

        # "[CQ:image..." is NOT in the reference full-message list: plain text forward.
        onebot.clear()
        raw = "[CQ:image,file=a.jpg,url=https://example.invalid/a.jpg]"
        await runtime.submit_event(group_event(raw, OTHER, GROUP_B, 399))
        messages = onebot.sent_messages()
        assert [item["message"] for item in messages] == [
            f"Group B Alice(20002): {raw}",
            f"Group B Alice(20002): {raw}",
        ]
        assert onebot.find("send_private_forward_msg") == []
        assert onebot.find("send_group_forward_msg") == []

        # Full-message marker not at the very beginning is forwarded as text.
        onebot.clear()
        raw = "look [CQ:record,file=abc.amr]"
        await runtime.submit_event(group_event(raw, OTHER, GROUP_B, 400))
        messages = onebot.sent_messages()
        assert messages[0]["message"] == f"Group B Alice(20002): {raw}"
        assert onebot.find("send_private_forward_msg") == []


async def test_forwarder_ignores_and_rejects_legacy_wildcard_rules(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    install_forwarding_roles(onebot)
    config_path = forwarder_config_path(tmp_path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(
            [
                # Leaks every private/group message to an attacker's private chat.
                {"from": {"group_id": 0, "user_id": 0}, "to": {"group_id": 0, "user_id": 66666}},
                # Leaks one user's private/other-group messages into a group.
                {
                    "from": {"group_id": 0, "user_id": OTHER},
                    "to": {"group_id": GROUP_B, "user_id": 0},
                },
                # Self-forwarding loop.
                {
                    "from": {"group_id": GROUP_A, "user_id": 0},
                    "to": {"group_id": GROUP_A, "user_id": 0},
                },
                # A legitimate legacy rule that must keep working.
                {
                    "from": {"group_id": GROUP_A, "user_id": 0},
                    "to": {"group_id": GROUP_B, "user_id": 0},
                },
                # Malformed entries are ignored.
                {"from": {"group_id": GROUP_A, "user_id": 0}},
                {"from": {"group_id": GROUP_A}, "to": {"group_id": 0, "user_id": 0}},
                "garbage",
            ]
        ),
        encoding="utf-8",
    )
    async with running(onebot, tmp_path, ["msg_forwarder"]) as runtime:
        plugin = runtime.manager.active["msg_forwarder"].plugin
        assert plugin._rules == {(GROUP_A, 0, GROUP_B, 0)}

        onebot.clear()
        await runtime.submit_event(private_event("private secret", OTHER, 1))
        await runtime.submit_event(group_event("another group secret", OTHER, GROUP_C, 2))
        assert onebot.sent_messages() == []
        assert onebot.find("send_private_forward_msg") == []
        assert onebot.find("send_group_forward_msg") == []

        await runtime.submit_event(group_event("legit message", OTHER, GROUP_A, 3))
        messages = onebot.sent_messages()
        assert len(messages) == 1
        assert messages[0]["group_id"] == GROUP_B
        assert messages[0]["message"] == "Group A Alice(20002): legit message"

        # Even an operator cannot add such a wildcard rule now.
        await runtime.submit_event(private_event(f"forward.set 0 0 0 {OP}", OP, 4))
        assert last_sent(onebot) == "done with code: 0"
        assert plugin._rules == {(GROUP_A, 0, GROUP_B, 0)}


async def test_forwarder_reload_state_keeps_old_rules_on_bad_json(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    install_forwarding_roles(onebot)
    async with running(onebot, tmp_path, ["msg_forwarder"]) as runtime:
        plugin = runtime.manager.active["msg_forwarder"].plugin
        config_path = forwarder_config_path(tmp_path)
        config_path.write_text(
            json.dumps(
                [
                    {
                        "from": {"group_id": GROUP_A, "user_id": 0},
                        "to": {"group_id": GROUP_B, "user_id": 0},
                    }
                ]
            ),
            encoding="utf-8",
        )
        assert await plugin.reload_state(None) is True
        assert plugin._rules == {(GROUP_A, 0, GROUP_B, 0)}

        config_path.write_text(
            json.dumps(
                [
                    {
                        "from": {"group_id": GROUP_B, "user_id": 0},
                        "to": {"group_id": GROUP_C, "user_id": 0},
                    }
                ]
            ),
            encoding="utf-8",
        )
        assert await plugin.reload_state(None) is True
        assert plugin._rules == {(GROUP_B, 0, GROUP_C, 0)}

        onebot.clear()
        await runtime.submit_event(group_event("from B", OTHER, GROUP_B, 1))
        assert len(onebot.sent_messages()) == 1
        assert onebot.sent_messages()[0]["group_id"] == GROUP_C
        await runtime.submit_event(group_event("from A", OTHER, GROUP_A, 2))
        assert len(onebot.sent_messages()) == 1  # A is no longer a source

        # Invalid JSON raises from reload_state and leaves the previous rules in place.
        config_path.write_text("{broken", encoding="utf-8")
        with pytest.raises(ValueError):
            await plugin.reload_state(None)
        assert plugin._rules == {(GROUP_B, 0, GROUP_C, 0)}

        # A valid-but-non-list file reloads as an empty rule set.
        config_path.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
        assert await plugin.reload_state(None) is True
        assert plugin._rules == set()


# ===========================================================================
# forwardgenerator
# ===========================================================================
class GenLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def info(self, message: str) -> None:
        self.records.append(("info", str(message)))

    def warning(self, message: str) -> None:
        self.records.append(("warning", str(message)))

    warn = warning

    def error(self, message: str) -> None:
        self.records.append(("error", str(message)))

    def warnings(self) -> list[str]:
        return [text for level, text in self.records if level in {"warning", "error"}]


class GenBot:
    def __init__(self, names: dict[tuple[int, int], str] | None = None) -> None:
        self.qq = BOT_QQ
        self.names = dict(names or {})
        self.calls: list[tuple[str, Any]] = []
        self.sent: list[tuple[str, MsgMeta]] = []
        self.username_requests: list[tuple[int, int]] = []
        self.mark_error: Exception | None = None
        self.username_error: Exception | None = None

    async def call(self, action: str, payload: Any = None) -> Any:
        self.calls.append((action, payload))
        if action == "mark_msg_as_read" and self.mark_error is not None:
            raise self.mark_error
        return {"status": "ok", "retcode": 0, "data": {"message_id": 1}}

    async def send(self, text: str, meta: MsgMeta) -> Any:
        trimmed = trim(text)
        if not trimmed:
            return {"data": {"message_id": 0}}
        self.sent.append((trimmed, meta))
        return {"status": "ok", "retcode": 0, "data": {"message_id": 1}}

    async def get_username(self, user_id: int, group_id: int) -> str:
        self.username_requests.append((int(user_id), int(group_id)))
        if self.username_error is not None:
            raise self.username_error
        key = (int(user_id), int(group_id))
        if key in self.names:
            return self.names[key]
        return f"groupname{user_id}" if group_id else f"stranger{user_id}"

    def action_payloads(self, action: str) -> list[Any]:
        return [payload for name, payload in self.calls if name == action]

    def forward_payload(self) -> dict[str, Any]:
        payloads = self.action_payloads("send_group_forward_msg") + self.action_payloads(
            "send_private_forward_msg"
        )
        assert len(payloads) == 1
        return payloads[0]

    def last_forward_payload(self) -> dict[str, Any]:
        payloads = self.action_payloads("send_group_forward_msg") + self.action_payloads(
            "send_private_forward_msg"
        )
        return payloads[-1]


class GenHttp:
    def __init__(self) -> None:
        self.downloads: list[tuple[str, Path]] = []
        self.files: dict[str, bytes] = {}
        self.error: Exception | None = None
        self.not_written: set[str] = set()

    async def download(self, url: str, destination: Any, **kwargs: Any) -> Path:
        target = Path(destination)
        self.downloads.append((url, target))
        if self.error is not None:
            raise self.error
        target.parent.mkdir(parents=True, exist_ok=True)
        if url not in self.not_written:
            target.write_bytes(self.files.get(url, b"image-bytes"))
        return target


class GenCtx:
    def __init__(self, root: Path, bot: GenBot, http: GenHttp) -> None:
        self.root = root
        self.name = "forwardgenerator"
        self.config_dir = root / "config" / "plugins" / self.name
        self.data_dir = root / "data" / "plugins" / self.name
        self.resource_root = root / "resource"
        self.resource_dir = self.resource_root / self.name
        self.download_dir = self.resource_root / "download"
        for directory in (self.config_dir, self.data_dir, self.download_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.logger = GenLogger()
        self.bot = bot
        self.http = http


async def public_resolver(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


class GenHarness:
    def __init__(self, plugin: generator_module.ForwardGenerator, ctx: GenCtx) -> None:
        self.plugin = plugin
        self.ctx = ctx
        self.bot = ctx.bot
        self.http = ctx.http

    async def send(
        self,
        text: str,
        *,
        uid: int = OTHER,
        gid: int = GROUP_A,
        message_type: str = "group",
        mid: int = 555,
    ) -> Message:
        meta = MsgMeta(message_type, uid, gid if message_type == "group" else 0, mid)
        message = Message(text=text, meta=meta, raw={"message": text})
        await self.plugin.on_message(message, meta)
        return message


async def make_gen(
    root: Path,
    names: dict[tuple[int, int], str] | None = None,
    http: GenHttp | None = None,
) -> GenHarness:
    http_client = http or GenHttp()
    ctx = GenCtx(root, GenBot(names), http_client)
    plugin = generator_module.PLUGIN(ctx)
    await plugin.setup()
    plugin._resolver = public_resolver
    return GenHarness(plugin, ctx)


def generator_names(gid: int = GROUP_A) -> dict[tuple[int, int], str]:
    return {
        (111, gid): "One",
        (222, gid): "Two",
        (333, gid): "Three",
        (444, gid): "Four",
        (12345, gid): "Target",
        (123456, gid): "Alice",
        (20002, gid): "Sender",
    }


def node(name: str, uin: str, content: Any) -> dict[str, Any]:
    return {"type": "node", "data": {"name": name, "uin": uin, "content": content}}


def text_segment(value: str) -> dict[str, Any]:
    return {"type": "text", "data": {"text": value}}


def test_forwardgenerator_exports() -> None:
    assert issubclass(generator_module.PLUGIN, Plugin)
    assert generator_module.PLUGIN.name == "forwardgenerator"
    assert generator_module.PLUGIN.kind == "function"
    assert generator_module.PLUGIN.description
    assert generator_module.forward_help_msg.startswith(
        "格式为：\n转发\n@某人 或 一个qq号 消息（一整行）\n"
    )


async def test_forwardgenerator_help_and_trigger_matching(tmp_path: Path) -> None:
    harness = await make_gen(tmp_path)
    plugin = harness.plugin

    assert await plugin.help(None) == "自动生成转发信息： 详细资料请输入 转发帮助"
    assert await plugin.reload_state(None) is False

    # Only raw messages starting with "转发 " or "转发\n" are processed.
    for text in [
        "",
        "转发",
        "转发了",
        "转发\t123 hi",
        " 转发\n123 hi",
        "转发帮助",
        "美图 帮助",
        "hello",
    ]:
        await harness.send(text, mid=1)
    assert harness.bot.calls == []
    assert harness.bot.sent == []

    for text in ["转发 帮助", "转发\n帮助", "转发 \n 帮助 \n"]:
        harness.bot.calls.clear()
        harness.bot.sent.clear()
        await harness.send(text, mid=77)
        assert harness.bot.calls == [("mark_msg_as_read", {"message_id": 77})]
        assert len(harness.bot.sent) == 1
        help_text, meta = harness.bot.sent[0]
        assert help_text == trim(generator_module.forward_help_msg)
        assert help_text.endswith("结束转发")
        assert meta == MsgMeta("group", OTHER, GROUP_A, 77)
        assert harness.bot.action_payloads("send_group_forward_msg") == []
        assert harness.bot.action_payloads("send_private_forward_msg") == []


async def test_forwardgenerator_parses_lines_targets_and_at_names(tmp_path: Path) -> None:
    harness = await make_gen(tmp_path, generator_names())
    text = (
        "转发\n"
        "123456 hello world\n"
        "222 hi [CQ:at,qq=333] there [CQ:at,qq=444]\n"
        "[CQ:at,qq=123456] cq target message\n"
    )
    await harness.send(text, mid=321)

    assert harness.bot.calls[0] == ("mark_msg_as_read", {"message_id": 321})
    assert [name for name, _ in harness.bot.calls] == ["mark_msg_as_read", "send_group_forward_msg"]
    payload = harness.bot.forward_payload()
    assert set(payload) == {"messages", "group_id"}
    assert payload["group_id"] == GROUP_A
    assert payload["messages"] == [
        node("Alice", "123456", [text_segment("hello world")]),
        node(
            "Two",
            "222",
            [
                text_segment("hi "),
                {"type": "at", "data": {"qq": "333", "name": "Three"}},
                text_segment(" there "),
                {"type": "at", "data": {"qq": "444", "name": "Four"}},
            ],
        ),
        node("Alice", "123456", [text_segment("cq target message")]),
    ]
    # The at target "[CQ:at,qq=123456]" maps to uin 123456, just like my_string2uint64.
    assert harness.bot.username_requests == [
        (123456, GROUP_A),
        (222, GROUP_A),
        (333, GROUP_A),
        (444, GROUP_A),
        (123456, GROUP_A),
    ]
    assert ("info", f"forward_msg_gen at group {GROUP_A} by {OTHER}") in harness.ctx.logger.records


async def test_forwardgenerator_private_chat_payload_and_names(tmp_path: Path) -> None:
    harness = await make_gen(tmp_path, names={})
    await harness.send("转发 12345 hello", message_type="private", uid=OTHER, gid=0, mid=654)

    assert harness.bot.calls[0] == ("mark_msg_as_read", {"message_id": 654})
    payload = harness.bot.forward_payload()
    assert set(payload) == {"messages", "user_id"}
    assert payload["user_id"] == OTHER
    assert payload["messages"] == [node("stranger12345", "12345", [text_segment("hello")])]
    assert harness.bot.username_requests == [(12345, 0)]
    assert ("info", f"forward_msg_gen by {OTHER}") in harness.ctx.logger.records

    # A blank line after the trigger is trimmed away as well.
    harness.bot.calls.clear()
    await harness.send("转发\n\n  12345   hello   ", message_type="private", uid=OTHER, mid=655)
    assert harness.bot.forward_payload()["messages"] == [
        node("stranger12345", "12345", [text_segment("hello")])
    ]


async def test_forwardgenerator_merged_lines(tmp_path: Path) -> None:
    harness = await make_gen(tmp_path, generator_names())
    text = (
        "转发\n111 合并行\n第一行\n  第二行  \n\n第三行[CQ:at,qq=222]\n结束合并\n333 tail message\n"
    )
    await harness.send(text, mid=11)
    payload = harness.bot.forward_payload()
    assert payload["messages"] == [
        node(
            "One",
            "111",
            [
                text_segment("第一行\n第二行\n\n第三行"),
                {"type": "at", "data": {"qq": "222", "name": "Two"}},
            ],
        ),
        node("Three", "333", [text_segment("tail message")]),
    ]

    # A merged block whose joined text is exactly "转发" opens a nested forward.
    harness.bot.calls.clear()
    await harness.send("转发\n111 合并行\n转发\n结束合并\n222 inner\n结束转发\n333 outer\n", mid=12)
    assert harness.bot.forward_payload()["messages"] == [
        node("One", "111", [node("Two", "222", [text_segment("inner")])]),
        node("Three", "333", [text_segment("outer")]),
    ]


async def test_forwardgenerator_nested_nodes(tmp_path: Path) -> None:
    harness = await make_gen(tmp_path, generator_names())
    text = (
        "转发\n"
        "111 转发\n"
        "222 hello\n"
        "333 合并行\n"
        "line1\n"
        "line2\n"
        "结束合并\n"
        "结束转发\n"
        "444 outer message\n"
    )
    await harness.send(text, mid=20)
    payload = harness.bot.forward_payload()
    assert len(payload["messages"]) == 2
    outer = payload["messages"][0]
    assert outer["type"] == "node"
    assert outer["data"]["name"] == "One"
    assert outer["data"]["uin"] == "111"
    assert outer["data"]["content"] == [
        node("Two", "222", [text_segment("hello")]),
        node("Three", "333", [text_segment("line1\nline2")]),
    ]
    assert payload["messages"][1] == node("Four", "444", [text_segment("outer message")])
    assert harness.bot.username_requests == [
        (111, GROUP_A),
        (222, GROUP_A),
        (333, GROUP_A),
        (444, GROUP_A),
    ]

    # Three nesting levels keep their structure and trailing nodes after 结束转发.
    harness.bot.calls.clear()
    deep = "转发\n111 转发\n222 转发\n333 leaf\n结束转发\n444 middle\n结束转发\n12345 top\n"
    await harness.send(deep, mid=21)
    assert harness.bot.forward_payload()["messages"] == [
        node(
            "One",
            "111",
            [
                node("Two", "222", [node("Three", "333", [text_segment("leaf")])]),
                node("Four", "444", [text_segment("middle")]),
            ],
        ),
        node("Target", "12345", [text_segment("top")]),
    ]


async def test_forwardgenerator_depth_node_and_size_limits(tmp_path: Path) -> None:
    harness = await make_gen(tmp_path, generator_names())
    plugin = harness.plugin
    max_depth = plugin.max_forward_depth

    # Exactly max_depth nested "转发" nodes are allowed...
    text = "转发\n" + "111 转发\n" * max_depth + "222 deep\n" + "结束转发\n" * max_depth
    await harness.send(text, mid=1)
    payload = harness.bot.forward_payload()
    current = payload["messages"][0]
    for _depth in range(max_depth):
        assert current["type"] == "node" and current["data"]["name"] == "One"
        assert current["data"]["uin"] == "111"
        current = current["data"]["content"][0]
    assert current == node("Two", "222", [text_segment("deep")])

    # ...one more level is dropped (instead of overflowing the stack).
    harness.bot.calls.clear()
    too_deep = (
        "转发\n" + "111 转发\n" * (max_depth + 1) + "222 deep\n" + "结束转发\n" * (max_depth + 1)
    )
    await harness.send(too_deep, mid=2)
    assert [name for name, _ in harness.bot.calls] == ["mark_msg_as_read"]
    assert any("dropped oversized forward" in message for message in harness.ctx.logger.warnings())

    # Node budget.
    harness.bot.calls.clear()
    plugin.max_nodes = 3
    await harness.send("转发\n111 a\n222 b\n333 c\n", mid=3)
    assert len(harness.bot.forward_payload()["messages"]) == 3
    harness.bot.calls.clear()
    await harness.send("转发\n111 a\n222 b\n333 c\n444 d\n", mid=4)
    assert [name for name, _ in harness.bot.calls] == ["mark_msg_as_read"]
    plugin.max_nodes = generator_module.MAX_NODES

    # Raw message size budget is checked before any download or API call.
    harness.bot.calls.clear()
    plugin.max_message_chars = 20
    await harness.send("转发\n12345 " + "x" * 64, mid=5)
    assert harness.bot.calls == []
    assert harness.bot.sent == []
    assert any("message too large" in message for message in harness.ctx.logger.warnings())


async def test_forwardgenerator_image_localization_success(tmp_path: Path) -> None:
    image_bytes = b"\x89PNG fake image bytes"
    http = GenHttp()
    url = "https://cdn.example.com/photo.jpg"
    http.files[url] = image_bytes
    harness = await make_gen(tmp_path, generator_names(), http)
    text = (
        "转发\n"
        f"12345 look [CQ:image,file=photo.jpg,file_size=21,sub_type=0,summary=,url={url}] done\n"
    )
    await harness.send(text, mid=88)

    target = harness.ctx.download_dir / "photo.jpg"
    assert http.downloads == [(url, target)]
    assert target.read_bytes() == image_bytes
    content = harness.bot.forward_payload()["messages"][0]["data"]["content"]
    assert content == [
        text_segment("look "),
        {
            "type": "image",
            "data": {"file": f"file://{target.resolve()}", "id": "40000"},
        },
        text_segment(" done"),
    ]
    # mark_msg_as_read precedes the send; failure of the former is tolerated below.
    assert [name for name, _ in harness.bot.calls] == ["mark_msg_as_read", "send_group_forward_msg"]
    # Only images with both file and url are candidates for localization.
    assert (
        any("missing file or url" in message for message in harness.ctx.logger.warnings()) is False
    )


async def test_forwardgenerator_image_cq_url_decoding_and_path_encoding(tmp_path: Path) -> None:
    # A download directory containing CQ-special characters round-trips through cq_encode.
    root = tmp_path / "od,d&ir"
    http = GenHttp()
    url = "https://cdn.example.com/a.jpg?x=1&y=2"
    http.files[url] = b"abc"
    harness = await make_gen(root, generator_names(), http)
    # The incoming CQ segment escapes "&" as "&amp;".
    text = (
        "转发\n12345 [CQ:image,file=my_photo-1.jpg,url=https://cdn.example.com/a.jpg?x=1&amp;y=2]\n"
    )
    await harness.send(text, mid=91)
    target = harness.ctx.download_dir / "my_photo-1.jpg"
    assert http.downloads == [(url, target)]
    content = harness.bot.forward_payload()["messages"][0]["data"]["content"]
    assert content == [
        {"type": "image", "data": {"file": f"file://{target.resolve()}", "id": "40000"}}
    ]
    assert "&#44;" in str(harness.ctx.download_dir.resolve()) or "," in str(target.resolve())


async def test_forwardgenerator_image_without_url_is_left_untouched(tmp_path: Path) -> None:
    http = GenHttp()
    harness = await make_gen(tmp_path, generator_names(), http)
    text = "转发\n12345 [CQ:image,file=existing.jpg,id=40000] caption\n"
    await harness.send(text, mid=92)
    assert http.downloads == []
    assert harness.bot.forward_payload()["messages"][0]["data"]["content"] == [
        {"type": "image", "data": {"file": "existing.jpg", "id": "40000"}},
        text_segment(" caption"),
    ]
    assert any("missing file or url" in message for message in harness.ctx.logger.warnings())


@pytest.mark.parametrize(
    "filename",
    [
        "../../escape.jpg",
        "..\\..\\escape.jpg",
        "C:\\Windows\\evil.jpg",
        "/etc/passwd",
        "sub/dir.jpg",
        "sub\\dir.jpg",
        "CON",
        "nul.txt",
        "evil.jpg.",
        "bad\x00name.jpg",
        "",
    ],
)
async def test_forwardgenerator_rejects_unsafe_filenames(tmp_path: Path, filename: str) -> None:
    http = GenHttp()
    harness = await make_gen(tmp_path, generator_names(), http)
    url = "https://cdn.example.com/x.jpg"
    text = f"转发\n12345 [CQ:image,file={filename},url={url}]"
    await harness.send(text, mid=93)

    assert http.downloads == []
    assert list(harness.ctx.download_dir.iterdir()) == []
    assert not (tmp_path / "escape.jpg").exists()
    assert not (tmp_path / "resource" / "escape.jpg").exists()
    # The segment is forwarded unchanged so the failure is visible but harmless.
    content = harness.bot.forward_payload()["messages"][0]["data"]["content"]
    assert content[0]["type"] == "image"
    assert content[0]["data"]["file"] == filename
    assert content[0]["data"]["url"] == url
    assert any("unsafe image filename" in message for message in harness.ctx.logger.warnings())


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://cdn.example.com/a.jpg",
        "javascript:alert(1)",
        "data:image/png;base64,AAAA",
        "gopher://127.0.0.1/",
        "//cdn.example.com/a.jpg",
        "",
        "http://127.0.0.1/a.jpg",
        "http://127.0.0.1:8080/a.jpg",
        "http://localhost/a.jpg",
        "http://sub.localhost/a.jpg",
        "http://[::1]/a.jpg",
        "http://10.0.0.5/a.jpg",
        "http://172.16.1.1/a.jpg",
        "http://192.168.1.1/a.jpg",
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0/a.jpg",
        "http://user:pass@cdn.example.com/a.jpg",
    ],
)
async def test_forwardgenerator_rejects_unsafe_urls(tmp_path: Path, url: str) -> None:
    http = GenHttp()
    harness = await make_gen(tmp_path, generator_names(), http)
    text = f"转发\n12345 [CQ:image,file=pic.jpg,url={url}]"
    await harness.send(text, mid=94)

    assert http.downloads == []
    assert list(harness.ctx.download_dir.iterdir()) == []
    content = harness.bot.forward_payload()["messages"][0]["data"]["content"]
    # Unchanged CQ segment: for an empty URL the param parser still sees url="".
    assert content[0]["type"] == "image"
    assert content[0]["data"].get("file") == "pic.jpg"
    assert any("refusing image URL" in message for message in harness.ctx.logger.warnings())


async def test_forwardgenerator_hostname_resolution_blocks_private_answers(tmp_path: Path) -> None:
    http = GenHttp()
    harness = await make_gen(tmp_path, generator_names(), http)
    text = "转发\n12345 [CQ:image,file=pic.jpg,url=https://rebind.example/a.jpg]"

    answers: list[list[str] | Exception] = [["127.0.0.1"]]
    calls: list[tuple[str, int]] = []

    async def resolver(host: str, port: int) -> list[str]:
        calls.append((host, port))
        answer = answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    harness.plugin._resolver = resolver

    await harness.send(text, mid=1)
    assert calls == [("rebind.example", 443)]
    assert http.downloads == []

    # Mixed public/private answers are refused entirely.
    answers[0] = ["93.184.216.34", "10.1.2.3"]
    await harness.send(text, mid=2)
    assert len(calls) == 2
    assert http.downloads == []

    # A public answer is allowed; the HTTP client receives the original hostname.
    answers[0] = ["93.184.216.34"]
    await harness.send(text, mid=3)
    assert calls[-1] == ("rebind.example", 443)
    assert [url for url, _ in http.downloads] == ["https://rebind.example/a.jpg"]
    assert (harness.ctx.download_dir / "pic.jpg").read_bytes() == b"image-bytes"

    # Port defaults follow the URL scheme.
    answers[0] = ["93.184.216.34"]
    await harness.send(text.replace("https://", "http://"), mid=4)
    assert calls[-1] == ("rebind.example", 80)

    # A resolver failure is not fatal here (the real HTTP client would still fail).
    http.downloads.clear()
    answers[0] = OSError("dns down")
    await harness.send(text, mid=5)
    assert len(http.downloads) == 1
    assert calls[-1] == ("rebind.example", 443)

    # Unroutable documentation/example addresses stay usable as fake public hosts.
    http.downloads.clear()
    doc_url = "http://203.0.113.10/doc.jpg"
    await harness.send(f"转发\n12345 [CQ:image,file=doc.jpg,url={doc_url}]", mid=6)
    assert [url for url, _ in http.downloads] == [doc_url]


async def test_forwardgenerator_image_download_count_size_and_error_limits(tmp_path: Path) -> None:
    http = GenHttp()
    urls = [f"https://cdn.example.com/img{i}.jpg" for i in range(3)]
    for url in urls:
        http.files[url] = b"1234567890"
    harness = await make_gen(tmp_path, generator_names(), http)
    plugin = harness.plugin

    # Download count limit: the third image stays as its original CQ segment.
    plugin.max_image_downloads = 2
    text = "转发\n12345 " + " ".join(f"[CQ:image,file=img{i}.jpg,url={urls[i]}]" for i in range(3))
    await harness.send(text, mid=1)
    assert [url for url, _ in http.downloads] == urls[:2]
    assert sorted(path.name for path in harness.ctx.download_dir.iterdir()) == [
        "img0.jpg",
        "img1.jpg",
    ]
    content = harness.bot.forward_payload()["messages"][0]["data"]["content"]
    images = [segment for segment in content if segment["type"] == "image"]
    assert len(images) == 3
    assert images[0]["data"]["id"] == "40000" and images[0]["data"]["file"].endswith("img0.jpg")
    assert images[1]["data"]["id"] == "40000" and images[1]["data"]["file"].endswith("img1.jpg")
    assert images[2]["data"]["file"] == "img2.jpg"
    assert images[2]["data"]["url"] == urls[2]
    assert any("download limit" in message for message in harness.ctx.logger.warnings())
    plugin.max_image_downloads = generator_module.MAX_IMAGE_DOWNLOADS

    # Post-download size limit: the oversized file is deleted and the segment kept.
    http.downloads.clear()
    harness.ctx.download_dir.joinpath("img0.jpg").unlink()
    harness.ctx.download_dir.joinpath("img1.jpg").unlink()
    plugin.max_image_bytes = 10
    url = "https://cdn.example.com/big.jpg"
    http.files[url] = b"x" * 11
    await harness.send(f"转发\n12345 [CQ:image,file=big.jpg,url={url}]", mid=2)
    assert http.downloads == [(url, harness.ctx.download_dir / "big.jpg")]
    assert not (harness.ctx.download_dir / "big.jpg").exists()
    content = harness.bot.last_forward_payload()["messages"][0]["data"]["content"]
    assert content[0]["type"] == "image" and content[0]["data"]["file"] == "big.jpg"
    assert any("too large" in message for message in harness.ctx.logger.warnings())
    plugin.max_image_bytes = generator_module.MAX_IMAGE_BYTES

    # Declared file_size above the limit skips the download entirely.
    http.downloads.clear()
    plugin.max_image_bytes = 100
    url = "https://cdn.example.com/declared.jpg"
    text = f"转发\n12345 [CQ:image,file=declared.jpg,file_size=101,url={url}]"
    await harness.send(text, mid=3)
    assert http.downloads == []
    assert any("too large" in message for message in harness.ctx.logger.warnings())
    plugin.max_image_bytes = generator_module.MAX_IMAGE_BYTES

    # Download failures are caught and leave the original segment in place.
    http.downloads.clear()
    http.error = RuntimeError("boom")
    await harness.send(f"转发\n12345 [CQ:image,file=err.jpg,url={url}] tail", mid=4)
    assert http.downloads == [(url, harness.ctx.download_dir / "err.jpg")]
    content = harness.bot.last_forward_payload()["messages"][0]["data"]["content"]
    assert content[0]["type"] == "image" and content[0]["data"]["file"] == "err.jpg"
    assert content[1] == text_segment(" tail")
    assert any("Failed to download image" in message for message in harness.ctx.logger.warnings())


async def test_forwardgenerator_mark_read_and_username_failures_are_tolerated(
    tmp_path: Path,
) -> None:
    harness = await make_gen(tmp_path, generator_names())
    harness.bot.mark_error = RuntimeError("mark not supported")
    await harness.send("转发\n111 hello [CQ:at,qq=222]", mid=1)
    assert harness.bot.calls[0][0] == "mark_msg_as_read"
    assert harness.bot.calls[-1][0] == "send_group_forward_msg"
    assert harness.bot.forward_payload()["messages"] == [
        node(
            "One",
            "111",
            [
                text_segment("hello "),
                {"type": "at", "data": {"qq": "222", "name": "Two"}},
            ],
        )
    ]

    # Failing name lookups degrade to empty names but still send the forward.
    harness.bot.mark_error = None
    harness.bot.calls.clear()
    harness.bot.username_error = RuntimeError("lookup down")
    await harness.send("转发\n111 hello [CQ:at,qq=222]\n222 forwarded\n", mid=2)
    assert harness.bot.forward_payload()["messages"] == [
        node(
            "", "111", [text_segment("hello "), {"type": "at", "data": {"qq": "222", "name": ""}}]
        ),
        node("", "222", [text_segment("forwarded")]),
    ]
    assert any("get_username" in message for message in harness.ctx.logger.warnings())


async def test_forwardgenerator_handles_malformed_at_and_image_brackets(tmp_path: Path) -> None:
    http = GenHttp()
    harness = await make_gen(tmp_path, generator_names(), http)
    # An unterminated [CQ:at,qq=... is left as literal text instead of crashing.
    await harness.send("转发\n111 hello [CQ:at,qq=222", mid=1)
    content = harness.bot.forward_payload()["messages"][0]["data"]["content"]
    assert content == [text_segment("hello [CQ:at,qq=222")]

    # An unterminated [CQ:image segment is left alone and not downloaded.
    harness.bot.calls.clear()
    await harness.send("转发\n111 [CQ:image,file=a.jpg,url=https://cdn.example.com/a.jpg", mid=2)
    assert http.downloads == []
    content = harness.bot.forward_payload()["messages"][0]["data"]["content"]
    assert content == [text_segment("[CQ:image,file=a.jpg,url=https://cdn.example.com/a.jpg")]


async def test_forwardgenerator_runtime_integration(
    tmp_path: Path, onebot: NamedGroupOneBot
) -> None:
    onebot.roles[(GROUP_A, OTHER)] = "member"
    onebot.roles[(GROUP_A, OP)] = "member"
    onebot.nicknames[OTHER] = "Alice"
    async with running(onebot, tmp_path, ["forwardgenerator"]) as runtime:
        assert "forwardgenerator" in runtime.manager.active
        await runtime.submit_event(
            group_event("转发\n20002 hello [CQ:at,qq=10001]", OTHER, GROUP_A, 42)
        )

        assert onebot.find("mark_msg_as_read", message_id=42) == [
            {"message_id": 42, "group_id": GROUP_A}
        ]
        forwarded = onebot.find("send_group_forward_msg", group_id=GROUP_A)
        assert len(forwarded) == 1
        assert forwarded[0]["messages"] == [
            node(
                "Alice",
                "20002",
                [
                    text_segment("hello "),
                    {"type": "at", "data": {"qq": "10001", "name": "nick10001"}},
                ],
            )
        ]
        assert onebot.find("send_private_forward_msg") == []
