"""蔚蓝猜地图 (guessmap) plugin.

Python port of ``shinxbot2-plugins/functions/guessmap``.  A random square crop
of a map screenshot is shown; players guess the map name (or one of its
aliases).  Guessing enough times earns roll/hint assistance.  All image work
runs in a worker thread through :func:`asyncio.to_thread`.
"""

from __future__ import annotations

import asyncio
import math
import os
import random
import tempfile
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageStat

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import my_string_to_int64, trim

EASY_CROP = 256
HARD_CROP = 128
ULTRA_CROP = 64
COOLDOWN_SECONDS = 45
HINT_EXPAND_STEP = 32
MAX_ROLL_COUNT = 4
MAX_HINT_COUNT = 6
DEFAULT_ASSIST_GUESS_COOLDOWN = 4
RECENT_MAP_HISTORY = 10
DEFAULT_ASSIST_COOLDOWN_KEY = "__default__"

DETAIL_HELP = (
    "蔚蓝猜地图\n"
    "*guess.help: 查看本帮助\n"
    "*guess_start_easy/hard/ultra/imp: 开始猜图\n"
    "*guess_start_任意文本: 随机难度开始（16-256）\n"
    "*guess <答案>: 提交答案\n"
    "*guess_roll: 同尺寸换位置\n"
    "*guess_hint: 扩大提示范围\n"
    "*guess_cd: 查看当前每次提示需要猜测次数\n"
    "*guess_cd 数字: 设置当前提示冷却\n"
    "*guess_giveup: 放弃并揭晓答案\n"
    "*guess_check: 检查题库状态"
)

PLUGIN_HELP = "蔚蓝猜地图：根据截图猜地图。帮助：*guess.help"

_REMOVED_CHARS = frozenset(" .,-'!，！…。:：+_\n\r\t")
_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})


# --------------------------------------------------------------------- helpers
def round_half_away(value: float) -> int:
    """``std::round`` for non-negative values (Python's round is bankers')."""

    return int(math.floor(value + 0.5))


def get_center_16_9_region(width: int, height: int) -> tuple[int, int, int, int]:
    """Return ``(left, top, width, height)`` of the centered 16:9 play area."""

    if width <= 0 or height <= 0:
        return 0, 0, 0, 0
    target = 16.0 / 9.0
    aspect = float(width) / float(height)
    if aspect > target:
        region_height = height
        region_width = round_half_away(height * target)
        left = (width - region_width) // 2
        top = 0
    else:
        region_width = width
        region_height = round_half_away(width / target)
        left = 0
        top = (height - region_height) // 2
    region_width = max(0, min(region_width, width))
    region_height = max(0, min(region_height, height))
    left = max(0, min(left, width - region_width))
    top = max(0, min(top, height - region_height))
    return left, top, region_width, region_height


def normalize_answer(text: str) -> str:
    """Case-fold and drop the punctuation the C++ implementation ignores."""

    result: list[str] = []
    for char in text:
        lowered = char.lower()
        if lowered in _REMOVED_CHARS:
            continue
        result.append(lowered)
    return "".join(result)


def parse_collection_and_hall(file_path: str) -> tuple[str, str]:
    normalized = file_path.replace("\\", "/")
    parts = [trim(part) for part in normalized.split("/")]
    parts = [part for part in parts if part]
    collection = parts[0] if parts else "(unknown)"
    hall = parts[1] if len(parts) >= 2 else "(未分大厅)"
    return collection, hall


def get_guess_arg(message: str) -> str:
    if not message.startswith("*guess"):
        return ""
    return trim(message[len("*guess") :])


def resolve_start_crop(message: str, randint: Callable[[int, int], int]) -> int:
    """Mirror ``guessmap::get_start_crop``; ``randint`` is inclusive."""

    if message.startswith("*guess_start_hard"):
        return HARD_CROP
    if message.startswith("*guess_start_ultra"):
        return ULTRA_CROP
    if message.startswith("*guess_start_imp"):
        return randint(8, 16)
    prefix = "*guess_start_"
    if message.startswith(prefix):
        mode = trim(message[len(prefix) :])
        split = len(mode)
        for index, char in enumerate(mode):
            if char in " \t":
                split = index
                break
        mode = mode[:split].lower()
        if mode and mode not in {"easy", "hard", "ultra", "imp"}:
            return randint(16, 256)
    return EASY_CROP


