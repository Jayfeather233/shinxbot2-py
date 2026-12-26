"""Default ``cat`` function plugin: English cyber cat virtual pet (port of ``cat``).

Commands are raw messages starting with ``*cat``; the remainder is trimmed.

* ``*cat.help`` -- short usage reply (works without owning a cat).
* ``*cat.adopt <name>`` / ``*cat.rename <name>``.
* Action keywords are searched as substrings in the reference priority order:
  ``intro|info`` -> ``pat|pet`` -> ``feed|food`` -> ``water`` -> ``play`` ->
  ``care`` -> ``abandon`` -> unknown.

State
-----
``data/plugins/cat/user_list.json`` holds the owner QQ numbers and
``data/plugins/cat/users/<qq>.json`` one cat each (``name``, ``color``,
``pattern``, ``food``, ``water``, ``affection``, ``visit``, ``place``).
Templates are read from ``resource/cat/cat_text.json``; a packaged copy is
used when a deployment has no resource file.

Fixes over the C++ reference
----------------------------
* Orphan ``user_list.json`` entries whose cat file is missing or corrupt are
  logged and skipped instead of leaving an uninitialised cat in memory.
* Water decays once per absence (the reference subtracted the same amount
  twice) and every statistic is clamped to its valid range.
* Time decay and the passive room change are persisted, so a run of
  unrecognised commands during one absence cannot decay the cat repeatedly.
* Randomness and the clock are injectable through ``rng=`` / ``clock=``.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import trim
from shinxbot.storage import read_json, write_json

__all__ = [
    "COLORS",
    "HELP_TEXT",
    "NO_CAT_TEXT",
    "PATTERNS",
    "PLACES",
    "PLUGIN",
    "Cat",
    "CatPlugin",
]

PLACES: tuple[str, ...] = ("living_room", "kitchen", "bedroom", "bathroom")
COLORS: tuple[str, ...] = ("black", "white", "gray", "orange", "brown")
PATTERNS: tuple[str, ...] = ("solid", "tabby", "tortoiseshell", "calico", "siamese")

DECAY_AFTER_SECONDS = 6 * 3600
MOVE_AFTER_SECONDS = 60
_MAX_NAME_ATTEMPTS = 100

HELP_TEXT = (
    "An interactive cat!\n"
    "First use adopt to have one.\n"
    "Then you can play, feed and so on!(start with *cat)"
)
NO_CAT_TEXT = "You don't have one!\nUse *cat.adopt name to get a cute cat!"
NO_CAT_SHORT = "You don't have one!"
ALREADY_HAVE_CAT = "You already have one!"
NAME_REQUIRED = "Please give it a name"
ABANDON_REPLY = "YOU.SHOULD.NOT.DO.THAT."
UNRECOGNIZED_REPLY = "I don't recognize that."
PLUGIN_HELP = "online cat. *cat.help"


@dataclass
class Cat:
    """One saved cat (the fields of the C++ ``Cat`` class)."""

    user_id: int
    name: str
    color: str
    pattern: str
    food: int = 50
    water: int = 50
    affection: int = 50
    visit: int = 0
    place: int = 0

    def to_dict(self) -> dict[str, Any]:
        """JSON layout of the reference ``Cat::getinfo``."""

        return {
            "name": self.name,
            "color": self.color,
            "pattern": self.pattern,
            "food": int(self.food),
            "water": int(self.water),
            "affection": int(self.affection),
            "visit": int(self.visit),
            "place": int(self.place),
        }


def _as_int(value: Any) -> int | None:
    """Best-effort integer conversion of a JSON value (``None`` when unusable)."""

    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value == value and value not in (float("inf"), float("-inf")):
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            try:
                return int(float(text))
            except ValueError:
                return None
    return None


def _as_user_id(value: Any) -> int | None:
    number = _as_int(value)
    if number is None or number <= 0:
        return None
    return number


def _clamp(value: int, low: int, high: int) -> int:
    return low if value < low else high if value > high else value


class CatPlugin(Plugin):
    name = "cat"
    version = "1.0.0"
    description = "English cyber cat virtual pet (*cat.adopt / *cat.help)"
    kind = "function"

    def __init__(self, ctx: Any, *, rng: Any = None, clock: Any = None) -> None:
        super().__init__(ctx)
        # ``random`` and ``time.time`` are only defaults; tests inject fakes.
        self._rng: Any = rng if rng is not None else random
        self._clock: Any = clock if clock is not None else time.time
        self._cats: dict[int, Cat] = {}
        self._text: dict[str, Any] = {}
        self._loaded = False

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        self._load_state()

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        # Per-user cats are mutable game state rather than configuration.
        return False

    async def teardown(self) -> None:
        self._cats.clear()
        self._text = {}
        self._loaded = False

    # ---------------------------------------------------------------- storage
    def _cat_path(self, user_id: int) -> Path:
        # ``user_id`` is always a validated positive int, so it cannot escape
        # the users directory.
        return self.ctx.data_dir / "users" / f"{int(user_id)}.json"

    def _user_list_path(self) -> Path:
        return self.ctx.data_dir / "user_list.json"

    def _text_candidates(self) -> tuple[Path, ...]:
        resource_root = getattr(self.ctx, "resource_root", None)
        if resource_root is None:
            resource_root = Path(getattr(self.ctx, "root", ".")) / "resource"
        primary = Path(resource_root) / "cat" / "cat_text.json"
        packaged = Path(__file__).resolve().with_name("cat_text.json")
        return primary, packaged

    def _load_text(self) -> dict[str, Any]:
        primary = self._text_candidates()[0]
        for path in self._text_candidates():
            try:
                data = read_json(path)
            except (OSError, ValueError) as exc:
                self.ctx.logger.error(f"cat: cannot read {path}: {exc}")
                continue
            if data is None:
                continue
            if isinstance(data, dict):
                return data
            self.ctx.logger.error(f"cat: {path} is not a JSON object")
        self.ctx.logger.error(f"Missing file: {primary}")
        return {}

    def _load_state(self) -> None:
        self._text = self._load_text()
        self._cats = {}
        try:
            listed = read_json(self._user_list_path(), [], create_default=True)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            self.ctx.logger.warning(
                f"cat: cannot read user_list.json: {exc}; starting without cats"
            )
            listed = []
        if not isinstance(listed, list):
            self.ctx.logger.warning("cat: user_list.json is not a list; ignoring it")
            listed = []
        for item in listed:
            user_id = _as_user_id(item)
            if user_id is None:
                self.ctx.logger.warning(
                    f"cat: ignoring invalid user id in user_list.json: {item!r}"
                )
                continue
            if user_id in self._cats:
                continue
            cat = self._load_cat(user_id)
            if cat is None:
                # The reference left every field uninitialised here; dropping
                # the orphan entry lets the user adopt a fresh cat instead.
                continue
            self._cats[user_id] = cat
        self._loaded = True

    def _load_cat(self, user_id: int) -> Cat | None:
        path = self._cat_path(user_id)
        if not path.is_file():
            self.ctx.logger.warning(f"Missing cat file, user: {user_id}")
            return None
        try:
            data = read_json(path)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            self.ctx.logger.warning(f"cat: invalid cat file for user {user_id}: {exc}")
            return None
        if not isinstance(data, dict):
            self.ctx.logger.warning(f"cat: cat file for user {user_id} is not a JSON object")
            return None
        name = data.get("name")
        if not isinstance(name, str) or not name:
            self.ctx.logger.warning(f"cat: cat file for user {user_id} has no valid name")
            return None
        color = data.get("color")
        if not isinstance(color, str) or not color:
            color = COLORS[0]
        pattern = data.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            pattern = PATTERNS[0]
        food = _as_int(data.get("food"))
        water = _as_int(data.get("water"))
        affection = _as_int(data.get("affection"))
        visit = _as_int(data.get("visit"))
        place = _as_int(data.get("place"))
        return Cat(
            user_id=user_id,
            name=name,
            color=color,
            pattern=pattern,
            food=_clamp(50 if food is None else food, 0, 100),
            water=_clamp(50 if water is None else water, 0, 100),
            affection=_clamp(50 if affection is None else affection, 0, 255),
            # A missing timestamp means "now" instead of "epoch" so a partial
            # save file is not punished with 50+ years of decay.
            visit=int(self._clock()) if visit is None else visit,
            place=place if place is not None and 0 <= place < len(PLACES) else 0,
        )

    def _save_cat(self, cat: Cat) -> None:
        try:
            write_json(self._cat_path(cat.user_id), cat.to_dict())
        except OSError as exc:
            self.ctx.logger.error(f"cat: cannot save cat for user {cat.user_id}: {exc}")

    def _save_user_list(self) -> None:
        try:
            write_json(self._user_list_path(), sorted(self._cats))
        except OSError as exc:
            self.ctx.logger.error(f"cat: cannot save user_list.json: {exc}")

    # ---------------------------------------------------------------- random
    def _randbelow(self, limit: int) -> int:
        if limit <= 0:
            return 0
        return int(self._rng.randrange(limit))

    def _text_items(self, *keys: str) -> list[str]:
        node: Any = self._text
        for key in keys:
            if not isinstance(node, dict):
                return []
            node = node.get(key)
        if not isinstance(node, list):
            return []
        return [item for item in node if isinstance(item, str)]

    def _pick_text(self, *keys: str) -> str:
        items = self._text_items(*keys)
        if not items:
            return ""
        return items[self._randbelow(len(items))]

    @staticmethod
    def _render(template: str, name: str) -> str:
        return template.replace("{cat_name}", name)

    # ------------------------------------------------------------- formatting
    @staticmethod
    def _humanread_info(cat: Cat) -> str:
        return (
            f"name:\t{cat.name}\n"
            f"color:\t{cat.color}\n"
            f"pattern:\t{cat.pattern}\n"
            f"food: {'good' if cat.food > 50 else 'hungry'}\n"
            f"water: {'good' if cat.water > 50 else 'thirsty'}\n"
            f"affection: {'good' if cat.affection > 50 else 'not good'}\n"
            f"place: {PLACES[cat.place]}"
        )

    def _adopt_reply(self, cat: Cat) -> str:
        return self._render(self._pick_text("adopt"), cat.name) + "\n" + self._humanread_info(cat)

    def _intro_reply(self, cat: Cat) -> str:
        return self._render(self._pick_text("intro"), cat.name) + "\n" + self._humanread_info(cat)

    def _new_cat(self, user_id: int, name: str) -> Cat:
        # Keep the reference's random draw order: place, colour, pattern.
        now = int(self._clock())
        place = self._randbelow(len(PLACES))
        color = COLORS[self._randbelow(len(COLORS))]
        pattern = PATTERNS[self._randbelow(len(PATTERNS))]
        cat = Cat(user_id=user_id, name=name, color=color, pattern=pattern, visit=now, place=place)
        self._save_cat(cat)
        return cat

    def _move(self, cat: Cat) -> str:
        previous = cat.place
        new_place = previous
        for _ in range(_MAX_NAME_ATTEMPTS):
            candidate = self._randbelow(len(PLACES))
            if candidate != previous:
                new_place = candidate
                break
        else:
            # A degenerate injected RNG must not hang the bot.
            new_place = (previous + 1) % len(PLACES)
        cat.place = new_place
        location = PLACES[new_place]
        return f"Your cat moved to {location}\n" + self._render(
            self._pick_text("place", location), cat.name
        )

    # --------------------------------------------------------------- gameplay
    def _process_cat(self, cat: Cat, body: str) -> str:
        now = int(self._clock())
        elapsed = now - cat.visit
        dirty = False
        if elapsed > DECAY_AFTER_SECONDS:
            cat.affection = max(0, cat.affection - 10)
            # One decay per absence, using truncating integer division like the
            # reference formula (which sadly subtracted it twice).
            decay = (10 * elapsed) // (3600 * 6)
            cat.water = max(0, cat.water - decay)
            cat.visit = now
            dirty = True

        res = ""
        if cat.affection <= 50 and self._randbelow(3) == 0:
            res += self._render(self._pick_text("affection_low"), cat.name) + "\n"
        if elapsed > MOVE_AFTER_SECONDS:
            res += self._move(cat) + "\n"
            cat.visit = now
            dirty = True

        pseudo = "&#91;cat&#93;" + body
        if "intro" in pseudo or "info" in pseudo:
            res += self._intro_reply(cat)
        elif "pat" in pseudo or "pet" in pseudo:
            cat.affection = min(cat.affection + 10, 255)
            cat.visit = now
            dirty = True
            res += self._render(self._pick_text("pat"), cat.name)
        elif "feed" in pseudo or "food" in pseudo:
            if cat.food >= 90:
                cat.visit = now
                dirty = True
                res += self._render(self._pick_text("feed", "full"), cat.name)
            else:
                cat.food = min(cat.food + 10, 100)
                cat.water = min(cat.water + 5, 100)
                cat.affection = min(cat.affection + 5, 255)
                cat.visit = now
                dirty = True
                res += self._render(self._pick_text("feed", "hungry"), cat.name)
        elif "water" in pseudo:
            if cat.water >= 90:
                cat.visit = now
                dirty = True
                res += self._render(self._pick_text("water", "full"), cat.name)
            else:
                cat.water = min(cat.water + 10, 100)
                cat.visit = now
                dirty = True
                res += self._render(self._pick_text("water", "thirsty"), cat.name)
        elif "play" in pseudo:
            cat.affection = min(cat.affection + 10, 255)
            cat.food = max(cat.food - 5, 0)
            cat.visit = now
            dirty = True
            res += self._render(self._pick_text("play"), cat.name)
        elif "care" in pseudo:
            cat.food = min(cat.food + 5, 100)
            cat.water = min(cat.water + 5, 100)
            cat.affection = min(cat.affection + 5, 255)
            cat.visit = now
            dirty = True
            res += self._render(self._pick_text("care"), cat.name)
        elif "abandon" in pseudo:
            res += ABANDON_REPLY
        else:
            res += UNRECOGNIZED_REPLY

        if dirty:
            self._save_cat(cat)
        return res

    # --------------------------------------------------------------- messages
    def check(self, message: str, meta: MsgMeta | None = None) -> bool:
        return message.startswith("*cat")

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text or ""
        if not self.check(text, meta):
            return
        if not self._loaded:
            self._load_state()
        user_id = int(meta.user_id)
        if user_id <= 0:
            return
        body = trim(text[len("*cat") :])
        pseudo = "&#91;cat&#93;" + body

        if pseudo == "&#91;cat&#93;.help":
            await self.ctx.bot.send(HELP_TEXT, meta)
            return

        # ``find(...) == 13`` in the reference is exactly "body starts with".
        if pseudo.find(".adopt") == 13:
            if user_id in self._cats:
                await self.ctx.bot.send(ALREADY_HAVE_CAT, meta)
                return
            name = trim(pseudo[19:])
            if not name:
                await self.ctx.bot.send(NAME_REQUIRED, meta)
                return
            cat = self._new_cat(user_id, name)
            self._cats[user_id] = cat
            await self.ctx.bot.send(self._adopt_reply(cat), meta)
            self._save_user_list()
            return

        if pseudo.find(".rename") == 13:
            cat = self._cats.get(user_id)
            if cat is None:
                await self.ctx.bot.send(NO_CAT_SHORT, meta)
                return
            name = trim(pseudo[20:])
            if not name:
                await self.ctx.bot.send(NAME_REQUIRED, meta)
                return
            cat.name = name
            self._save_cat(cat)
            await self.ctx.bot.send("change name to " + name, meta)
            self._save_user_list()
            return

        cat = self._cats.get(user_id)
        if cat is None:
            await self.ctx.bot.send(NO_CAT_TEXT, meta)
            return
        reply = self._process_cat(cat, body)
        await self.ctx.bot.send(reply, meta)

    # ------------------------------------------------------------------- meta
    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return PLUGIN_HELP


PLUGIN = CatPlugin
