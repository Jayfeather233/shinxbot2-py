"""Default ``img_fun`` function plugin: mirror / rotate / kaleidoscope images."""

from __future__ import annotations

import asyncio
import math
import os
import random
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageOps

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import cq_decode, my_string_to_int64, my_string_to_uint64, trim

__all__ = [
    "PLUGIN",
    "HELP_MESSAGE",
    "MIRROR",
    "ROTATE",
    "KALEIDO",
    "ImgFun",
    "Operation",
    "parse_command",
    "mirror_image",
    "build_random_canvas",
    "kaleidoscope_symmetry",
    "make_rotation_frames",
    "process_image_file",
]

MIRROR = 0
ROTATE = 1
KALEIDO = 2

HELP_MESSAGE = (
    "图片处理。\n"
    "对称 axis=[0|1] order=[0|1] @或图片。\n"
    "\t axis， order为可选，axis指定x/y轴，order指定翻转哪边\n"
    "旋转 fps=[24] order=[0|1] @或图片。\n"
    "万花筒 num=[3~12] @或图片。"
)

_MAX_WORK_PIXELS = 1_000_000
_MAX_CANVAS_SIDE = 1024
_ERROR_TEXT = "图片处理失败，请稍后重试"


@dataclass(frozen=True)
class Operation:
    """Parsed image operation, mirroring ``img_fun_type``."""

    kind: str
    axis: int = 1
    order: int = 0
    fps: int = 24
    num: int = 8


def _flag_value(token: str, key: str) -> int | None:
    if not token.startswith(key):
        return None
    body = token[len(key) :]
    if not body:
        return None
    return 1 if body[0] == "1" else 0


def parse_command(text: str) -> tuple[Operation, str] | None:
    """Parse ``对称`` / ``旋转`` / ``万花筒`` arguments like the C++ plugin."""

    if text.startswith("对称"):
        axis, order = 1, 0
        payload: list[str] = []
        for token in text[2:].split():
            value = _flag_value(token, "axis=")
            if value is not None:
                axis = value
                continue
            value = _flag_value(token, "order=")
            if value is not None:
                order = value
                continue
            payload.append(token)
        return Operation("mirror", axis=axis, order=order), " ".join(payload)

    if text.startswith("旋转"):
        fps, order = 24, 0
        payload = []
        for token in text[2:].split():
            if token.startswith("fps=") and len(token) > 4:
                value = int(my_string_to_int64(token[4:]))
                fps = max(0, min(50, value))
                continue
            value = _flag_value(token, "order=")
            if value is not None:
                order = value
                continue
            payload.append(token)
        return Operation("rotate", fps=fps, order=order), " ".join(payload)

    if text.startswith("万花筒"):
        num = 8
        payload = []
        for token in text[3:].split():
            if token.startswith("num=") and len(token) > 4:
                value = int(my_string_to_int64(token[4:]))
                num = max(3, min(12, value))
                continue
            payload.append(token)
        return Operation("kaleido", num=num), " ".join(payload)

    return None


def _circle_mask(size: int) -> Image.Image:
    scale = 4
    big = max(1, size * scale)
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, big - 1, big - 1), fill=255)
    if big != size:
        mask = mask.resize((size, size), Image.Resampling.LANCZOS)
    return mask


def mirror_image(image: Image.Image, axis: int = 1, order: int = 0) -> Image.Image:
    """Mirror a frame around its vertical (``axis=0``) or horizontal (``axis=1``) centre.

    ``order=0`` keeps the top/left half and reflects it onto the other side;
    ``order=1`` keeps the bottom/right half instead.  This matches the
    ImageMagick helper used by the C++ plugin for both even and odd sizes.
    """

    img = image.convert("RGBA")
    width, height = img.size
    out = img.copy()
    if axis == 0:
        half = height // 2
        if order == 0:
            region = img.crop((0, 0, width, height - half))
            out.paste(ImageOps.flip(region), (0, half))
        else:
            region = img.crop((0, half, width, height))
            reflected = ImageOps.flip(region).crop((0, 0, width, half))
            out.paste(reflected, (0, 0))
    elif axis == 1:
        half = width // 2
        if order == 0:
            region = img.crop((0, 0, width - half, height))
            out.paste(ImageOps.mirror(region), (half, 0))
        else:
            region = img.crop((half, 0, width, height))
            reflected = ImageOps.mirror(region).crop((0, 0, half, height))
            out.paste(reflected, (0, 0))
    else:
        raise ValueError(f"invalid mirror axis: {axis}")
    return out


