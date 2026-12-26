"""Pure helpers for the Gemini plugin (CQ parsing, image sniffing, black list)."""

from __future__ import annotations

import base64
import binascii
import io
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_CQ_CODE_RE = re.compile(r"\[CQ:([^,\]]+)([^\]]*)\]")
_ASCII_WHITESPACE_RE = re.compile(r"[ \t\r\n\f\v]+")
_INT_PREFIX_RE = re.compile(r"[+-]?\d+")

BLACKLIST_SUFFIX = "\n(QAQ 响应被过滤了)"

SUPPORTED_GEMINI_MIME = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/heic", "image/heif"}
)

_SAFETY_FINISH_REASONS = frozenset(
    {
        "SAFETY",
        "RECITATION",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "SPII",
        "IMAGE_SAFETY",
    }
)


@dataclass(slots=True)
class ImageRef:
    """Location of the first ``[CQ:image,...]`` code inside a message."""

    start: int
    end: int
    url: str | None
    file: str | None


def trim(value: str) -> str:
    """Same ASCII whitespace as :func:`shinxbot.cq.trim`."""

    return value.strip("\t\r\n ")


def apply_black_list(message: str, black_list: list[str] | tuple[str, ...]) -> str:
    """OpenAI-plugin-compatible black list replacement (C++ semantics)."""

    filtered = False
    for word in black_list:
        if not word:
            continue
        if word not in message:
            continue
        filtered = True
        try:
            if word.isascii():
                message = re.sub(r"\b" + re.escape(word) + r"\b", "__", message, flags=re.ASCII)
            else:
                message = re.sub(re.escape(word), "__", message)
        except re.error:
            message = message.replace(word, "__")
    if filtered:
        message += BLACKLIST_SUFFIX
    return message


def split_command(message: str) -> tuple[str, str]:
    stripped = trim(message)
    if not stripped:
        return "", ""
    parts = _ASCII_WHITESPACE_RE.split(stripped, maxsplit=1)
    command = parts[0]
    args = trim(parts[1]) if len(parts) > 1 else ""
    return command, args


def parse_stream_int(token: str, default: int | None = None) -> int | None:
    if not token:
        return default
    match = _INT_PREFIX_RE.match(token)
    if not match:
        return default
    try:
        return int(match.group(0))
    except ValueError:
        return default


def redact_keys(text: Any, keys: list[str] | tuple[str, ...]) -> str:
    """Replace every configured API key (longest first) with ``***``."""

    result = str(text)
    for key in sorted((item for item in keys if item), key=len, reverse=True):
        result = result.replace(key, "***")
    return result


def find_first_image(message: str) -> ImageRef | None:
    """Return the first CQ image segment (C++ only handled a ``url=`` form)."""

    for match in _CQ_CODE_RE.finditer(message):
        if match.group(1) != "image":
            continue
        params: dict[str, str] = {}
        for token in match.group(2).split(","):
            if "=" not in token:
                continue
            key, value = token.split("=", 1)
            params[key] = cq_decode(value)
        url = params.get("url") or None
        file = params.get("file") or None
        return ImageRef(start=match.start(), end=match.end(), url=url, file=file)
    return None


def cq_decode(value: str) -> str:
    return (
        value.replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def decode_base64_image(value: str) -> bytes:
    """Decode a ``base64://`` payload, tolerating whitespace and missing padding."""

    text = re.sub(r"\s+", "", value)
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid base64 image data") from exc


def encode_base64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def sniff_image_mime(data: bytes, hint: str | None = None) -> str | None:
    """Detect common image MIME types from magic bytes (fallback: URL suffix)."""

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:2] == b"BM":
        return "image/bmp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx"):
            return "image/heic"
        if brand in (b"heif", b"mif1", b"msf1"):
            return "image/heif"
    if hint:
        guessed, _ = mimetypes.guess_type(hint.lower())
        if guessed and guessed.startswith("image/"):
            return guessed
    return None


def convert_to_png(data: bytes) -> bytes:
    """Convert an unsupported raster image (GIF/BMP/...) to PNG via Pillow."""

    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        frame = image.convert("RGBA") if image.mode in ("P", "LA", "CMYK") else image
        if frame.mode not in ("RGB", "RGBA"):
            frame = frame.convert("RGBA" if "A" in frame.getbands() else "RGB")
        output = io.BytesIO()
        frame.save(output, format="PNG")
        return output.getvalue()


def estimate_contents_tokens(contents: list[dict[str, Any]]) -> int:
    """Conservative local token estimate (replaces the C++ countTokens call).

    Mirrors the OpenAI plugin's ``getlength``: UTF-8 byte length / 0.75 per
    text part, truncated per part.  Inline base64 data is estimated by its
    string length so a single huge image is never silently ignored.
    """

    total = 0
    for content in contents:
        if not isinstance(content, dict):
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str):
                total += int(len(text.encode("utf-8")) / 0.75)
            inline = part.get("inline_data")
            if isinstance(inline, dict):
                data = inline.get("data")
                if isinstance(data, str):
                    total += len(data)
    return total


def is_safety_finish_reason(reason: str) -> bool:
    return reason in _SAFETY_FINISH_REASONS


def suffix_from_url(url: str) -> str:
    """Return a short safe extension for a temp filename derived from ``url``."""

    try:
        path = Path(url.split("?", 1)[0].split("#", 1)[0])
    except (TypeError, ValueError):
        return ".img"
    suffix = path.suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        return suffix
    return ".img"


__all__ = [
    "BLACKLIST_SUFFIX",
    "SUPPORTED_GEMINI_MIME",
    "ImageRef",
    "apply_black_list",
    "convert_to_png",
    "decode_base64_image",
    "encode_base64",
    "estimate_contents_tokens",
    "find_first_image",
    "is_safety_finish_reason",
    "parse_stream_int",
    "redact_keys",
    "sniff_image_mime",
    "split_command",
    "suffix_from_url",
    "trim",
]
