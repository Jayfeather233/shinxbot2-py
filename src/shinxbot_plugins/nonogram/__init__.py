"""Nonogram (picross) plugin.

Python port of ``shinxbot2-plugins/functions/nonogram``.  Levels are loaded
from ``config/plugins/nonogram/nonogram.json``; puzzles are rendered with
Pillow; submitted screenshots are classified cell by cell and compared with
the level data.
"""

from __future__ import annotations

import asyncio
import math
import os
import random
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import (
    cq_decode,
    message_array_to_string,
    my_string_to_int64,
    trim,
)

CELL_SIZE = 50
PUZZLE_FONT_SIZE = 20
BACKGROUND_COLOR = (253, 249, 242)  # #fdf9f2
GRID_GRAY = (128, 128, 128)
BLACK = (0, 0, 0)

HELP_MESSAGE = (
    "nonogram游戏，输入 *nonogram [1~3] 开始游戏\n"
    "目前有3个难度，分别为：\n"
    "1：10x10\n"
    "2：15x15\n"
    "3：20x20"
)

PLUGIN_HELP = "nonogram 游戏：输入 *nonogram [1~3] 开始。帮助：*nonogram.help"

_UNSET = object()


def _cq_file(path: str | os.PathLike[str]) -> str:
    return str(Path(path).resolve())


def _unlink(path: str | os.PathLike[str]) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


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


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value != ""
    return bool(value)


