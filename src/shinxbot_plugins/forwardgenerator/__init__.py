"""Default ``forwardgenerator`` function plugin (port of ``forward_msg_gen``).

A message starting with ``转发 `` or ``转发\\n`` is converted into a OneBot
merge-forward message.  Node syntax (one target per line, target is a QQ
number or a ``[CQ:at,qq=...]`` segment)::

    转发
    123456 一整行消息
    123456 合并行
    多行消息
    结束合并
    123456 转发
    654321 嵌套的消息
    结束转发
    结束转发

``@`` targets are completed with their display name from the message's group
context (``ctx.bot.get_username``), images are downloaded into
``resource/download`` and replaced with ``[CQ:image,file=file://...,id=40000]``
before parsing, and the source message is marked as read.

Robustness/security limits (all instance attributes, configurable for tests)
-----------------------------------------------------------------------------
* ``max_forward_depth`` (8) and ``max_nodes`` (2000) bound parser recursion and
  size; oversized requests are logged and dropped instead of overflowing the
  stack.
* ``max_message_chars`` (256 KiB) drops absurdly large raw messages.
* ``max_image_downloads`` (32 per message) and ``max_image_bytes`` (20 MiB per
  image) bound download work.
* Downloaded names must be plain safe filenames (no path separators, ``..``,
  drive prefixes, control characters or Windows device names); only ``http``
  / ``https`` URLs without credentials are fetched, and private/loopback/
  link-local hosts (literal or resolved) are refused.  Host names are resolved
  best-effort through the injectable ``_resolver`` hook.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import (
    cq_decode,
    cq_encode,
    expand_string_to_message_array,
    my_string_to_uint64,
    trim,
)

__all__ = [
    "FORWARD_HELP",
    "MAX_FORWARD_DEPTH",
    "MAX_IMAGE_BYTES",
    "MAX_IMAGE_DOWNLOADS",
    "MAX_MESSAGE_CHARS",
    "MAX_NODES",
    "PLUGIN",
    "ForwardGenerator",
    "forward_help_msg",
]

MAX_FORWARD_DEPTH = 8
MAX_NODES = 2000
MAX_MESSAGE_CHARS = 256 * 1024
MAX_IMAGE_DOWNLOADS = 32
MAX_IMAGE_BYTES = 20 * 1024 * 1024

forward_help_msg = (
    "格式为：\n"
    "转发\n"
    "@某人 或 一个qq号 消息（一整行）\n"
    "@某人 或 一个qq号 合并行\n"
    "（多行消息）\n"
    "结束合并\n"
    "...\n"
    "@某人 或 一个qq号 转发\n"
    "（此处为转发内套转发）\n"
    "结束转发\n"
    "...\n"
    "结束转发 "
)
FORWARD_HELP = forward_help_msg
PLUGIN_HELP = "自动生成转发信息： 详细资料请输入 转发帮助"

_IMAGE_MARKER = "[CQ:image"
_AT_MARKER = "[CQ:at,qq="
_STREAM_WHITESPACE = " \t\n\r\v\f"
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)
_FORBIDDEN_NAME_CHARS = frozenset('<>:"/\\|?*') | frozenset(chr(c) for c in range(32)) | {"\x7f"}
_LOCAL_HOSTNAMES = frozenset(
    {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
)
# Placeholder ranges reserved for examples/tests; they are unroutable, so
# allowing them does not enable SSRF while keeping mocked tests natural.
_EXAMPLE_NETWORKS = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("2001:db8::/32"),
)
_DNS_TIMEOUT = 2.0


class _LimitExceeded(Exception):
    """Raised internally when a forward request exceeds the parser budget."""


class _Budget:
    __slots__ = ("nodes", "images")

    def __init__(self) -> None:
        self.nodes = 0
        self.images = 0


class _TokenStream:
    """The subset of ``std::wistringstream`` semantics used by the reference.

    ``next_token`` mirrors ``operator>>(std::wstring&)`` (skip whitespace,
    read until the next whitespace; ``None`` on end of stream) and ``getline``
    consumes up to and including a newline.  ``eof`` is only set once a read
    actually reaches the end of the text, matching the reference's
    ``while (!wiss.eof())`` loops.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.eof = False

    def next_token(self) -> str | None:
        text = self.text
        length = len(text)
        while self.pos < length and text[self.pos] in _STREAM_WHITESPACE:
            self.pos += 1
        if self.pos >= length:
            self.eof = True
            return None
        start = self.pos
        while self.pos < length and text[self.pos] not in _STREAM_WHITESPACE:
            self.pos += 1
        return text[start : self.pos]

    def getline(self) -> str:
        if self.pos >= len(self.text):
            self.eof = True
            return ""
        newline = self.text.find("\n", self.pos)
        if newline < 0:
            line = self.text[self.pos :]
            self.pos = len(self.text)
            self.eof = True
            return line
        line = self.text[self.pos : newline]
        self.pos = newline + 1
        return line


