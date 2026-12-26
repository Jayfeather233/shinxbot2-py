"""Default ``nativeQuery`` function plugin: OP-only raw OneBot API calls.

Port of the C++ ``functions/nativeQuery`` plugin::

    .nq endpoint {"json": "payload"}

The whole message is CQ-decoded first, then the endpoint is the first
whitespace-delimited token and everything after it is parsed as JSON and sent
to that OneBot action.  The response is rendered like JsonCpp's
``toStyledString()`` of the JsonCpp linked by the reference build (tab
indentation, sorted object keys, ``"key" : value``, multiline non-empty
containers, ASCII-escaped strings)
and CQ-encoded before it is sent back to the same chat.

Security notes (deviations from the C++ original, which trusted the operator
input completely):

* only bot operators may use the command (same as C++);
* an empty endpoint is rejected instead of posting to ``/``;
* only plain OneBot action names (``[A-Za-z0-9_.-]``) are accepted, so the
  operator-supplied token can never smuggle a URL, path or query string into
  the HTTP client;
* malformed JSON payloads are rejected with an error reply instead of being
  silently replaced with a ``null`` payload.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import cq_decode, cq_encode, trim

__all__ = ["PLUGIN", "NativeQuery"]

_HELP_TEXT = "nativeQuery: OP-only raw OneBot API call\n.nq endpoint {json payload}"
_ENDPOINT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_MAX_ENDPOINT_LENGTH = 128
# Whitespace recognised by the C++ default locale (std::istringstream >>).
_CPP_WHITESPACE = " \t\n\r\f\v"


def _is_safe_endpoint(endpoint: str) -> bool:
    if not endpoint or len(endpoint) > _MAX_ENDPOINT_LENGTH or ".." in endpoint:
        return False
    return _ENDPOINT_RE.match(endpoint) is not None


def _parse_query(text: str) -> tuple[str, str]:
    """Split the text after ``.nq`` exactly like the C++ ``istringstream``.

    Returns ``(endpoint, data)`` where ``data`` is the remaining lines each
    terminated by ``"\\n"`` (the C++ ``getline`` loop).  ``endpoint`` is ``""``
    when the query has no token at all.
    """

    body = trim(text)
    length = len(body)
    index = 0
    while index < length and body[index] in _CPP_WHITESPACE:
        index += 1
    start = index
    while index < length and body[index] not in _CPP_WHITESPACE:
        index += 1
    endpoint = body[start:index]
    rest = body[index:]
    if not rest:
        return endpoint, ""
    lines = rest.split("\n")
    if rest.endswith("\n"):
        # getline() does not yield an extra empty line after a trailing '\n'.
        lines.pop()
    data = "".join(line + "\n" for line in lines)
    return endpoint, data


# --------------------------------------------------------------------------
# JsonCpp StyledWriter clone (verified against system jsoncpp 1.9.5 on Debian 12)
# --------------------------------------------------------------------------
def _quote(value: str) -> str:
    # JsonCpp's valueToString escapes non-ASCII characters as lowercase \uXXXX.
    return json.dumps(value, ensure_ascii=True)


def _format_float(value: float) -> str:
    if not math.isfinite(value):
        return "null"
    # Shortest round-trip representation; always contains '.' or 'e'.
    return repr(value)


class _StyledWriter:
    """Exact formatting of the C++ ``Json::Value::toStyledString()`` output.

    The reference build links JsonCpp 1.9.x: indentation is one tab per level,
    non-empty objects and arrays are always multiline, empty ones are ``{}`` /
    ``[]`` inline, scalars are on the same line as their key, and nested
    containers start on a new line at the key's indentation. Strings escape
    non-ASCII characters as ``\\uXXXX``.
    """

    def __init__(self) -> None:
        self._parts: list[str] = []

    def write(self, root: Any) -> str:
        self._parts = []
        self._write_value(root, 0)
        self._parts.append("\n")
        return "".join(self._parts)

    def _write_value(self, value: Any, depth: int) -> None:
        if value is None:
            self._parts.append("null")
        elif isinstance(value, bool):
            self._parts.append("true" if value else "false")
        elif isinstance(value, int):
            self._parts.append(str(value))
        elif isinstance(value, float):
            self._parts.append(_format_float(value))
        elif isinstance(value, str):
            self._parts.append(_quote(value))
        elif isinstance(value, (list, tuple)):
            self._write_array(value, depth)
        elif isinstance(value, dict):
            self._write_object(value, depth)
        else:
            self._parts.append(_quote(str(value)))

    def _write_object(self, value: dict[Any, Any], depth: int) -> None:
        members = sorted(value.items(), key=lambda item: str(item[0]))
        if not members:
            self._parts.append("{}")
            return
        self._parts.append("{\n")
        child_indent = "\t" * (depth + 1)
        for index, (name, child) in enumerate(members):
            self._parts.append(child_indent + _quote(str(name)) + " : ")
            if isinstance(child, (dict, list, tuple)) and len(child) > 0:
                # Complex values start on the next line at the child indentation.
                self._parts.append("\n" + child_indent)
            self._write_value(child, depth + 1)
            self._parts.append(",\n" if index + 1 < len(members) else "\n")
        self._parts.append("\t" * depth + "}")

    def _write_array(self, values: list[Any] | tuple[Any, ...], depth: int) -> None:
        if not values:
            self._parts.append("[]")
            return
        self._parts.append("[\n")
        child_indent = "\t" * (depth + 1)
        for index, child in enumerate(values):
            self._parts.append(child_indent)
            self._write_value(child, depth + 1)
            self._parts.append(",\n" if index + 1 < len(values) else "\n")
        self._parts.append("\t" * depth + "]")


def _styled_json(value: Any) -> str:
    """Return ``value`` formatted like JsonCpp's ``toStyledString()``."""

    return _StyledWriter().write(value)


