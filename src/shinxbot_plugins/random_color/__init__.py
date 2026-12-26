"""Default ``random_color`` function plugin: render a 256x256 colour card."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import trim

__all__ = [
    "PLUGIN",
    "INVALID_COLOR_TEXT",
    "RandomColor",
    "color_hex",
    "parse_requested_color",
    "render_color_card",
]

INVALID_COLOR_TEXT = "颜色格式无效，请使用 #RRGGBB"
_CARD_SIZE = 256
_HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}$")


def color_hex(color: int) -> str:
    """Return ``#RRGGBB`` for a 24-bit colour, like the C++ ``get_code``."""

    return f"#{color & 0xFFFFFF:06X}"


def parse_requested_color(message: str) -> tuple[int | None, str | None]:
    """Parse ``来点色图[#RRGGBB]``.

    Returns ``(color, error)``.  ``(None, None)`` means "pick a random
    colour"; a non-``None`` error is a user-facing validation message.
    """

    rest = trim(message[4:]) if message.startswith("来点色图") else ""
    if not rest.startswith("#"):
        return None, None
    digits = rest[1:7]
    if len(digits) != 6 or _HEX_RE.match(digits) is None:
        return None, INVALID_COLOR_TEXT
    return int(digits, 16), None


def _random_color_int() -> int:
    return secrets.randbelow(1 << 24)


def _font_candidates() -> list[str]:
    candidates: list[str] = []
    env_font = os.environ.get("SHINXBOT_FONT") or os.environ.get("SHINXBOT_FONT_PATH")
    if env_font:
        candidates.append(env_font)
    # Bare names let Pillow/FreeType and fontconfig search their own paths.
    candidates.extend(
        [
            "arial.ttf",
            "DejaVuSans.ttf",
            "LiberationSans-Regular.ttf",
            "segoeui.ttf",
            "Helvetica.ttc",
        ]
    )
    windir = os.environ.get("WINDIR") or "C:/Windows"
    candidates.extend(
        [
            str(Path(windir) / "Fonts" / "arial.ttf"),
            str(Path(windir) / "Fonts" / "segoeui.ttf"),
            str(Path(windir) / "Fonts" / "calibri.ttf"),
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
            "/usr/share/fonts/TTF/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
        ]
    )
    return candidates


def _load_font(size: int = 32) -> Any:
    for candidate in _font_candidates():
        path = Path(candidate)
        if path.is_absolute() and not path.is_file():
            continue
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()
    except OSError:
        return ImageFont.load_default()


def _card_is_valid(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            return image.format == "PNG" and image.size == (_CARD_SIZE, _CARD_SIZE)
    except Exception:
        return False


def render_color_card(color: int, destination: str | Path) -> Path:
    """Render (and atomically save) the colour card for ``color``."""

    target = Path(destination)
    red, green, blue = (color >> 16) & 0xFF, (color >> 8) & 0xFF, color & 0xFF
    text = color_hex(color)
    image = Image.new("RGB", (_CARD_SIZE, _CARD_SIZE), (red, green, blue))
    draw = ImageDraw.Draw(image)
    font = _load_font(32)
    # Bright backgrounds get black text, dark backgrounds get white text (the
    # original threshold is (r + g + b) / 255 >= 1.5).
    fill = (0, 0, 0) if red + green + blue >= 383 else (255, 255, 255)
    bbox = draw.textbbox((0, 0), text, font=font)
    x = (_CARD_SIZE - (bbox[0] + bbox[2])) / 2.0
    y = (_CARD_SIZE - (bbox[1] + bbox[3])) / 2.0
    draw.text((x, y), text, font=font, fill=fill)

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        image.save(temporary, format="PNG")
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return target


def ensure_color_card(color: int, destination: str | Path) -> Path:
    """Reuse a valid cached card, otherwise render and cache it."""

    target = Path(destination)
    if not _card_is_valid(target):
        render_color_card(color, target)
    return target


class RandomColor(Plugin):
    name = "random_color"
    version = "1.0.0"
    description = "来点色图：生成随机或指定的颜色图片"
    kind = "function"

    @property
    def cache_dir(self) -> Path:
        return self.ctx.resource_root / "r_color"

    async def setup(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def check(self, message: str, meta: MsgMeta | None = None) -> bool:
        return message.startswith("来点色图")

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text or ""
        if not self.check(text):
            return
        try:
            await self.ctx.bot.call("mark_msg_as_read", {"message_id": meta.message_id})
        except Exception as exc:
            self.ctx.logger.warning(f"r_color: mark_msg_as_read failed: {exc}")

        color, error = parse_requested_color(text)
        if error is not None:
            await self.ctx.bot.send(error, meta)
            return
        if color is None:
            color = _random_color_int() & 0xFFFFFF

        name = color_hex(color)
        target = self.cache_dir / f"{name[1:]}.png"
        try:
            await asyncio.to_thread(ensure_color_card, color, target)
        except Exception as exc:
            self.ctx.logger.error(f"r_color: failed to render {name}: {exc}")
            await self.ctx.bot.send("颜色图片生成失败，请稍后重试", meta)
            return

        await self.ctx.bot.send(f"[CQ:image,file=file://{target.resolve()},id=40000]", meta)
        self.ctx.logger.info(f"r_color at group {meta.group_id} by {meta.user_id}")

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return "来点色图：来点色图+#color_hex_code"


PLUGIN = RandomColor