def _prepare_square(frame: Image.Image) -> Image.Image:
    frame = frame.convert("RGBA")
    width, height = frame.size
    if width < 1 or height < 1:
        return frame
    if width * height > _MAX_WORK_PIXELS:
        scale = math.sqrt(_MAX_WORK_PIXELS / float(width * height))
        width = max(1, int(width * scale))
        height = max(1, int(height * scale))
        frame = frame.resize((width, height), Image.Resampling.LANCZOS)
    side = min(width, height)
    left = (width - side) // 2
    top = (height - side) // 2
    return frame.crop((left, top, left + side, top + side))


def _rotate_square(frame: Image.Image, angle: float, side: int, mask: Image.Image) -> Image.Image:
    if angle:
        rotated = frame.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    else:
        rotated = frame.copy()
    rw, rh = rotated.size
    left = (rw - side) // 2
    top = (rh - side) // 2
    rotated = rotated.crop((left, top, left + side, top + side))
    alpha = ImageChops.multiply(rotated.getchannel("A"), mask)
    rotated.putalpha(alpha)
    return rotated


def make_rotation_frames(
    frames: list[Image.Image],
    durations: list[int],
    fps: int,
    clockwise: bool,
) -> tuple[list[Image.Image], list[int]]:
    """Return ``(frames, durations_ms)`` for a rotating GIF."""

    if not frames:
        raise ValueError("no frames to rotate")
    fps = max(1, min(50, int(fps)))
    bases = [_prepare_square(frame) for frame in frames]
    side = bases[0].size[0]
    mask = _circle_mask(side)
    animated = len(bases) > 1

    orig_delays: list[int] = []
    if animated:
        for index in range(len(bases)):
            raw = durations[index] if index < len(durations) else 100
            orig_delays.append(max(1, int(round(max(0, raw) / 10.0))))
        total_delay = sum(orig_delays)
        delay_cs = max(1, int(round(total_delay / float(fps))))
    else:
        delay_cs = max(1, 100 // fps)

    output: list[Image.Image] = []
    out_durations: list[int] = []
    source_index = 0
    fraction = 0.001
    for frame_index in range(fps):
        if animated:
            guard = 0
            while fraction >= orig_delays[source_index] and guard < len(bases) * 4:
                fraction -= orig_delays[source_index]
                source_index = (source_index + 1) % len(bases)
                guard += 1
            base = bases[source_index]
            fraction += delay_cs
        else:
            base = bases[0]
        # ImageMagick's positive angle is clockwise; Pillow's is counter-clockwise.
        degrees = 360.0 * frame_index / fps
        pillow_angle = -degrees if clockwise else degrees
        output.append(_rotate_square(base, pillow_angle, side, mask))
        out_durations.append(delay_cs * 10)
    return output, out_durations


def _composite(canvas: Image.Image, image: Image.Image, x: int, y: int) -> None:
    cw, ch = canvas.size
    iw, ih = image.size
    left = max(0, -x)
    top = max(0, -y)
    right = min(iw, cw - x)
    bottom = min(ih, ch - y)
    if right <= left or bottom <= top:
        return
    if left != 0 or top != 0 or right != iw or bottom != ih:
        image = image.crop((left, top, right, bottom))
    canvas.alpha_composite(image, (max(0, x), max(0, y)))


def build_random_canvas(
    frames: list[Image.Image],
    rng: random.Random,
    *,
    cover_rate: float = 0.98,
    scale_factor: float = 4.0,
    max_canvas_side: int = _MAX_CANVAS_SIDE,
    max_pixels: int = _MAX_WORK_PIXELS,
) -> list[Image.Image]:
    """Tile the source and scatter random transformed copies on it."""

    if not frames:
        return []
    sources = [frame.convert("RGBA") for frame in frames]
    width, height = sources[0].size
    if width < 1 or height < 1:
        raise ValueError("empty image")
    resize_d = math.sqrt(width * height * len(sources) / float(max_pixels))
    if resize_d > 1.0:
        scale = 1.0 / resize_d
        width = max(1, int(width * scale))
        height = max(1, int(height * scale))
        sources = [frame.resize((width, height), Image.Resampling.LANCZOS) for frame in sources]
    max_source_side = max(1, int(max_canvas_side / scale_factor))
    if max(width, height) > max_source_side:
        scale = max_source_side / float(max(width, height))
        width = max(1, int(width * scale))
        height = max(1, int(height * scale))
        sources = [frame.resize((width, height), Image.Resampling.LANCZOS) for frame in sources]

    canvas_side = max(1, int(max(width, height) * scale_factor))
    scale_fact = canvas_side * canvas_side / 2.0 / float(width * height)
    if scale_fact <= 1.0:
        tiles = 1
    else:
        tiles = int(math.log(1.0 - cover_rate) / math.log(1.0 - 1.0 / scale_fact))
        tiles = max(1, min(60, tiles))

    transforms: list[tuple[float, float, bool, bool, int, int]] = []
    for _ in range(tiles):
        angle = rng.uniform(0.0, 360.0)
        scale = rng.uniform(0.8, 1.2)
        flip_x = bool(rng.getrandbits(1))
        flip_y = bool(rng.getrandbits(1))
        x = rng.randrange(-width, canvas_side)
        y = rng.randrange(-height + (canvas_side >> 1), canvas_side)
        transforms.append((angle, scale, flip_x, flip_y, x, y))

    output: list[Image.Image] = []
    for source in sources:
        canvas = Image.new("RGBA", (canvas_side, canvas_side), (0, 0, 0, 0))
        for tile_x in range(0, canvas_side, width):
            for tile_y in range(0, canvas_side, height):
                _composite(canvas, source, tile_x, tile_y)
        for angle, scale, flip_x, flip_y, x, y in transforms:
            image = source
            if flip_x:
                image = ImageOps.mirror(image)
            if flip_y:
                image = ImageOps.flip(image)
            new_size = (
                max(1, int(width * scale)),
                max(1, int(height * scale)),
            )
            image = image.resize(new_size, Image.Resampling.LANCZOS)
            image = image.rotate(-angle, resample=Image.Resampling.BICUBIC, expand=True)
            _composite(canvas, image, x, y)
        output.append(canvas)
    return output


def kaleidoscope_symmetry(canvas: Image.Image, sectors: int = 8) -> Image.Image:
    """Port of ``kaleidoscopeSectorSymmetry`` using a sector mask."""

    sectors = max(3, int(sectors))
    rgba = canvas.convert("RGBA")
    width, height = rgba.size
    size = min(width, height)
    left = (width - size) // 2
    top = (height - size) // 2
    sector = rgba.crop((left, top, left + size, top + size))

    sector_angle = 360.0 / sectors
    supersample = 4 if size <= 512 else 2
    mask_size = max(1, size * supersample)
    mask = Image.new("L", (mask_size, mask_size), 0)
    center = mask_size / 2.0
    radius = mask_size / 2.0
    points: list[tuple[float, float]] = [(center, center)]
    samples = max(2, int(math.ceil(sector_angle)) + 1)
    for index in range(samples):
        angle = sector_angle * index / float(samples - 1)
        radians = math.radians(angle)
        points.append(
            (
                center + radius * math.cos(radians),
                center + radius * math.sin(radians),
            )
        )
    ImageDraw.Draw(mask).polygon(points, fill=255)
    if mask_size != size:
        mask = mask.resize((size, size), Image.Resampling.LANCZOS)
    sector.putalpha(ImageChops.multiply(sector.getchannel("A"), mask))

    output = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    for index in range(sectors):
        piece = sector
        if index % 2 == 1:
            piece = ImageOps.flip(piece)
            angle = (index + 1) * sector_angle
        else:
            angle = index * sector_angle
        if angle:
            piece = piece.rotate(-angle, resample=Image.Resampling.BICUBIC, expand=True)
        crop_x = (piece.width - size) // 2
        crop_y = (piece.height - size) // 2
        piece = piece.crop((crop_x, crop_y, crop_x + size, crop_y + size))
        output.alpha_composite(piece)
    return output


def _save_png(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        image.save(temporary, format="PNG")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _save_gif(frames: list[Image.Image], durations: list[int], loop: int, path: Path) -> None:
    if not frames:
        raise ValueError("no frames to save")
    path.parent.mkdir(parents=True, exist_ok=True)
    fixed_durations = [max(0, int(value)) for value in durations[: len(frames)]]
    if len(fixed_durations) < len(frames):
        fixed_durations.extend([100] * (len(frames) - len(fixed_durations)))
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        frames[0].save(
            temporary,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=fixed_durations,
            loop=max(0, int(loop)),
            disposal=2,
            optimize=False,
        )
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _load_frames(path: Path) -> tuple[list[Image.Image], list[int], int, str, bool]:
    with Image.open(path) as image:
        fmt = image.format or ""
        count = int(getattr(image, "n_frames", 1) or 1)
        try:
            loop = int(image.info.get("loop", 0) or 0)
        except (TypeError, ValueError):
            loop = 0
        frames: list[Image.Image] = []
        durations: list[int] = []
        for index in range(count):
            if index:
                image.seek(index)
            frames.append(image.convert("RGBA").copy())
            raw_duration = image.info.get("duration")
            if isinstance(raw_duration, (int, float)) and raw_duration > 0:
                durations.append(int(raw_duration))
            else:
                durations.append(0)
    animated = count > 1 or (fmt == "GIF" and durations[0] > 0)
    return frames, durations, loop, fmt, animated


def process_image_file(
    input_path: str | Path,
    dest_dir: str | Path,
    base_name: str,
    operation: Operation,
    rng: random.Random | None = None,
) -> Path:
    """Decode, transform and save one image.  Runs in a worker thread."""

    rng = rng or random.Random()
    source = Path(input_path)
    destination_dir = Path(dest_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    frames, durations, loop, _fmt, animated = _load_frames(source)
    if not frames:
        raise ValueError("image has no frames")

    if operation.kind == "mirror":
        if animated:
            out_frames = [mirror_image(frame, operation.axis, operation.order) for frame in frames]
            output = destination_dir / f"{base_name}_mir.gif"
            _save_gif(out_frames, durations, loop, output)
        else:
            output = destination_dir / f"{base_name}_mir.png"
            _save_png(mirror_image(frames[0], operation.axis, operation.order), output)
        return output

    if operation.kind == "rotate":
        fps = max(1, min(50, int(operation.fps)))
        out_frames, out_durations = make_rotation_frames(
            frames, durations, fps, bool(operation.order)
        )
        output = destination_dir / f"{base_name}_rot.gif"
        _save_gif(out_frames, out_durations, 0, output)
        return output

    if operation.kind == "kaleido":
        sectors = max(3, min(12, int(operation.num)))
        if animated:
            canvases = build_random_canvas(frames, rng)
            out_frames = [kaleidoscope_symmetry(canvas, sectors) for canvas in canvases]
            output = destination_dir / f"{base_name}_kal.gif"
            _save_gif(out_frames, durations, loop, output)
        else:
            canvas = build_random_canvas([frames[0]], rng)[0]
            output = destination_dir / f"{base_name}_kal.png"
            _save_png(kaleidoscope_symmetry(canvas, sectors), output)
        return output

    raise ValueError(f"unknown image operation: {operation.kind}")


def _image_cq(path: Path) -> str:
    return f"[CQ:image,file=file://{path.resolve()},id=40000]"


def _unlink_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _cq_image_url(text: str) -> str | None:
    position = text.find("[CQ:image")
    while position != -1:
        end = text.find("]", position)
        if end == -1:
            return None
        inner = text[position + 1 : end]
        if inner.startswith("CQ:"):
            inner = inner[3:]
        params: dict[str, str] = {}
        for part in inner.split(",")[1:]:
            key, separator, value = part.partition("=")
            if separator:
                params[key] = cq_decode(value)
        url = params.get("url")
        if url and url.strip():
            return url.strip()
        file_value = params.get("file")
        if file_value and file_value.strip().startswith(("http://", "https://")):
            return file_value.strip()
        position = text.find("[CQ:image", end + 1)
    return None


class ImgFun(Plugin):
    name = "img_fun"
    version = "1.0.0"
    description = "图片处理：对称、旋转、万花筒"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._pending: dict[int, Operation] = {}
        self.rng: random.Random = random.Random()
        # Tests may replace this to make temp filenames deterministic.
        self._now: Any = datetime.now

    async def setup(self) -> None:
        (self.ctx.resource_root / "download").mkdir(parents=True, exist_ok=True)

    async def teardown(self) -> None:
        self._pending.clear()

    def check(self, message: str, subject: Any = None) -> bool:
        if isinstance(subject, MsgMeta):
            user_id = int(subject.user_id)
        else:
            try:
                user_id = int(subject) if subject is not None else 0
            except (TypeError, ValueError):
                user_id = 0
        return (
            message == "img_fun.help"
            or message == "对称"
            or message.startswith("对称 ")
            or message == "旋转"
            or message.startswith("旋转 ")
            or message == "万花筒"
            or message.startswith("万花筒 ")
            or user_id in self._pending
        )

    def _set_bar(self, bar: Any, progress: float, desc: str) -> None:
        if bar is None:
            return
        try:
            if hasattr(bar, "set_bar"):
                bar.set_bar(progress, desc)
            else:
                bar.setProgress(progress)
                bar.setDesc(desc)
        except Exception:
            pass

    def _extract_payload_url(
        self, payload: str, message: Message, meta: MsgMeta
    ) -> tuple[str, str] | None:
        if "[CQ:at" in payload:
            qq = int(my_string_to_uint64(payload))
            if qq <= 0:
                return None
            return (
                f"http://q1.qlogo.cn/g?b=qq&nk={qq}&s=160",
                f"qq{qq}",
            )
        if "[CQ:image" in payload:
            url = _cq_image_url(payload)
            if not url:
                for segment in message.segments or []:
                    if not isinstance(segment, dict) or segment.get("type") != "image":
                        continue
                    data = segment.get("data")
                    if not isinstance(data, dict):
                        continue
                    candidate = data.get("url")
                    if not isinstance(candidate, str) or not candidate.strip():
                        candidate = data.get("file")
                    if isinstance(candidate, str) and candidate.strip().startswith(
                        ("http://", "https://")
                    ):
                        url = candidate.strip()
                        break
            if not url:
                return None
            stamp = self._now().strftime("%H_%M_%S")
            return url, f"{meta.user_id}_{stamp}"
        return None

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text or ""
        uid = int(meta.user_id)
        if not self.check(text, uid):
            return

        bar: Any = None
        input_path: Path | None = None
        output_path: Path | None = None
        try:
            bar = self.ctx.progress_register("图片处理初始化", 0)
        except Exception:
            bar = None
        try:
            command = trim(text)
            if command == "img_fun.help":
                await self.ctx.bot.send(HELP_MESSAGE, meta)
                return

            parsed = parse_command(command)
            if parsed is not None:
                operation, payload = parsed
            elif uid in self._pending:
                operation, payload = self._pending[uid], command
            else:
                return

            if not payload:
                self._pending[uid] = operation
                await self.ctx.bot.send("图来", meta)
                return
            self._pending.pop(uid, None)

            self._set_bar(bar, 0.1, "图片处理下载")
            source = self._extract_payload_url(payload, message, meta)
            if source is None:
                if parsed is not None:
                    self._pending[uid] = operation
                    await self.ctx.bot.send("图来", meta)
                return
            url, base_name = source
            if operation.kind == "mirror":
                para1 = operation.axis
            elif operation.kind == "rotate":
                para1 = operation.fps
            else:
                para1 = operation.num
            self.ctx.logger.info(
                f"img_fun at u{uid} g{meta.group_id}："
                f"type={operation.kind}, para1={para1}, "
                f"para2={operation.order}"
            )

            download_dir = self.ctx.resource_root / "download"
            download_dir.mkdir(parents=True, exist_ok=True)
            input_path = download_dir / base_name
            await self.ctx.http.download(url, input_path)
            self._set_bar(bar, 0.2, "图片处理中")
            output_path = await asyncio.to_thread(
                process_image_file,
                input_path,
                download_dir,
                base_name,
                operation,
                self.rng,
            )
            self._set_bar(bar, 0.9, "图片处理完成，发送中")
            await self.ctx.bot.send(_image_cq(output_path), meta)
            self.ctx.logger.info(f"img_fun done at u{uid} g{meta.group_id}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.warning(f"img_fun failed: {exc}")
            try:
                await self.ctx.bot.send(_ERROR_TEXT, meta)
            except Exception:
                pass
        finally:
            _unlink_quiet(output_path)
            _unlink_quiet(input_path)
            if bar is not None:
                try:
                    self.ctx.progress_unregister(bar)
                except Exception:
                    pass

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return "图片处理。 img_fun.help 获得更多帮助。"


PLUGIN = ImgFun