def _as_json_value(response: Any) -> Any:
    """Normalise a ``ctx.bot.call`` result for rendering.

    ``BotFacade.call`` already returns parsed JSON; a raw string is accepted as
    well (it is parsed when it contains JSON text, otherwise rendered as a JSON
    string) so fake or alternative transports behave sensibly.
    """

    if isinstance(response, str):
        try:
            return json.loads(response)
        except (TypeError, ValueError):
            return response
    return response


class NativeQuery(Plugin):
    name = "nativeQuery"
    version = "1.0.0"
    description = "OP-only 原生 OneBot API 查询（.nq endpoint {json payload}）"
    kind = "function"

    # -------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        # Mirrors nativeQuery::check: raw prefix match (no word boundary) and
        # bot-operator only.  CQ-decoding happens afterwards in process().
        if not message.text.startswith(".nq"):
            return
        if not self.ctx.bot.is_op(meta.user_id):
            return
        await self._process(message.text, meta)

    async def _process(self, raw_text: str, meta: MsgMeta) -> None:
        decoded = cq_decode(raw_text)
        endpoint, data = _parse_query(decoded[3:])

        if not endpoint:
            await self._report_error(meta, "缺少 endpoint")
            return
        if not _is_safe_endpoint(endpoint):
            await self._report_error(meta, f"非法的 endpoint: {endpoint}")
            return

        payload: Any = None
        if data.strip():
            try:
                payload = json.loads(data)
            except (ValueError, TypeError) as exc:
                await self._report_error(meta, f"JSON 解析失败: {exc}")
                return

        try:
            response = await self.ctx.bot.call(endpoint, payload)
            reply = cq_encode(_styled_json(_as_json_value(response)))
            await self.ctx.bot.send(reply, meta)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - report every failure to the caller
            await self._report_error(meta, self._exception_text(exc))

    # ------------------------------------------------------------- reporting
    @staticmethod
    def _exception_text(exc: Exception) -> str:
        text = str(exc).strip()
        return text or type(exc).__name__

    async def _report_error(self, meta: MsgMeta, detail: str) -> None:
        # Same wording as the C++ catch blocks: "nativeQuery 出错: <what>".
        self.ctx.logger.error(f"nativeQuery: exception: {detail}")
        try:
            await self.ctx.bot.send(f"nativeQuery 出错: {detail}", meta)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - nothing more we can do
            self.ctx.logger.error(f"nativeQuery: failed to send error reply: {exc}")

    # ------------------------------------------------------------------ help
    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        # Same gate as the C++ help(conf, level): bot admin level, a private
        # chat and an actual operator.
        if (
            level != HelpLevel.BOT_ADMIN
            or meta is None
            or meta.message_type != "private"
            or not self.ctx.bot.is_op(meta.user_id)
        ):
            return ""
        return _HELP_TEXT


PLUGIN = NativeQuery