def is_nonsense(image: Image.Image) -> bool:
    """True when a crop has almost no colour variance (sum of variances < 300)."""

    rgb = image.convert("RGB")
    width, height = rgb.size
    if width == 0 or height == 0:
        return True
    stat = ImageStat.Stat(rgb)
    count = float(width * height)
    variance_sum = 0.0
    for total, sum2 in zip(stat.sum, stat.sum2, strict=True):
        mean = total / count
        variance_sum += sum2 / count - mean * mean
    return variance_sum < 300.0


def save_png_atomic(image: Image.Image, path: str | os.PathLike[str]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
    )
    os.close(fd)
    try:
        image.save(temporary, format="PNG")
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _open_rgb(path: str | os.PathLike[str]) -> Image.Image | None:
    try:
        with Image.open(path) as image:
            image.load()
            return image.convert("RGB")
    except Exception:  # missing / corrupt / unsupported image
        return None


def _unlink(path: str | os.PathLike[str]) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _cq_file(path: str | os.PathLike[str]) -> str:
    return str(Path(path).resolve())


def _erase_first_path(paths: list[str], target: str) -> None:
    try:
        paths.remove(target)
    except ValueError:
        pass


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(value)
    if isinstance(value, str):
        return my_string_to_int64(value)
    return None


# ----------------------------------------------------------------------- state
@dataclass(slots=True)
class MapEntry:
    file_path: str
    answer: str
    aliases: frozenset[str]
    images: list[str]


@dataclass(slots=True)
class RevealBox:
    left: int = 0
    top: int = 0
    right: int = 0
    bottom: int = 0
    crop_size: int = EASY_CROP


@dataclass(slots=True)
class SessionState:
    active: bool = False
    map_index: int = 0
    source_image: str = ""
    left: int = 0
    top: int = 0
    right: int = 0
    bottom: int = 0
    crop_size: int = EASY_CROP
    total_guess_count: int = 0
    roll_count: int = 0
    hint_count: int = 0
    assist_used_count: int = 0
    image_seq: int = 0
    current_track: int = 0
    started_at: float = 0.0
    guessed_users: set[int] = field(default_factory=set)
    tracks: list[RevealBox] = field(default_factory=list)
    hint_images: list[str] = field(default_factory=list)
    temp_files: list[str] = field(default_factory=list)
    # Snapshot of the chosen map so reloading maps mid-game cannot crash or
    # silently swap the answer of an already running round.
    answer: str = ""
    aliases: frozenset[str] = field(default_factory=frozenset)