# --------------------------------------------------------------------- layout
class PuzzleLayout:
    """Pixel layout of a puzzle image, matching the C++ formulas."""

    __slots__ = (
        "rows",
        "cols",
        "row_header",
        "col_header",
        "width",
        "height",
    )

    def __init__(self, rows: int, cols: int, row_header: int, col_header: int) -> None:
        self.rows = rows
        self.cols = cols
        self.row_header = row_header
        self.col_header = col_header
        self.width = CELL_SIZE * (cols + col_header // CELL_SIZE) + CELL_SIZE
        self.height = CELL_SIZE * (rows + row_header // CELL_SIZE) + CELL_SIZE


def compute_layout(
    row_clues: list[list[int]] | tuple[tuple[int, ...], ...],
    col_clues: list[list[int]] | tuple[tuple[int, ...], ...],
) -> PuzzleLayout:
    rows = len(row_clues)
    cols = len(col_clues)
    max_row_clue_len = max((len(clue) for clue in row_clues), default=0)
    max_col_clue_len = max((len(clue) for clue in col_clues), default=0)
    # C++ adds one before dividing by two; keep the same header sizing.
    header_cols = (max_row_clue_len + 1) // 2 + 1
    header_rows = (max_col_clue_len + 1) // 2 + 1
    return PuzzleLayout(
        rows=rows,
        cols=cols,
        row_header=CELL_SIZE * header_rows,
        col_header=CELL_SIZE * header_cols,
    )


# ----------------------------------------------------------------------- fonts
def _font_candidates() -> Iterator[Path]:
    windows_dir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if windows_dir:
        fonts = Path(windows_dir) / "Fonts"
        for name in (
            "msyh.ttc",
            "msyh.ttf",
            "simhei.ttf",
            "simsun.ttc",
            "arial.ttf",
            "segoeui.ttf",
            "calibri.ttf",
            "tahoma.ttf",
        ):
            yield fonts / name
    local_fonts = Path.home() / "AppData" / "Local" / "Microsoft" / "Windows" / "Fonts"
    for name in ("msyh.ttc", "arial.ttf", "segoeui.ttf"):
        yield local_fonts / name

    linux_paths = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttf",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/local/share/fonts/DejaVuSans.ttf",
    )
    for item in linux_paths:
        yield Path(item)

    for item in (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/Library/Fonts/Arial.ttf",
    ):
        yield Path(item)

    # Last resort: scan common font directories for any usable sans font.
    for root in (
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        Path.home() / ".fonts",
        Path.home() / ".local" / "share" / "fonts",
    ):
        directory = Path(root)
        try:
            if not directory.is_dir():
                continue
            matches = sorted(directory.rglob("*.ttf")) + sorted(directory.rglob("*.ttc"))
        except OSError:
            continue
        yield from matches


def _try_font(path: str | os.PathLike[str], size: int) -> Any | None:
    try:
        return ImageFont.truetype(str(path), size)
    except Exception:
        return None


def _fc_match_font() -> str | None:
    executable = shutil.which("fc-match")
    if not executable:
        return None
    try:
        completed = subprocess.run(
            [executable, "--format=%{file}", "sans"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    output = completed.stdout.strip()
    if not output:
        return None
    candidate = output.splitlines()[0].strip()
    return candidate if candidate and Path(candidate).is_file() else None


def discover_font_path() -> str | None:
    """Find a usable TTF/TTC font on Windows, Linux/Debian or macOS."""

    found = _fc_match_font()
    if found and _try_font(found, PUZZLE_FONT_SIZE) is not None:
        return found
    seen: set[str] = set()
    for candidate in _font_candidates():
        text = str(candidate)
        if text in seen:
            continue
        seen.add(text)
        try:
            if not candidate.is_file():
                continue
        except OSError:
            continue
        if _try_font(text, PUZZLE_FONT_SIZE) is not None:
            return text
    return None


def load_font(size: int = PUZZLE_FONT_SIZE, font_path: str | None = None) -> Any:
    if font_path:
        font = _try_font(font_path, size)
        if font is not None:
            return font
    discovered = discover_font_path()
    if discovered:
        font = _try_font(discovered, size)
        if font is not None:
            return font
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow without sized default font
        return ImageFont.load_default()


def _draw_centered(
    draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], text: str, font: Any
) -> None:
    x, y, width, height = box
    try:
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    except Exception:
        left = top = right = bottom = 0
    text_width = right - left
    text_height = bottom - top
    draw.text(
        (
            x + (width - text_width) / 2.0 - left,
            y + (height - text_height) / 2.0 - top,
        ),
        text,
        fill=BLACK,
        font=font,
    )


def render_puzzle(
    row_clues: list[list[int]] | tuple[tuple[int, ...], ...],
    col_clues: list[list[int]] | tuple[tuple[int, ...], ...],
    font: Any | None = None,
) -> Image.Image:
    """Render the empty puzzle grid with clue numbers (Pillow)."""

    layout = compute_layout(row_clues, col_clues)
    image = Image.new("RGB", (layout.width, layout.height), BACKGROUND_COLOR)
    draw = ImageDraw.Draw(image)
    if font is None:
        font = load_font(PUZZLE_FONT_SIZE)

    row_header = layout.row_header
    col_header = layout.col_header
    for row_index, clues in enumerate(row_clues):
        count = len(clues)
        for slot in range(count):
            number = str(clues[count - 1 - slot])
            box = (
                col_header - 25 * (slot + 1),
                row_header + CELL_SIZE * row_index,
                25,
                CELL_SIZE,
            )
            _draw_centered(draw, box, number, font)
    for col_index, clues in enumerate(col_clues):
        count = len(clues)
        for slot in range(count):
            number = str(clues[count - 1 - slot])
            box = (
                col_header + CELL_SIZE * col_index,
                row_header - 25 * (slot + 1),
                CELL_SIZE,
                25,
            )
            _draw_centered(draw, box, number, font)

    # Thin inner grid lines.
    for row_index in range(layout.rows + 1):
        y = row_header + CELL_SIZE * row_index
        draw.line(
            [(col_header, y), (layout.width - CELL_SIZE, y)],
            fill=GRID_GRAY,
            width=2,
        )
    for col_index in range(layout.cols + 1):
        x = col_header + CELL_SIZE * col_index
        draw.line(
            [(x, row_header), (x, layout.height - CELL_SIZE)],
            fill=GRID_GRAY,
            width=2,
        )
    # Bold black lines every five cells.
    for row_index in range(0, layout.rows + 1, 5):
        y = row_header + CELL_SIZE * row_index
        draw.line(
            [(col_header, y), (layout.width - CELL_SIZE, y)],
            fill=BLACK,
            width=2,
        )
    for col_index in range(0, layout.cols + 1, 5):
        x = col_header + CELL_SIZE * col_index
        draw.line(
            [(x, row_header), (x, layout.height - CELL_SIZE)],
            fill=BLACK,
            width=2,
        )
    return image


# ---------------------------------------------------------------- image checks
def _is_painted_pixel(pixel: tuple[int, ...]) -> bool:
    return pixel[0] < 128 or pixel[1] < 128 or pixel[2] < 128


def check_cell(image: Image.Image, width: int, height: int, offx: int, offy: int) -> float:
    """Return the painted ratio of one cell (open flood fill + enclosed marks)."""

    cell = image.crop((offx, offy, offx + width, offy + height))
    if cell.size != (width, height):
        return 0.0
    pixels = cell.load()
    dark = bytearray(width * height)
    for x in range(width):
        column = x * height
        for y in range(height):
            if _is_painted_pixel(pixels[x, y]):
                dark[column + y] = 1

    outer = bytearray(width * height)
    stack: list[int] = []

    def push(x: int, y: int) -> None:
        if x < 0 or y < 0 or x >= width or y >= height:
            return
        index = x * height + y
        if dark[index] and not outer[index]:
            outer[index] = 1
            stack.append(index)

    for y in range(width):
        push(0, y)
        push(width - 1, y)
    for x in range(height):
        push(x, 0)
        push(x, height - 1)
    while stack:
        index = stack.pop()
        x, y = divmod(index, height)
        push(x - 1, y)
        push(x + 1, y)
        push(x, y - 1)
        push(x, y + 1)

    count = 0
    width_padding = width // 5
    height_padding = height // 5
    for x in range(width_padding, width - width_padding):
        column = x * height
        for y in range(height_padding, height - height_padding):
            index = column + y
            if dark[index]:
                count += 1 if outer[index] else 2
    area = (width - 2 * width_padding) * (height - 2 * height_padding)
    return count / float(area) if area > 0 else 0.0


def find_threshold(values: list[list[float]]) -> float:
    """Two-means threshold as in the C++ plugin (capped input, fallback 0.07)."""

    collected: list[float] = []
    for row in values:
        for value in row:
            if value >= 0.01:
                collected.append(0.5 if value >= 0.5 else value)
    if len(collected) < 2:
        return 0.0
    collected.sort()
    center1 = collected[0]
    center2 = collected[-1]
    for _ in range(20):
        sum1 = 0.0
        sum2 = 0.0
        count1 = 0
        count2 = 0
        for value in collected:
            if abs(value - center1) < abs(value - center2):
                sum1 += value
                count1 += 1
            else:
                sum2 += value
                count2 += 1
        if count1:
            center1 = sum1 / count1
        if count2:
            center2 = sum2 / count2
    if center1 > center2:
        center1, center2 = center2, center1
    gap = center2 - center1
    mean = sum(collected) / len(collected)
    sse_all = sum((value - mean) ** 2 for value in collected)
    sse1 = 0.0
    sse2 = 0.0
    count1 = 0
    count2 = 0
    for value in collected:
        if abs(value - center1) < abs(value - center2):
            sse1 += (value - center1) ** 2
            count1 += 1
        else:
            sse2 += (value - center2) ** 2
            count2 += 1
    sse_within = sse1 + sse2
    if center1 > 0.2 or gap < 0.3 or (sse_all > 0 and sse_within / sse_all > 0.9):
        return 0.07
    sigma1 = math.sqrt(sse1 / count1) if count1 else 0.0
    sigma2 = math.sqrt(sse2 / count2) if count2 else 0.0
    denominator = sigma1 + sigma2
    if denominator <= 0.0:
        return 0.07
    return max(0.07, (center1 * sigma2 + center2 * sigma1) / denominator)


# --------------------------------------------------------------------- levels
class NonogramLevel:
    def __init__(self, data: list[list[bool]], pic: str) -> None:
        self.data = [list(row) for row in data]
        self.pic = pic
        rows = len(self.data)
        cols = len(self.data[0]) if rows else 0
        row_clues: list[list[int]] = []
        for i in range(rows):
            clues: list[int] = []
            count = 0
            for j in range(cols):
                if self.data[i][j]:
                    count += 1
                else:
                    if count > 0:
                        clues.append(count)
                        count = 0
            if count > 0:
                clues.append(count)
            row_clues.append(clues)
        col_clues: list[list[int]] = []
        for j in range(cols):
            clues = []
            count = 0
            for i in range(rows):
                if self.data[i][j]:
                    count += 1
                else:
                    if count > 0:
                        clues.append(count)
                        count = 0
            if count > 0:
                clues.append(count)
            col_clues.append(clues)
        self.row_clues = row_clues
        self.col_clues = col_clues

    def get_row_clues(self) -> list[list[int]]:
        return self.row_clues

    def get_col_clues(self) -> list[list[int]]:
        return self.col_clues

    def get_data(self) -> list[list[bool]]:
        return self.data

    def get_pic(self) -> str:
        return self.pic


class Nonogram(Plugin):
    name = "nonogram"
    version = "1.0.0"
    description = "nonogram 游戏：输入 *nonogram [1~3] 开始。"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self.levels: list[NonogramLevel] = []
        self.user_current_levels: dict[int, NonogramLevel] = {}
        self.group_current_levels: dict[int, NonogramLevel] = {}
        # Optional ``random.Random`` instance for deterministic tests.
        self.rng: random.Random | None = None
        self.nonogram_dir = self.ctx.resource_root / "nonogram"
        self.answer_dir = self.nonogram_dir / "answer"
        self._font_path: Any = _UNSET
        self._font: Any | None = None
        self._font_cache: dict[int, Any] = {}

    # -------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        for directory in (self.nonogram_dir, self.answer_dir):
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self.ctx.logger.warning(
                    f"nonogram: cannot create resource directory {directory}: {exc}"
                )
        self.levels = self._load_levels()
        self.user_current_levels.clear()
        self.group_current_levels.clear()
        self.ctx.backup_add(self.answer_dir, rele_path="resource/nonogram/answer/")

    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        return PLUGIN_HELP

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        self._reload()
        return True

    def _reload(self) -> None:
        self.user_current_levels.clear()
        self.group_current_levels.clear()
        self.levels = self._load_levels()

    def _load_levels(self) -> list[NonogramLevel]:
        try:
            raw = self.ctx.load_config([], "nonogram.json")
        except Exception as exc:
            self.ctx.logger.warning(f"Failed to load nonogram levels: {exc}")
            return []
        if not isinstance(raw, list):
            self.ctx.logger.warning("Failed to load nonogram levels: expected a JSON array")
            return []
        levels: list[NonogramLevel] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            raw_rows = entry.get("data")
            if not isinstance(raw_rows, list) or not raw_rows:
                continue
            data: list[list[bool]] = []
            width: int | None = None
            valid = True
            for raw_row in raw_rows:
                if not isinstance(raw_row, (list, tuple)) or not raw_row:
                    valid = False
                    break
                if width is None:
                    width = len(raw_row)
                elif len(raw_row) != width:
                    valid = False
                    break
                data.append([_as_bool(cell) for cell in raw_row])
            if not valid or not data or not data[0]:
                continue
            raw_pic = entry.get("pic", "")
            if isinstance(raw_pic, str):
                pic = raw_pic
            elif raw_pic is None:
                pic = ""
            else:
                pic = str(raw_pic)
            try:
                levels.append(NonogramLevel(data, pic))
            except Exception:
                continue
        return levels

    # ------------------------------------------------------------------ random
    def _randrange(self, count: int) -> int:
        if count <= 0:
            return 0
        if self.rng is not None:
            return self.rng.randint(0, count - 1)
        return random.randint(0, count - 1)

    # ------------------------------------------------------------------- fonts
    def _get_font(self) -> Any:
        if self._font is None:
            if self._font_path is _UNSET:
                self._font_path = discover_font_path()
            font = load_font(PUZZLE_FONT_SIZE, self._font_path)
            self._font_cache[PUZZLE_FONT_SIZE] = font
            self._font = font
        return self._font

    # ----------------------------------------------------------------- puzzles
    def _write_puzzle_image(self, level: NonogramLevel, path: str) -> None:
        font = self._get_font()
        image = render_puzzle(level.row_clues, level.col_clues, font=font)
        save_png_atomic(image, path)

    async def _send_puzzle(self, level: NonogramLevel, meta: MsgMeta) -> bool:
        puzzle_id = str(uuid.uuid4())
        puzzle_path = self.nonogram_dir / f"{puzzle_id}.png"
        try:
            try:
                await asyncio.to_thread(self._write_puzzle_image, level, str(puzzle_path))
            except Exception as exc:
                self.ctx.logger.warning(f"Failed to generate nonogram puzzle image: {exc}")
                return False
            await self.ctx.bot.send(
                f"[CQ:image,file=file://{_cq_file(puzzle_path)},id=40000]", meta
            )
            return True
        finally:
            _unlink(puzzle_path)

    # ---------------------------------------------------------- image analysis
    @staticmethod
    def _extract_user_data(filename: str, level: NonogramLevel) -> tuple[list[list[float]], bool]:
        rows = len(level.row_clues)
        cols = len(level.col_clues)
        zero_data = [[0.0] * cols for _ in range(rows)]
        try:
            with Image.open(filename) as image:
                image.load()
                rgb = image.convert("RGB")
        except Exception:
            return zero_data, False
        layout = compute_layout(level.row_clues, level.col_clues)
        if layout.width <= 0 or layout.height <= 0:
            return zero_data, False
        try:
            resized = rgb.resize((layout.width, layout.height), Image.Resampling.LANCZOS)
        except Exception:
            return zero_data, False
        user_data: list[list[float]] = []
        for i in range(rows):
            row: list[float] = []
            offy = layout.row_header + CELL_SIZE * i
            for j in range(cols):
                offx = layout.col_header + CELL_SIZE * j
                row.append(check_cell(resized, CELL_SIZE, CELL_SIZE, offx, offy))
            user_data.append(row)
        return user_data, True

    async def _get_user_data(
        self, filename: str, level: NonogramLevel, meta: MsgMeta
    ) -> list[list[float]]:
        data, readable = await asyncio.to_thread(self._extract_user_data, filename, level)
        if not readable:
            self.ctx.logger.warning(f"Failed to read submitted image: {filename}")
            await self.ctx.bot.send("无法读取提交的图片，请检查图片是否有效", meta)
        return data

    async def _check_game(self, filename: str, level: NonogramLevel, meta: MsgMeta) -> bool:
        user_data = await self._get_user_data(filename, level, meta)
        threshold = find_threshold(user_data)
        self.ctx.logger.info(f"Calculated threshold for user {meta.user_id}: {threshold}")
        rows = len(level.row_clues)
        cols = len(level.col_clues)
        for i in range(rows):
            for j in range(cols):
                if (user_data[i][j] > threshold) != level.data[i][j]:
                    return False
        return True

    # --------------------------------------------------------------- messaging
    @staticmethod
    def _parse_image_url(message: str) -> str:
        if "[CQ:image" not in message:
            return ""
        url_pos = message.find(",url=")
        if url_pos == -1:
            return ""
        url_end_pos = message.find("]", url_pos)
        if url_end_pos == -1:
            return ""
        return message[url_pos + 5 : url_end_pos]

    async def _process_command(self, message: str, meta: MsgMeta) -> None:
        if message == "*nonogram.help":
            await self.ctx.bot.send(HELP_MESSAGE, meta)
            return
        if message == "*nonogram.reload":
            if not self.ctx.bot.is_op(meta.user_id):
                return
            self._reload()
            await self.ctx.bot.send("关卡已重新加载", meta)
            return
        if message == "*nonogram.quit":
            if meta.message_type == "group":
                self.group_current_levels.pop(meta.group_id, None)
            elif meta.message_type == "private":
                self.user_current_levels.pop(meta.user_id, None)
            await self.ctx.bot.send("游戏已退出", meta)
            return
        if not message.startswith("*nonogram"):
            return
        index_str = trim(message[9:])
        if index_str == "":
            index = self._randrange(len(self.levels))
        else:
            index = my_string_to_int64(index_str) - 1
        if index < 0 or index >= len(self.levels):
            await self.ctx.bot.send("无效的关卡索引", meta)
            return
        if not self.levels:
            await self.ctx.bot.send("当前没有可用的关卡", meta)
            return
        level = self.levels[index]
        if meta.message_type == "group":
            existing = self.group_current_levels.get(meta.group_id)
            if existing is not None:
                await self._send_puzzle(existing, meta)
                await self.ctx.bot.send(
                    "本群已经有一个正在进行的nonogram游戏了，请完成它或者等待它结束后再开始新的游戏",
                    meta,
                )
            else:
                self.group_current_levels[meta.group_id] = level
                await self._send_puzzle(level, meta)
                await self.ctx.bot.send("@bot并回复图片以提交答案", meta)
        elif meta.message_type == "private":
            existing = self.user_current_levels.get(meta.user_id)
            if existing is not None:
                await self._send_puzzle(existing, meta)
                await self.ctx.bot.send(
                    "你已经有一个正在进行的nonogram游戏了，请完成它或者等待它结束后再开始新的游戏",
                    meta,
                )
            else:
                self.user_current_levels[meta.user_id] = level
                await self._send_puzzle(level, meta)
                await self.ctx.bot.send("@bot并回复图片以提交答案", meta)

    async def _process_submission(self, message: str, meta: MsgMeta) -> None:
        bot_qq = self.ctx.bot.qq
        if "[CQ:at" not in message or f"qq={bot_qq}" not in message:
            return
        image_url = ""
        if "[CQ:reply" in message:
            pos = message.find("[CQ:reply,id=")
            if pos == -1:
                self.ctx.logger.warning("Failed to parse reply message id")
                return
            end_pos = message.find("]", pos)
            if end_pos == -1:
                self.ctx.logger.warning("Failed to parse reply message id")
                return
            reply_id_str = message[pos + 13 : end_pos]
            reply_id = my_string_to_int64(reply_id_str)
            try:
                response = await self.ctx.bot.call("get_msg", {"message_id": reply_id})
            except Exception as exc:
                self.ctx.logger.warning(f"Failed to get replied message: {exc}")
                response = None
            if isinstance(response, dict):
                data = response.get("data")
                if isinstance(data, dict) and "message" in data:
                    reply_message = message_array_to_string(data.get("message"))
                    image_url = self._parse_image_url(reply_message)
        else:
            image_url = self._parse_image_url(message)
        if not image_url:
            self.ctx.logger.warning("No image found in the message")
            return

        puzzle_id = str(uuid.uuid4())
        filename = str(self.nonogram_dir / f"{puzzle_id}.png")
        try:
            try:
                self.nonogram_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            await self.ctx.http.download(cq_decode(image_url), filename)
        except Exception:
            self.ctx.logger.warning("Failed to download image: " + image_url)
            await self.ctx.bot.send("无法下载图片，请检查图片链接是否有效", meta)
            return

        try:
            level: NonogramLevel | None = None
            if meta.message_type == "group":
                level = self.group_current_levels.get(meta.group_id)
            elif meta.message_type == "private":
                level = self.user_current_levels.get(meta.user_id)
            if level is None:
                return
            if "test" in message:
                user_data = await self._get_user_data(filename, level, meta)
                lines = "".join(
                    "".join(f"{value:.2f} " for value in row) + "\n" for row in user_data
                )
                await self.ctx.bot.send("用户数据：\n" + lines, meta)
                return
            result = await self._check_game(filename, level, meta)
            if result:
                answer_path = (
                    self.ctx.root / "resource" / "nonogram" / "answer" / level.pic
                ).resolve()
                await self.ctx.bot.send(
                    f"恭喜你，答案正确！\n[CQ:image,file=file://{answer_path},id=40000]",
                    meta,
                )
                if meta.message_type == "group":
                    self.group_current_levels.pop(meta.group_id, None)
                elif meta.message_type == "private":
                    self.user_current_levels.pop(meta.user_id, None)
            else:
                await self.ctx.bot.send("答案不正确，请继续努力！", meta)
        finally:
            _unlink(filename)

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text
        if text.startswith("*nonogram"):
            await self._process_command(text, meta)
            return
        active = False
        if meta.message_type == "group":
            active = meta.group_id in self.group_current_levels
        elif meta.message_type == "private":
            active = meta.user_id in self.user_current_levels
        if not active:
            return
        await self._process_submission(text, meta)


PLUGIN = Nonogram

__all__ = [
    "HELP_MESSAGE",
    "Nonogram",
    "NonogramLevel",
    "PLUGIN",
    "PLUGIN_HELP",
    "PuzzleLayout",
    "check_cell",
    "compute_layout",
    "discover_font_path",
    "find_threshold",
    "load_font",
    "render_puzzle",
]