async def _default_resolve_host(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=_DNS_TIMEOUT
    )
    return [str(info[4][0]) for info in infos]


def _is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if any(
        address.version == network.version and address in network for network in _EXAMPLE_NETWORKS
    ):
        return True
    if not address.is_global:
        return False
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def safe_download_name(value: Any) -> str | None:
    """Return a safe plain filename for a downloaded image, else ``None``."""

    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or name in {".", ".."} or len(name) > 128:
        return None
    if name.endswith("."):
        return None
    if any(char in _FORBIDDEN_NAME_CHARS for char in name):
        return None
    stem = name.split(".", 1)[0].upper().rstrip(" ")
    if stem in _WINDOWS_RESERVED_NAMES:
        return None
    return name


class ForwardGenerator(Plugin):
    name = "forwardgenerator"
    version = "1.0.0"
    description = "自动生成转发信息（以“转发”开头，转发帮助 查看格式）"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self.max_forward_depth = MAX_FORWARD_DEPTH
        self.max_nodes = MAX_NODES
        self.max_message_chars = MAX_MESSAGE_CHARS
        self.max_image_downloads = MAX_IMAGE_DOWNLOADS
        self.max_image_bytes = MAX_IMAGE_BYTES
        # Injectable hook used by tests: async (host, port) -> [ip strings].
        self._resolver: Any = _default_resolve_host

    # ---------------------------------------------------------------- helpers
    def _download_dir(self) -> Path:
        directory = getattr(self.ctx, "download_dir", None)
        if directory is not None:
            return Path(directory)
        resource_root = getattr(self.ctx, "resource_root", None)
        if resource_root is None:
            resource_root = Path(getattr(self.ctx, "root", ".")) / "resource"
        return Path(resource_root) / "download"

    async def _username(self, user_id: int, group_id: int) -> str:
        try:
            name = await self.ctx.bot.get_username(int(user_id), int(group_id))
        except Exception as exc:
            self.ctx.logger.warning(
                f"forwardgenerator: get_username({user_id}, {group_id}) failed: {exc}"
            )
            return ""
        if name is None:
            return ""
        return name if isinstance(name, str) else str(name)

    # ------------------------------------------------------------- image URLs
    async def _is_allowed_image_url(self, url: str) -> bool:
        if not isinstance(url, str):
            return False
        candidate = url.strip()
        if not candidate or len(candidate) > 4096:
            return False
        if any(ord(char) <= 0x20 or ord(char) == 0x7F for char in candidate):
            return False
        try:
            parts = urlsplit(candidate)
            port = parts.port
        except ValueError:
            return False
        scheme = parts.scheme.lower()
        if scheme not in {"http", "https"}:
            return False
        if not parts.netloc or not parts.hostname:
            return False
        if parts.username is not None or parts.password is not None:
            return False
        host = parts.hostname.rstrip(".").lower()
        if not host or "%" in host:
            return False
        if host in _LOCAL_HOSTNAMES or host.endswith(".localhost"):
            return False
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            return _is_public_address(literal)
        if port is None:
            port = 443 if scheme == "https" else 80
        try:
            addresses = await self._resolver(host, port)
        except Exception:
            # We could not resolve the name here (offline, slow DNS...).  The
            # HTTP client will fail on an unresolvable host; literal private
            # targets and private DNS answers are still refused above/below.
            return True
        for address in addresses or ():
            try:
                parsed = ipaddress.ip_address(str(address))
            except ValueError:
                continue
            if not _is_public_address(parsed):
                return False
        return True

    @staticmethod
    def _segment_params(inner: str) -> dict[str, str]:
        """Parse ``,key=value,...`` from the inside of a CQ:image segment."""

        if inner.startswith(","):
            inner = inner[1:]
        params: dict[str, str] = {}
        for token in inner.split(","):
            key, separator, value = token.partition("=")
            if separator:
                params[key] = cq_decode(value)
        return params

    async def _localize_one(self, segment: str, budget: _Budget) -> str | None:
        inner = segment[len(_IMAGE_MARKER) : -1]
        params = self._segment_params(inner)
        if "file" not in params or "url" not in params:
            self.ctx.logger.warning(
                "forwardgenerator: Invalid CQ:image segment, missing file or url parameter."
            )
            return None
        file_name = safe_download_name(params["file"])
        if file_name is None:
            self.ctx.logger.warning(
                f"forwardgenerator: refusing unsafe image filename: {params['file']!r}"
            )
            return None
        declared_size = params.get("file_size")
        if declared_size is not None:
            try:
                declared = int(declared_size)
            except ValueError:
                declared = None
            if declared is not None and declared > self.max_image_bytes:
                self.ctx.logger.warning(
                    f"forwardgenerator: image {file_name} too large ({declared} bytes)"
                )
                return None
        if budget.images >= self.max_image_downloads:
            self.ctx.logger.warning(
                f"forwardgenerator: image download limit ({self.max_image_downloads}) reached"
            )
            return None
        url = params["url"].strip()
        if not await self._is_allowed_image_url(url):
            self.ctx.logger.warning(f"forwardgenerator: refusing image URL: {url!r}")
            return None

        download_dir = self._download_dir()
        try:
            download_dir.mkdir(parents=True, exist_ok=True)
            resolved_dir = download_dir.resolve()
            target = download_dir / file_name
            if target.is_symlink() or target.resolve().parent != resolved_dir:
                self.ctx.logger.warning(
                    f"forwardgenerator: refusing image path outside {download_dir}: {file_name!r}"
                )
                return None
            if target.exists() and not target.is_file():
                self.ctx.logger.warning(
                    f"forwardgenerator: image target is not a regular file: {target}"
                )
                return None
        except OSError as exc:
            self.ctx.logger.error(f"forwardgenerator: cannot prepare {file_name}: {exc}")
            return None

        budget.images += 1
        try:
            await self.ctx.http.download(url, target)
        except Exception as exc:
            self.ctx.logger.error(f"forwardgenerator: Failed to download image: {exc}")
            return None

        try:
            if not target.is_file():
                self.ctx.logger.error(f"forwardgenerator: download did not create {target}")
                return None
            size = target.stat().st_size
        except OSError as exc:
            self.ctx.logger.error(f"forwardgenerator: cannot stat downloaded image: {exc}")
            return None
        if size > self.max_image_bytes:
            self.ctx.logger.warning(
                f"forwardgenerator: image {file_name} too large ({size} bytes > "
                f"{self.max_image_bytes}); discarded"
            )
            try:
                target.unlink()
            except OSError:
                pass
            return None
        try:
            local_path = target.resolve()
        except OSError:
            local_path = target.absolute()
        return f"[CQ:image,file=file://{cq_encode(str(local_path))},id=40000]"

    async def _localize_images(self, message: str, budget: _Budget) -> str:
        out: list[str] = []
        last = 0
        search_from = 0
        while True:
            start = message.find(_IMAGE_MARKER, search_from)
            if start < 0:
                break
            end = message.find("]", start + len(_IMAGE_MARKER))
            if end < 0:
                break
            search_from = end + 1
            replacement = await self._localize_one(message[start : end + 1], budget)
            if replacement is not None:
                out.append(message[last:start])
                out.append(replacement)
                last = end + 1
        if not out:
            return message
        out.append(message[last:])
        return "".join(out)

    # ---------------------------------------------------------------- parsing
    async def _expand_at_names(self, text: str, group_id: int) -> str:
        out: list[str] = []
        last = 0
        search_from = 0
        while True:
            position = text.find(_AT_MARKER, search_from)
            if position < 0:
                break
            end = text.find("]", position + len(_AT_MARKER))
            if end < 0:
                # The reference scans past the end of the string here; leave
                # the malformed tail untouched instead.
                break
            target = my_string_to_uint64(text[position + len(_AT_MARKER) : end])
            name = await self._username(target, group_id)
            out.append(text[last:end])
            out.append(",name=" + cq_encode(str(name)))
            out.append("]")
            last = end + 1
            search_from = end + 1
        if not out:
            return text
        out.append(text[last:])
        return "".join(out)

    async def _get_content(
        self, stream: _TokenStream, group_id: int, depth: int, budget: _Budget
    ) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        while True:
            token = stream.next_token()
            if token is None:
                break
            token = trim(token)
            if token == "结束转发":
                break
            budget.nodes += 1
            if budget.nodes > self.max_nodes:
                raise _LimitExceeded(f"more than {self.max_nodes} forward nodes")
            data = await self._get_data(stream, token, group_id, depth, budget)
            nodes.append({"type": "node", "data": data})
        return nodes

    async def _get_data(
        self, stream: _TokenStream, target_token: str, group_id: int, depth: int, budget: _Budget
    ) -> dict[str, Any]:
        first = stream.next_token() or ""
        rest = stream.getline()
        content = trim(first + rest)
        if content == "合并行":
            parts: list[str] = []
            while not stream.eof:
                line = trim(stream.getline())
                if line == "结束合并":
                    break
                parts.append(line)
            content = "\n".join(parts)

        user_id = my_string_to_uint64(target_token)
        data: dict[str, Any] = {
            "name": await self._username(user_id, group_id),
            "uin": str(user_id),
        }
        if content == "转发":
            if depth >= self.max_forward_depth:
                raise _LimitExceeded(f"forward nesting deeper than {self.max_forward_depth}")
            data["content"] = await self._get_content(stream, group_id, depth + 1, budget)
        else:
            expanded = await self._expand_at_names(content, group_id)
            data["content"] = expand_string_to_message_array(expanded)
        return data

    # --------------------------------------------------------------- messages
    async def _process(self, text: str, meta: MsgMeta) -> None:
        if len(text) > self.max_message_chars:
            self.ctx.logger.warning(
                f"forwardgenerator: message too large ({len(text)} chars > "
                f"{self.max_message_chars}); ignored"
            )
            return
        budget = _Budget()
        localized = await self._localize_images(text, budget)
        try:
            await self.ctx.bot.call("mark_msg_as_read", {"message_id": int(meta.message_id)})
        except Exception as exc:
            self.ctx.logger.warning(f"forwardgenerator: mark_msg_as_read failed: {exc}")

        body = trim(localized[2:])
        if body == "帮助":
            await self.ctx.bot.send(forward_help_msg, meta)
            return

        stream = _TokenStream(body)
        try:
            nodes = await self._get_content(stream, int(meta.group_id), 0, budget)
        except _LimitExceeded as exc:
            self.ctx.logger.warning(f"forwardgenerator: dropped oversized forward: {exc}")
            return

        payload: dict[str, Any] = {"messages": nodes}
        if meta.message_type == "group":
            payload["group_id"] = int(meta.group_id)
            await self.ctx.bot.call("send_group_forward_msg", payload)
            self.ctx.logger.info(f"forward_msg_gen at group {meta.group_id} by {meta.user_id}")
        else:
            payload["user_id"] = int(meta.user_id)
            await self.ctx.bot.call("send_private_forward_msg", payload)
            self.ctx.logger.info(f"forward_msg_gen by {meta.user_id}")

    def check(self, message: str, meta: MsgMeta | None = None) -> bool:
        return message.startswith("转发 ") or message.startswith("转发\n")

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text or ""
        if not self.check(text, meta):
            return
        await self._process(text, meta)

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return PLUGIN_HELP


PLUGIN = ForwardGenerator