class GuessMap(Plugin):
    name = "guessmap"
    version = "1.0.0"
    description = "蔚蓝猜地图：根据截图猜地图。"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self.maps: list[MapEntry] = []
        self.sessions: dict[str, SessionState] = {}
        self.cooldown: dict[str, float] = {}
        self.assist_cooldown: dict[str, int] = {}
        self.recent_map_history: dict[str, deque[int]] = {}
        # Optional ``random.Random`` instance for deterministic tests.
        self.rng: random.Random | None = None
        self.cache_root = self.ctx.resource_root / "guessmap"
        self.images_dir = self.cache_root / "images"
        self.maps_config_path = self.ctx.config_dir / "maps.json"
        self.cooldown_config_path = self.ctx.config_dir / "cooldown.json"

    # -------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        try:
            self.cache_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.ctx.logger.warning(f"guessmap: cannot create cache directory: {exc}")
        self._load_cooldown_config()
        if not self._load_maps():
            self.ctx.logger.warning(f"guessmap: failed to load maps from {self.maps_config_path}")
        self.ctx.backup_add(self.images_dir, rele_path="resource/guessmap/images/")

    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        return PLUGIN_HELP

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        self.sessions.clear()
        self.cooldown.clear()
        self.recent_map_history.clear()
        self._load_cooldown_config()
        return self._load_maps()

    # ------------------------------------------------------------------ random
    def _randint(self, low: int, high: int) -> int:
        """Inclusive random integer; mirrors C++ ``get_random(mini, maxi)``."""

        if high <= low:
            return low
        if self.rng is not None:
            return self.rng.randint(low, high)
        return random.randint(low, high)

    def _randrange(self, count: int) -> int:
        if count <= 0:
            return 0
        return self._randint(0, count - 1)

    # ------------------------------------------------------------------- paths
    def _cropped_output_path(self, scope_id: str) -> str:
        return str((self.cache_root / f"{scope_id}_crop.png").resolve())

    def _reveal_output_path(self, scope_id: str) -> str:
        return str((self.cache_root / f"{scope_id}_reveal.png").resolve())

    def _hint_output_path(self, scope_id: str, seq: int) -> str:
        return str((self.cache_root / f"{scope_id}_hint_{seq}.png").resolve())

    @staticmethod
    def _scope_id(meta: MsgMeta) -> str:
        if meta.message_type == "group":
            return "g" + str(meta.group_id)
        return "u" + str(meta.user_id)

    # ------------------------------------------------------------------ config
    def _load_cooldown_config(self) -> None:
        self.assist_cooldown.clear()
        try:
            root = self.ctx.load_config(
                {"default_guess_cooldown": DEFAULT_ASSIST_GUESS_COOLDOWN, "scope": {}},
                "cooldown.json",
            )
        except Exception as exc:
            self.ctx.logger.warning(f"guessmap: failed to read cooldown config: {exc}")
            return
        if not isinstance(root, dict):
            return
        default = root.get("default_guess_cooldown")
        if isinstance(default, int) and not isinstance(default, bool):
            self.assist_cooldown[DEFAULT_ASSIST_COOLDOWN_KEY] = max(0, default)
        scope = root.get("scope")
        if isinstance(scope, dict):
            for key, value in scope.items():
                parsed = _coerce_int(value)
                if parsed is not None:
                    self.assist_cooldown[str(key)] = max(0, parsed)

    def _save_cooldown_config(self) -> None:
        root: dict[str, Any] = {
            "default_guess_cooldown": self.assist_cooldown.get(
                DEFAULT_ASSIST_COOLDOWN_KEY, DEFAULT_ASSIST_GUESS_COOLDOWN
            ),
            "scope": {
                key: self.assist_cooldown[key]
                for key in sorted(self.assist_cooldown)
                if key != DEFAULT_ASSIST_COOLDOWN_KEY
            },
        }
        try:
            self.ctx.save_config(root, "cooldown.json")
        except Exception as exc:
            self.ctx.logger.warning(f"guessmap: failed to save cooldown config: {exc}")

    def _get_assist_cooldown_guess(self, scope_id: str) -> int:
        if scope_id in self.assist_cooldown:
            return max(0, self.assist_cooldown[scope_id])
        if DEFAULT_ASSIST_COOLDOWN_KEY in self.assist_cooldown:
            return max(0, self.assist_cooldown[DEFAULT_ASSIST_COOLDOWN_KEY])
        return DEFAULT_ASSIST_GUESS_COOLDOWN

    @staticmethod
    def _available_assist_uses(state: SessionState, cooldown_guess: int) -> int:
        if cooldown_guess <= 0:
            return 1
        earned = state.total_guess_count // cooldown_guess
        return earned - state.assist_used_count

    def _can_use_assist(self, state: SessionState, cooldown_guess: int) -> bool:
        return self._available_assist_uses(state, cooldown_guess) > 0

    def _is_cooldown_active(self, scope_id: str) -> bool:
        deadline = self.cooldown.get(scope_id)
        if deadline is None:
            return False
        return time.monotonic() < deadline

    def _load_maps(self) -> bool:
        try:
            root = self.ctx.load_config([], "maps.json")
        except Exception as exc:
            self.ctx.logger.warning(f"guessmap: failed to read maps config: {exc}")
            return False
        if not isinstance(root, list):
            return False

        loaded: list[MapEntry] = []
        for item in root:
            if not isinstance(item, dict):
                continue
            if "file_path" not in item or "answer" not in item:
                continue
            raw_path = item.get("file_path")
            raw_answer = item.get("answer")
            if not isinstance(raw_path, str) or not isinstance(raw_answer, str):
                continue
            file_path = trim(raw_path)
            answer = trim(raw_answer)
            aliases = {normalize_answer(answer)}
            raw_aliases = item.get("alias")
            if isinstance(raw_aliases, list):
                for alias in raw_aliases:
                    if isinstance(alias, str):
                        aliases.add(normalize_answer(alias))

            directory = self.images_dir / file_path
            try:
                if not directory.is_dir():
                    continue
                with os.scandir(directory) as iterator:
                    entries = sorted(iterator, key=lambda entry: entry.name)
            except OSError:
                continue
            images: list[str] = []
            for entry in entries:
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                if Path(entry.name).suffix.lower() not in _IMAGE_EXTENSIONS:
                    continue
                images.append(str(Path(entry.path).resolve()))
            if images:
                loaded.append(
                    MapEntry(
                        file_path=file_path,
                        answer=answer,
                        aliases=frozenset(aliases),
                        images=images,
                    )
                )
        self.maps = loaded
        return bool(self.maps)

    # ------------------------------------------------------------------ history
    def _pick_map_index(self, scope_id: str) -> int:
        recent = set(self.recent_map_history.get(scope_id, ()))
        all_candidates = [index for index, entry in enumerate(self.maps) if entry.images]
        fresh = [index for index in all_candidates if index not in recent]
        pool = fresh if fresh else all_candidates
        if not pool:
            return len(self.maps)
        return pool[self._randrange(len(pool))]

    def _record_recent_map(self, scope_id: str, map_index: int) -> None:
        history = self.recent_map_history.get(scope_id)
        if history is None:
            history = deque(maxlen=RECENT_MAP_HISTORY)
            self.recent_map_history[scope_id] = history
        while map_index in history:
            history.remove(map_index)
        history.append(map_index)
        while len(history) > RECENT_MAP_HISTORY:
            history.popleft()

    # ------------------------------------------------------------------- images
    def _get_start_crop(self, message: str) -> int:
        return resolve_start_crop(message, self._randint)

    def _random_position_in_image(self, rgb: Image.Image, crop_size: int) -> tuple[int, int] | None:
        width, height = rgb.size
        play_left, play_top, play_width, play_height = get_center_16_9_region(width, height)
        if play_width < crop_size or play_height < crop_size:
            return None
        left = play_left
        top = play_top
        max_left = play_left + play_width - crop_size
        max_top = play_top + play_height - crop_size
        for _ in range(20):
            left = self._randint(play_left, max_left)
            top = self._randint(play_top, max_top)
            cropped = rgb.crop((left, top, left + crop_size, top + crop_size))
            if not is_nonsense(cropped):
                return left, top
        left = self._randint(play_left, max_left)
        top = self._randint(play_top, max_top)
        return left, top

    def _try_random_position(self, state: SessionState, crop_size: int) -> tuple[int, int] | None:
        rgb = _open_rgb(state.source_image)
        if rgb is None:
            return None
        return self._random_position_in_image(rgb, crop_size)

    def _write_hint_crop(
        self, state: SessionState, left: int, top: int, crop_size: int, out_file: str
    ) -> bool:
        rgb = _open_rgb(state.source_image)
        if rgb is None:
            return False
        try:
            cropped = rgb.crop((left, top, left + crop_size, top + crop_size))
            if cropped.size != (crop_size, crop_size):
                return False
            save_png_atomic(cropped, out_file)
        except Exception:
            return False
        return True

    def _append_hint_image(self, state: SessionState, scope_id: str) -> bool:
        out = self._hint_output_path(scope_id, state.image_seq)
        state.image_seq += 1
        if not self._write_hint_crop(state, state.left, state.top, state.crop_size, out):
            return False
        state.hint_images.append(out)
        state.temp_files.append(out)
        return True

    def _roll_hint(
        self, state: SessionState, scope_id: str, ignore_usage_cap: bool = False
    ) -> bool:
        if not ignore_usage_cap and state.roll_count >= MAX_ROLL_COUNT:
            return False
        position = self._try_random_position(state, state.crop_size)
        if position is None:
            return False
        left, top = position
        state.left = left
        state.top = top
        state.right = left + state.crop_size
        state.bottom = top + state.crop_size
        state.roll_count += 1
        state.tracks.append(
            RevealBox(
                left=state.left,
                top=state.top,
                right=state.right,
                bottom=state.bottom,
                crop_size=state.crop_size,
            )
        )
        state.current_track = len(state.tracks) - 1
        return self._append_hint_image(state, scope_id)

    def _expand_hint(
        self, state: SessionState, scope_id: str, ignore_usage_cap: bool = False
    ) -> bool:
        if not ignore_usage_cap and state.hint_count >= MAX_HINT_COUNT:
            return False
        rgb = _open_rgb(state.source_image)
        if rgb is None:
            return False
        width, height = rgb.size
        play_left, play_top, play_width, play_height = get_center_16_9_region(width, height)
        if play_width <= 0 or play_height <= 0:
            return False
        new_size = min(state.crop_size + HINT_EXPAND_STEP, play_width, play_height)
        if new_size <= state.crop_size:
            return False
        center_x = state.left + state.crop_size // 2
        center_y = state.top + state.crop_size // 2
        new_left = center_x - new_size // 2
        new_top = center_y - new_size // 2
        new_left = max(play_left, min(new_left, play_left + play_width - new_size))
        new_top = max(play_top, min(new_top, play_top + play_height - new_size))

        state.crop_size = new_size
        state.left = new_left
        state.top = new_top
        state.right = state.left + state.crop_size
        state.bottom = state.top + state.crop_size
        state.hint_count += 1
        if 0 <= state.current_track < len(state.tracks):
            track = state.tracks[state.current_track]
            track.left = state.left
            track.top = state.top
            track.right = state.right
            track.bottom = state.bottom
            track.crop_size = state.crop_size

        out = self._hint_output_path(scope_id, state.image_seq)
        state.image_seq += 1
        if not self._write_hint_crop(state, state.left, state.top, state.crop_size, out):
            return False
        if 0 <= state.current_track < len(state.hint_images):
            old = state.hint_images[state.current_track]
            _unlink(old)
            _erase_first_path(state.temp_files, old)
            state.hint_images[state.current_track] = out
        else:
            state.hint_images.append(out)
        state.temp_files.append(out)
        return True

    def _build_reveal_image(self, state: SessionState, out_file: str) -> bool:
        rgb = _open_rgb(state.source_image)
        if rgb is None:
            return False
        width, height = rgb.size
        play_left, play_top, play_width, play_height = get_center_16_9_region(width, height)
        if play_width <= 0 or play_height <= 0:
            return False
        try:
            canvas = rgb.crop((play_left, play_top, play_left + play_width, play_top + play_height))
        except Exception:
            return False
        draw = ImageDraw.Draw(canvas)
        canvas_width, canvas_height = canvas.size
        boxes = state.tracks or [
            RevealBox(
                left=state.left,
                top=state.top,
                right=state.right,
                bottom=state.bottom,
                crop_size=state.crop_size,
            )
        ]
        red = (255, 0, 0)
        for box in boxes:
            rel_left = box.left - play_left
            rel_top = box.top - play_top
            rel_right = box.right - play_left
            rel_bottom = box.bottom - play_top
            left = max(0, min(rel_left, canvas_width - 1))
            top = max(0, min(rel_top, canvas_height - 1))
            right = max(0, min(rel_right, canvas_width))
            bottom = max(0, min(rel_bottom, canvas_height))
            for thick in range(7):
                y1 = top + thick
                y2 = bottom - 1 - thick
                x1 = left + thick
                x2 = right - 1 - thick
                if 0 <= y1 < canvas_height and right > left:
                    draw.line([(left, y1), (right - 1, y1)], fill=red)
                if 0 <= y2 < canvas_height and right > left:
                    draw.line([(left, y2), (right - 1, y2)], fill=red)
                if 0 <= x1 < canvas_width and bottom > top:
                    draw.line([(x1, top), (x1, bottom - 1)], fill=red)
                if 0 <= x2 < canvas_width and bottom > top:
                    draw.line([(x2, top), (x2, bottom - 1)], fill=red)
        try:
            save_png_atomic(canvas, out_file)
        except Exception:
            return False
        return True

    def _cleanup_generated_images(self, scope_id: str) -> None:
        state = self.sessions.get(scope_id)
        if state is not None:
            for path in state.temp_files:
                _unlink(path)
        _unlink(self._cropped_output_path(scope_id))
        _unlink(self._reveal_output_path(scope_id))

    # --------------------------------------------------------------- game flow
    def _start_game(self, scope_id: str, crop_size: int) -> bool:
        if not self.maps:
            self._load_maps()
        if not self.maps:
            return False
        for _attempt in range(100):
            map_index = self._pick_map_index(scope_id)
            if map_index >= len(self.maps):
                return False
            entry = self.maps[map_index]
            if not entry.images:
                continue
            image_index = self._randrange(len(entry.images))
            source_image = entry.images[image_index]
            rgb = _open_rgb(source_image)
            if rgb is None:
                continue
            width, height = rgb.size
            play_left, play_top, play_width, play_height = get_center_16_9_region(width, height)
            if play_width < crop_size or play_height < crop_size:
                continue
            position = self._random_position_in_image(rgb, crop_size)
            if position is None:
                continue
            left, top = position
            state = SessionState(
                active=True,
                map_index=map_index,
                source_image=source_image,
                left=left,
                top=top,
                right=left + crop_size,
                bottom=top + crop_size,
                crop_size=crop_size,
                started_at=time.monotonic(),
                tracks=[
                    RevealBox(
                        left=left,
                        top=top,
                        right=left + crop_size,
                        bottom=top + crop_size,
                        crop_size=crop_size,
                    )
                ],
                answer=entry.answer,
                aliases=entry.aliases,
            )
            if not self._append_hint_image(state, scope_id):
                continue
            self.sessions[scope_id] = state
            self._record_recent_map(scope_id, map_index)
            self.cooldown[scope_id] = time.monotonic() + COOLDOWN_SECONDS
            return True
        return False

    # ---------------------------------------------------------------- messages
    async def _send_all_hint_images(self, meta: MsgMeta, state: SessionState, text: str) -> None:
        message = text
        first = True
        for path in state.hint_images:
            if first:
                message += "\n"
                first = False
            message += f"[CQ:image,file=file://{_cq_file(path)},id=40000]"
        await self.ctx.bot.send(message, meta)

    async def _react_or_reply(self, meta: MsgMeta, emoji_id: str, fallback_text: str) -> None:
        ok = False
        try:
            response = await self.ctx.bot.call(
                "set_msg_emoji_like",
                {"message_id": meta.message_id, "emoji_id": emoji_id},
            )
            ok = isinstance(response, dict) and response.get("status") == "ok"
        except Exception:
            ok = False
        if not ok and fallback_text:
            await self.ctx.bot.send(f"[CQ:reply,id={meta.message_id}]{fallback_text}", meta)

    async def _send_finish_message(self, meta: MsgMeta, text: str, image_file: str) -> None:
        await self.ctx.bot.send(
            text + f"[CQ:image,file=file://{_cq_file(image_file)},id=40000]", meta
        )

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = trim(message.text)
        if not text.startswith("*guess"):
            return
        await self._dispatch(text, meta)

    async def _dispatch(self, text: str, meta: MsgMeta) -> None:
        if text == "*guess_cd":
            await self._handle_guess_cd(meta)
        elif text == "*guess_help" or text == "*guess.help":
            await self.ctx.bot.send(DETAIL_HELP, meta)
        elif text == "*guess_roll":
            await self._handle_guess_roll(meta)
        elif text == "*guess_hint":
            await self._handle_guess_hint(meta)
        elif text == "*guess_check":
            await self._handle_guess_check(meta)
        elif text == "*guess_giveup":
            await self._handle_guess_giveup(meta)
        elif text.startswith("*guess_cd "):
            await self._handle_guess_cd_set(text, meta)
        elif text.startswith("*guess_start"):
            await self._handle_guess_start(text, meta)
        elif text.startswith("*guess"):
            await self._handle_guess_answer(text, meta)
        else:
            await self._react_or_reply(meta, "10068", "?")

    async def _handle_guess_cd(self, meta: MsgMeta) -> None:
        scope_id = self._scope_id(meta)
        cooldown = self._get_assist_cooldown_guess(scope_id)
        if cooldown <= 0:
            await self.ctx.bot.send("当前提示冷却: 0（roll/hint 不受猜测次数限制）", meta)
        else:
            await self.ctx.bot.send(
                f"当前提示冷却: 每猜 {cooldown} 次可使用 1 次 roll/hint（二选一）",
                meta,
            )

    async def _handle_guess_cd_set(self, text: str, meta: MsgMeta) -> None:
        is_admin = False
        try:
            if self.ctx.bot.is_op(meta.user_id):
                is_admin = True
            elif meta.message_type == "group":
                is_admin = await self.ctx.bot.is_group_admin(meta.group_id, meta.user_id)
        except Exception:
            is_admin = False
        if not is_admin:
            await self.ctx.bot.send("只有群管理员或OP可以设置冷却", meta)
            return
        arg = trim(text[len("*guess_cd ") :])
        cooldown = my_string_to_int64(arg)
        if cooldown < 0:
            await self.ctx.bot.send("冷却次数不能小于0", meta)
            return
        scope_id = self._scope_id(meta)
        self.assist_cooldown[scope_id] = cooldown
        self._save_cooldown_config()
        await self.ctx.bot.send(f"已设置本会话提示冷却为: {cooldown}", meta)

    async def _handle_guess_start(self, text: str, meta: MsgMeta) -> None:
        self._load_maps()
        scope_id = self._scope_id(meta)
        state = self.sessions.get(scope_id)
        if state is not None and state.active:
            await self.ctx.bot.send("请先输入*guess_giveup结束目前的题目！", meta)
            return
        crop = self._get_start_crop(text)
        started = await asyncio.to_thread(self._start_game, scope_id, crop)
        if not started:
            await self.ctx.bot.send(
                # Keep the hint stable and copy-pasteable in logs; the new
                # layout stores maps in config/plugins/guessmap/maps.json.
                "题库未就绪，请检查 ./resource/guessmap/images 与 "
                "./config/plugins/guessmap/maps.json",
                meta,
            )
            return
        await self._send_all_hint_images(
            meta,
            self.sessions[scope_id],
            "这个截图是出自哪张图呢？\n输入*guess 你的答案 以回答",
        )

    async def _handle_guess_roll(self, meta: MsgMeta) -> None:
        scope_id = self._scope_id(meta)
        state = self.sessions.get(scope_id)
        if state is None or not state.active:
            return
        cooldown = self._get_assist_cooldown_guess(scope_id)
        if not self._can_use_assist(state, cooldown):
            await self._react_or_reply(meta, "424", "")
            await self.ctx.bot.send(f"[CQ:reply,id={meta.message_id}]才刚提示过啦~再猜一猜！", meta)
            return
        rolled = await asyncio.to_thread(self._roll_hint, state, scope_id, cooldown <= 0)
        if not rolled:
            await self.ctx.bot.send("roll次数已达上限或无法继续roll。", meta)
            return
        if cooldown > 0:
            state.assist_used_count += 1
        await self._send_all_hint_images(
            meta, state, "已重roll同尺寸新位置，以下是当前全部提示图："
        )

    async def _handle_guess_hint(self, meta: MsgMeta) -> None:
        scope_id = self._scope_id(meta)
        state = self.sessions.get(scope_id)
        if state is None or not state.active:
            return
        cooldown = self._get_assist_cooldown_guess(scope_id)
        if not self._can_use_assist(state, cooldown):
            await self._react_or_reply(meta, "424", "")
            await self.ctx.bot.send(f"[CQ:reply,id={meta.message_id}]才刚提示过啦~再猜一猜！", meta)
            return
        expanded = await asyncio.to_thread(self._expand_hint, state, scope_id, cooldown <= 0)
        if not expanded:
            await self.ctx.bot.send("hint次数已达上限或已到边界，无法继续扩大。", meta)
            return
        if cooldown > 0:
            state.assist_used_count += 1
        await self._send_all_hint_images(meta, state, "已扩大提示范围，以下是当前全部提示图：")

    async def _handle_guess_check(self, meta: MsgMeta) -> None:
        self._load_maps()
        image_count = 0
        grouped_counts: dict[str, dict[str, int]] = {}
        for entry in self.maps:
            image_count += len(entry.images)
            collection, hall = parse_collection_and_hall(entry.file_path)
            grouped_counts.setdefault(collection, {})[hall] = (
                grouped_counts.setdefault(collection, {}).get(hall, 0) + 1
            )
        lines = [f"guessmap状态: 可用地图={len(self.maps)}, 可用图片={image_count}"]
        if grouped_counts:
            lines.append("合集大厅统计(仅统计已存在截图的地图):")
            for collection in sorted(grouped_counts):
                halls = grouped_counts[collection]
                collection_total = sum(halls.values())
                lines.append(f"- {collection} ({collection_total})")
                for hall in sorted(halls):
                    lines.append(f"  - {hall}: {halls[hall]}")
        await self.ctx.bot.send("\n".join(lines), meta)

    async def _handle_guess_giveup(self, meta: MsgMeta) -> None:
        scope_id = self._scope_id(meta)
        state = self.sessions.get(scope_id)
        if state is None or not state.active:
            return
        if self._is_cooldown_active(scope_id):
            await self.ctx.bot.send("刚开局，先猜一会再放弃吧。", meta)
            return
        state.active = False
        out = self._reveal_output_path(scope_id)
        built = await asyncio.to_thread(self._build_reveal_image, state, out)
        text = "你放弃了！答案是：" + state.answer + "。"
        if built:
            await self._send_finish_message(meta, text, out)
        else:
            await self.ctx.bot.send(text, meta)
        self._cleanup_generated_images(scope_id)
        self.cooldown.pop(scope_id, None)
        self.sessions.pop(scope_id, None)

    async def _handle_guess_answer(self, text: str, meta: MsgMeta) -> None:
        scope_id = self._scope_id(meta)
        state = self.sessions.get(scope_id)
        if state is None or not state.active:
            await self._react_or_reply(meta, "10068", "?")
            return
        arg = get_guess_arg(text)
        if arg == "":
            await self._react_or_reply(meta, "10068", "?")
            return
        is_first_guess_of_user = meta.user_id not in state.guessed_users
        state.guessed_users.add(meta.user_id)
        state.total_guess_count += 1

        if normalize_answer(arg) not in state.aliases:
            await self._react_or_reply(meta, "424", "答案错误")
            if state.total_guess_count % 8 == 0:
                await self._send_all_hint_images(meta, state, "你的猜测是错误的！你的题目是：")
            return

        state.active = False
        out = self._reveal_output_path(scope_id)
        solved_fast = (time.monotonic() - state.started_at) <= 30.0
        should_alien_react = is_first_guess_of_user or solved_fast
        if should_alien_react:
            await self._react_or_reply(meta, "128125", "外星人啊")
        else:
            await self._react_or_reply(meta, "9989", "")
        built = await asyncio.to_thread(self._build_reveal_image, state, out)
        reply = "你猜对了！答案是：" + state.answer + "。"
        if built:
            await self._send_finish_message(meta, reply, out)
        else:
            await self.ctx.bot.send(reply, meta)
        self._cleanup_generated_images(scope_id)
        self.cooldown.pop(scope_id, None)
        self.sessions.pop(scope_id, None)


PLUGIN = GuessMap

__all__ = [
    "DETAIL_HELP",
    "GuessMap",
    "MapEntry",
    "PLUGIN",
    "PLUGIN_HELP",
    "RevealBox",
    "SessionState",
    "get_center_16_9_region",
    "get_guess_arg",
    "is_nonsense",
    "normalize_answer",
    "parse_collection_and_hall",
    "resolve_start_crop",
]
