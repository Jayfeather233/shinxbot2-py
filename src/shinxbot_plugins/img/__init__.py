"""Default ``img`` function plugin: per-group image albums (美图)."""

from __future__ import annotations

import asyncio
import copy
import os
import re
import secrets
import shutil
import uuid as uuid_module
from functools import cmp_to_key
from pathlib import Path
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import cq_decode, my_string_to_uint64, similarity, trim

__all__ = [
    "PLUGIN",
    "HELP_MESSAGE",
    "DEFAULT_CONFIG",
    "Img",
    "extract_image_urls",
]

HELP_MESSAGE = (
    "美图 帮助 - 列出所有美图命令\n"
    "美图 列表 - 列出本群美图（仅限群聊）\n"
    "美图 列表 groupid - 列出群groupid美图（仅限私聊）\n"
    "美图 搜索 关键词 - 搜索本群美图（仅限群聊）\n"
    "美图 搜索 groupid 关键词 - 搜索群groupid美图（仅限私聊）\n"
    "美图 加入 xxx - 加入一张图片至xxx类，不存在会创建（仅限群聊）\n"
    "美图 加入 groupid xxx - "
    "加入一张图片至groupid群的xxx类，不存在会创建（仅限私聊）\n"
    "xxx - 发送美图（随机或指定一个数字）（仅限群聊）\n"
    "xxx groupid - 发送对应群内美图（随机或指定一个数字）（仅限私聊）"
)

DEFAULT_CONFIG: dict[str, Any] = {
    "default_images": [],
    "image_size": {},
    "name": {},
    "belongs": {},
}

_SAFE_UUID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_LEADING_INT_RE = re.compile(r"^[+-]?\d+")
_LEADING_UINT_RE = re.compile(r"^\d+")


def _randbelow(bound: int) -> int:
    if bound <= 0:
        return 0
    return secrets.randbelow(bound)


def _is_safe_uuid(value: Any) -> bool:
    return isinstance(value, str) and _SAFE_UUID_RE.fullmatch(value) is not None


def _to_size(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(value.strip()))
        except ValueError:
            return 0
    return 0


def _parse_leading_int(value: str) -> int | None:
    match = _LEADING_INT_RE.match(value.strip())
    if match is None:
        return None
    try:
        return int(match.group(0))
    except ValueError:
        return None


def _parse_leading_uint(value: str) -> int | None:
    match = _LEADING_UINT_RE.match(value.strip())
    if match is None:
        return None
    try:
        return int(match.group(0))
    except ValueError:
        return None


def _is_ascii_uint_token(value: str) -> bool:
    return bool(value) and value.isascii() and value.isdigit()


def extract_image_urls(message: str) -> list[str]:
    """Extract every ``[CQ:image,...,url=...]`` URL from a CQ string.

    Raises ``ValueError`` for a malformed segment (unterminated bracket or a
    missing URL), which the plugin turns into the C++ error template
    ``数据有误，请重试``.
    """

    urls: list[str] = []
    position = 0
    while True:
        start = message.find("[CQ:image,", position)
        if start < 0:
            break
        end = message.find("]", start)
        if end < 0:
            raise ValueError("unterminated CQ:image segment")
        inner = message[start + 1 : end]
        if inner.startswith("CQ:"):
            inner = inner[3:]
        params: dict[str, str] = {}
        for part in inner.split(",")[1:]:
            key, separator, value = part.partition("=")
            if separator:
                params[key] = cq_decode(value)
        url = params.get("url")
        if not url or not url.strip():
            file_value = params.get("file")
            if file_value and file_value.strip().startswith(("http://", "https://")):
                url = file_value
            else:
                raise ValueError("CQ:image segment has no url")
        urls.append(url.strip())
        position = end + 1
    return urls


def _image_cq(path: Path) -> str:
    return f"[CQ:image,file=file://{path.resolve()},id=40000]"


class Img(Plugin):
    name = "img"
    version = "1.0.0"
    description = "美图：群图片图集"
    kind = "function"
    # QQ/NapCat increasingly often rejects very large multi-forward requests
    # (the large-group listing here produced 26 nodes and a delayed failure).
    # Keep each card comfortably below the observed failure threshold.
    MAX_FORWARD_NODES = 16
    LIST_ALBUMS_PER_NODE = 30
    ALL_IMAGES_PER_NODE = 10
    LIST_ALBUMS_PER_CARD = (MAX_FORWARD_NODES - 1) * LIST_ALBUMS_PER_NODE

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._lock = asyncio.Lock()
        self._pending_add: dict[int, tuple[int, str]] = {}
        self._default_images: list[str] = []
        self._image_size: dict[str, int] = {}
        self._uuid_name: dict[str, str] = {}
        self._belongs: dict[int, list[str]] = {}
        self._uuid_groups: dict[str, list[int]] = {}
        self._known_uuids: set[str] = set()
        self._load_config()

    # ------------------------------------------------------------- storage
    @property
    def _mt_dir(self) -> Path:
        return self.ctx.resource_root / "mt"

    @property
    def _config_file(self) -> Path:
        return self.ctx.config_path("img.json")

    async def setup(self) -> None:
        self._mt_dir.mkdir(parents=True, exist_ok=True)
        self.ctx.backup_add(self._mt_dir, rele_path="resource/mt/")

    async def reload_state(self, meta: MsgMeta | None = None) -> bool:
        async with self._lock:
            self._pending_add.clear()
            self._load_config()
        return True

    def _load_config(self) -> None:
        self._default_images = []
        self._image_size = {}
        self._uuid_name = {}
        self._belongs = {}
        self._uuid_groups = {}
        self._known_uuids = set()

        try:
            raw = self.ctx.load_config(copy.deepcopy(DEFAULT_CONFIG), "img.json")
        except Exception as exc:
            self.ctx.logger.warning(f"img: cannot load img.json, using defaults: {exc}")
            raw = {}
        if not isinstance(raw, dict):
            self.ctx.logger.warning("img: img.json is not an object, using defaults")
            raw = {}

        defaults = raw.get("default_images")
        if isinstance(defaults, list):
            for item in defaults:
                if _is_safe_uuid(item):
                    self._default_images.append(item)
                else:
                    self.ctx.logger.warning(f"img: ignoring unsafe default image id: {item!r}")

        sizes = raw.get("image_size")
        if isinstance(sizes, dict):
            for key, value in sizes.items():
                if not _is_safe_uuid(key):
                    self.ctx.logger.warning(f"img: ignoring unsafe image id: {key!r}")
                    continue
                self._image_size[key] = _to_size(value)

        names = raw.get("name")
        if isinstance(names, dict):
            for key, value in names.items():
                if not _is_safe_uuid(key):
                    self.ctx.logger.warning(f"img: ignoring unsafe image id in name: {key!r}")
                    continue
                if isinstance(value, str) and value:
                    self._uuid_name[key] = value

        belongs = raw.get("belongs")
        if isinstance(belongs, dict):
            parsed_groups: list[tuple[int, Any]] = []
            for gid_text, uuids in belongs.items():
                try:
                    gid = int(str(gid_text).strip())
                except (TypeError, ValueError):
                    self.ctx.logger.warning(f"img: ignoring invalid group id: {gid_text!r}")
                    continue
                parsed_groups.append((gid, uuids))
            for gid, uuids in sorted(parsed_groups, key=lambda item: item[0]):
                if not isinstance(uuids, list):
                    continue
                group_list = self._belongs.setdefault(gid, [])
                for item in uuids:
                    if not _is_safe_uuid(item):
                        self.ctx.logger.warning(
                            f"img: ignoring unsafe image id in belongs: {item!r}"
                        )
                        continue
                    if item not in group_list:
                        group_list.append(item)
                    group_ids = self._uuid_groups.setdefault(item, [])
                    if gid not in group_ids:
                        group_ids.append(gid)

        self._known_uuids = (
            set(self._image_size)
            | set(self._uuid_name)
            | set(self._uuid_groups)
            | set(self._default_images)
        )

    def _save(self) -> None:
        data: dict[str, Any] = {
            "default_images": list(self._default_images),
            "image_size": {
                key: int(self._image_size[key])
                for key in sorted(self._image_size)
                if self._size(key) > 0
            },
            "name": {
                key: self._uuid_name[key]
                for key in sorted(self._uuid_name)
                if self._size(key) > 0 and self._uuid_name[key]
            },
            "belongs": {},
        }
        belongs: dict[str, list[str]] = {}
        for gid in sorted(self._belongs):
            entries = [item for item in self._belongs[gid] if self._size(item) > 0]
            if entries:
                belongs[str(gid)] = entries
        data["belongs"] = belongs
        self.ctx.save_config(data, "img.json")

    def _size(self, uuid: str) -> int:
        return int(self._image_size.get(uuid, 0) or 0)

    def _group_uuids(self, group_id: int) -> list[str]:
        return list(self._belongs.get(int(group_id), []))

    def _find_uuid_by_name(self, group_id: int, name: str) -> str | None:
        for item in self._group_uuids(group_id):
            if self._uuid_name.get(item) == name:
                return item
        return None

    def _find_default_by_name(self, name: str) -> str | None:
        for item in self._default_images:
            if self._uuid_name.get(item) == name:
                return item
        return None

    def _remove_uuid(self, uuid: str) -> None:
        self._uuid_name.pop(uuid, None)
        for gid in list(self._uuid_groups.pop(uuid, [])):
            entries = self._belongs.get(gid)
            if entries is None:
                continue
            while uuid in entries:
                entries.remove(uuid)
            if not entries:
                self._belongs.pop(gid, None)
        self._image_size[uuid] = 0
        self._known_uuids.discard(uuid)

    def _image_path(self, uuid: str, index: int) -> Path | None:
        if not _is_safe_uuid(uuid):
            return None
        return self._mt_dir / uuid / str(int(index))

    # --------------------------------------------------------------- helpers
    async def _is_group_member(self, group_id: int, user_id: int) -> bool:
        bot = self.ctx.bot
        try:
            if hasattr(bot, "is_group_member"):
                if await bot.is_group_member(int(group_id), int(user_id)):
                    return True
            if hasattr(bot, "get_group_member_info"):
                info = await bot.get_group_member_info(int(group_id), int(user_id))
                return isinstance(info, dict)
            response = await bot.call(
                "get_group_member_info",
                {"group_id": int(group_id), "user_id": int(user_id)},
            )
            if isinstance(response, dict):
                return isinstance(response.get("data"), dict)
            return False
        except Exception as exc:
            self.ctx.logger.warning(
                f"img: membership check for group {group_id} user {user_id} failed: {exc}"
            )
            return False

    async def _is_op(self, user_id: int) -> bool:
        try:
            return bool(self.ctx.bot.is_op(int(user_id)))
        except Exception:
            return False

    async def _is_group_admin(self, group_id: int, user_id: int) -> bool:
        bot = self.ctx.bot
        try:
            if hasattr(bot, "is_group_admin"):
                return bool(await bot.is_group_admin(int(group_id), int(user_id)))
            response = await bot.call(
                "get_group_member_info",
                {"group_id": int(group_id), "user_id": int(user_id)},
            )
            data = response.get("data") if isinstance(response, dict) else None
            return isinstance(data, dict) and str(data.get("role", "member")) != "member"
        except Exception as exc:
            self.ctx.logger.warning(
                f"img: admin check for group {group_id} user {user_id} failed: {exc}"
            )
            return False

    async def _mark_read(self, meta: MsgMeta) -> None:
        try:
            await self.ctx.bot.call("mark_msg_as_read", {"message_id": meta.message_id})
        except Exception as exc:
            self.ctx.logger.warning(f"img: mark_msg_as_read failed: {exc}")

    async def _inject(self, payload: dict[str, Any]) -> None:
        try:
            # Listing (and "name all") renders through the forward generator.
            # Blocking the user-facing `转发` trigger must not break these img
            # commands, so exempt only that internal renderer for this message.
            await self.ctx.bot.inject_message(payload, policy_exempt=("forwardgenerator",))
        except Exception as exc:
            self.ctx.logger.warning(f"img: forwardgenerator injection failed: {exc}")

    # -------------------------------------------------------------- commands
    async def _process_command(self, text: str, meta: MsgMeta) -> bool:
        if text == "美图 帮助":
            await self.ctx.bot.send(HELP_MESSAGE, meta)
            return True
        if text.startswith("美图 列表"):
            await self._cmd_list(text[len("美图 列表") :], meta)
            return True
        if text.startswith("美图 搜索"):
            await self._cmd_search(text[len("美图 搜索") :], meta)
            return True
        if text.startswith("美图 加入 "):
            body = text[len("美图 加入 ") :]
            if meta.message_type == "group":
                name = self._name_token(body)
                await self._process_add_images(body, name, int(meta.group_id), meta)
                return True
            if meta.message_type == "private":
                name, group_id = self._parse_private_add(body)
                await self._process_add_images(body, name, group_id, meta)
                return True
            return False
        if text.startswith("美图 删除 "):
            body = text[len("美图 删除 ") :]
            if meta.message_type == "group":
                name, index = self._parse_group_delete(body)
                await self._process_del_images(name, int(meta.group_id), index, meta)
                return True
            if meta.message_type == "private":
                name, group_id, index = self._parse_private_delete(body)
                await self._process_del_images(name, group_id, index, meta)
                return True
            return False
        return False

    @staticmethod
    def _name_token(body: str) -> str:
        parts = body.split(None, 1)
        name = parts[0] if parts else ""
        return name.split("[CQ:", 1)[0]

    def _parse_private_add(self, body: str) -> tuple[str, int]:
        tokens = body.split()
        if not tokens:
            return "", 0
        first = tokens[0]
        if len(tokens) < 2:
            return first.split("[CQ:", 1)[0], 0
        second = tokens[1]
        gid_second = _parse_leading_uint(second)
        # The C++ parser reads "<name> <groupid>", while its help text
        # advertises "<groupid> <name>".  Accept both unambiguous orders.
        if _is_ascii_uint_token(second) or (
            gid_second is not None and not _is_ascii_uint_token(first)
        ):
            return first.split("[CQ:", 1)[0], gid_second or 0
        if _is_ascii_uint_token(first):
            return second.split("[CQ:", 1)[0], int(first)
        gid_first = _parse_leading_uint(first)
        if gid_first is not None:
            return second.split("[CQ:", 1)[0], gid_first
        return first.split("[CQ:", 1)[0], 0

    def _parse_group_delete(self, body: str) -> tuple[str, str]:
        tokens = body.split()
        name = tokens[0].split("[CQ:", 1)[0] if tokens else ""
        index = tokens[1] if len(tokens) >= 2 else ""
        return name, index

    def _parse_private_delete(self, body: str) -> tuple[str, int, str]:
        tokens = body.split()
        if not tokens:
            return "", 0, ""
        first = tokens[0]
        if len(tokens) < 2:
            return first.split("[CQ:", 1)[0], 0, ""
        second = tokens[1]
        index = tokens[2] if len(tokens) >= 3 else ""
        gid_second = _parse_leading_uint(second)
        if _is_ascii_uint_token(second) or (
            gid_second is not None and not _is_ascii_uint_token(first)
        ):
            return first.split("[CQ:", 1)[0], gid_second or 0, index
        if _is_ascii_uint_token(first):
            return second.split("[CQ:", 1)[0], int(first), index
        gid_first = _parse_leading_uint(first)
        if gid_first is not None:
            return second.split("[CQ:", 1)[0], gid_first, index
        return first.split("[CQ:", 1)[0], 0, index

    def _parse_private_request(self, text: str) -> tuple[str, int, str] | None:
        tokens = text.strip().split()
        if len(tokens) < 2:
            return None
        first, second = tokens[0], tokens[1]
        if _is_ascii_uint_token(second):
            name, group_id = first, int(second)
        elif _is_ascii_uint_token(first):
            name, group_id = second, int(first)
        else:
            return None
        if group_id == 0:
            return None
        index = tokens[2] if len(tokens) >= 3 else ""
        if not name:
            return None
        return name, group_id, index

    async def _cmd_list(self, body: str, meta: MsgMeta) -> None:
        uid = int(meta.user_id)
        group_id = int(meta.group_id)
        if meta.message_type != "group":
            group_id = int(my_string_to_uint64(body))
            if not await self._is_op(uid) and not await self._is_group_member(group_id, uid):
                await self.ctx.bot.send(f"用户 {uid} 不在群 {group_id} 内", meta)
                return

        uuids = self._group_uuids(group_id) + list(self._default_images)
        parts: list[str] = []
        entries: list[tuple[str, int]] = []
        count = 0
        total = 0
        for item in uuids:
            name = self._uuid_name.get(item)
            if not name:
                continue
            size = self._size(item)
            parts.append(f"{name:<10} ({size})\n")
            entries.append((name, size))
            count += 1
            total += size
            if count % 30 == 0 and count != len(uuids):
                parts.append("结束合并\n")
                parts.append(f"{self.ctx.bot.qq} 合并行\n")
        if count == 0:
            await self.ctx.bot.send("本群暂无美图", meta)
            return

        bot_qq = self.ctx.bot.qq
        if count > self.LIST_ALBUMS_PER_CARD:
            await self._send_paged_list(entries, len(uuids), total, group_id, meta)
            return
        message = (
            "转发\n"
            + f"{bot_qq} 共 {len(uuids)} 类 {total} 张\n"
            + f"{bot_qq} 合并行\n"
            + "".join(parts)
            + "结束合并\n"
        )
        await self._inject(
            {
                "post_type": "message",
                "message": message,
                "message_type": meta.message_type,
                "message_id": meta.message_id,
                "user_id": meta.user_id,
                "group_id": group_id,
            }
        )

    async def _send_paged_list(
        self,
        entries: list[tuple[str, int]],
        total_classes: int,
        total_images: int,
        group_id: int,
        meta: MsgMeta,
    ) -> None:
        bot_qq = self.ctx.bot.qq
        capacity = self.LIST_ALBUMS_PER_CARD
        pages = [entries[index : index + capacity] for index in range(0, len(entries), capacity)]
        for page_no, page_entries in enumerate(pages, 1):
            parts: list[str] = []
            for index, (name, size) in enumerate(page_entries, 1):
                parts.append(f"{name:<10} ({size})\n")
                if index % self.LIST_ALBUMS_PER_NODE == 0 and index != len(page_entries):
                    parts.append("结束合并\n")
                    parts.append(f"{bot_qq} 合并行\n")
            message = (
                "转发\n"
                + f"{bot_qq} 共 {total_classes} 类 {total_images} 张（第 {page_no}/{len(pages)} 页）\n"
                + f"{bot_qq} 合并行\n"
                + "".join(parts)
                + "结束合并\n"
            )
            await self._inject(
                {
                    "post_type": "message",
                    "message": message,
                    "message_type": meta.message_type,
                    "message_id": meta.message_id,
                    "user_id": meta.user_id,
                    "group_id": group_id,
                }
            )

    async def _cmd_search(self, body: str, meta: MsgMeta) -> None:
        uid = int(meta.user_id)
        group_id = int(meta.group_id)
        keyword = trim(body)
        if meta.message_type != "group":
            tokens = keyword.split(None, 1)
            if not tokens:
                await self.ctx.bot.send("请提供群号和关键词", meta)
                return
            group_id = int(my_string_to_uint64(tokens[0]))
            if not await self._is_op(uid) and not await self._is_group_member(group_id, uid):
                await self.ctx.bot.send(f"用户 {uid} 不在群 {group_id} 内", meta)
                return
            keyword = tokens[1].strip() if len(tokens) > 1 else ""

        uuids = self._group_uuids(group_id) + list(self._default_images)
        matched: list[tuple[str, float]] = []
        for item in uuids:
            name = self._uuid_name.get(item)
            if not name:
                continue
            score = similarity(name, keyword)
            if score > 0.51:
                matched.append((name, score))
        if not matched:
            await self.ctx.bot.send("未找到匹配的美图", meta)
            return

        def compare(left: tuple[str, float], right: tuple[str, float]) -> int:
            if abs(left[1] - right[1]) < 0.1:
                left_secondary = similarity(keyword, left[0])
                right_secondary = similarity(keyword, right[0])
                if left_secondary > right_secondary:
                    return -1
                if left_secondary < right_secondary:
                    return 1
                return 0
            if left[1] > right[1]:
                return -1
            if left[1] < right[1]:
                return 1
            return 0

        matched.sort(key=cmp_to_key(compare))
        text = "".join(f"{name:<10}\n" for name, _score in matched)
        await self.ctx.bot.send(text, meta)

    async def _process_add_images(
        self, message: str, name: str, group_id: int, meta: MsgMeta
    ) -> None:
        uid = int(meta.user_id)
        if not name:
            await self.ctx.bot.send("名称不能为空", meta)
            return
        if not await self._is_group_member(group_id, uid):
            await self.ctx.bot.send(f"用户 {uid} 不在群 {group_id} 内", meta)
            return
        if "[CQ:image," not in message:
            self._pending_add[uid] = (int(group_id), name)
            await self.ctx.bot.send("图来！", meta)
            return
        await self._add_images(message, name, group_id, meta)
        self.ctx.logger.info(f"美图 {name} add by {uid}")

    async def _add_images(self, message: str, name: str, group_id: int, meta: MsgMeta) -> None:
        async with self._lock:
            existing = self._find_uuid_by_name(group_id, name)
            created = existing is None
            if existing is None:
                generated = str(uuid_module.uuid4())
                while generated in self._known_uuids:
                    generated = str(uuid_module.uuid4())
                uuid = generated
                self._uuid_name[uuid] = name
                self._belongs.setdefault(group_id, []).append(uuid)
                self._uuid_groups.setdefault(uuid, []).append(group_id)
                self._image_size[uuid] = 0
                self._known_uuids.add(uuid)
            else:
                uuid = existing

            try:
                urls = extract_image_urls(message)
            except ValueError:
                urls = []
            if not urls:
                if created:
                    self._remove_uuid(uuid)
                self._save()
                await self.ctx.bot.send("数据有误，请重试", meta)
                return

            count = 0
            failed = False
            directory = self._mt_dir / uuid
            directory.mkdir(parents=True, exist_ok=True)
            for url in urls:
                index = self._size(uuid)
                target = directory / str(index)
                temporary = directory / f".{index}.{uuid_module.uuid4().hex}.part"
                try:
                    await self.ctx.http.download(url, temporary)
                    os.replace(temporary, target)
                except asyncio.CancelledError:
                    try:
                        temporary.unlink()
                    except OSError:
                        pass
                    raise
                except Exception as exc:
                    try:
                        temporary.unlink()
                    except OSError:
                        pass
                    self.ctx.logger.warning(f"img: download failed for {url}: {exc}")
                    failed = True
                    break
                self._image_size[uuid] = index + 1
                count += 1

            if count == 0 and created:
                self._remove_uuid(uuid)
                if directory.exists() and _is_safe_uuid(uuid):
                    shutil.rmtree(directory, ignore_errors=True)
            self._save()
            if failed:
                await self.ctx.bot.send("图片下载失败，请重试", meta)
                return
            if count > 1:
                await self.ctx.bot.send(f"已加入 {count} 张至 {name}", meta)
            elif count == 1:
                await self.ctx.bot.send(f"已加入 {name}", meta)
            else:
                await self.ctx.bot.send("数据有误，请重试", meta)

    async def _process_del_images(
        self, name: str, group_id: int, index: str, meta: MsgMeta
    ) -> None:
        uid = int(meta.user_id)
        if not name:
            await self.ctx.bot.send("名称不能为空", meta)
            return
        if not await self._is_group_member(group_id, uid):
            await self.ctx.bot.send(f"用户 {uid} 不在群 {group_id} 内", meta)
            return
        if not await self._is_op(uid) and not await self._is_group_admin(group_id, uid):
            await self.ctx.bot.send("只有管理员才能删除美图", meta)
            return
        await self._del_images(name, group_id, index, meta)
        self.ctx.logger.info(f"美图 {name} del by {uid}")

    async def _del_images(self, name: str, group_id: int, index: str, meta: MsgMeta) -> None:
        async with self._lock:
            uuid = self._find_uuid_by_name(group_id, name)
            if uuid is None:
                await self.ctx.bot.send("图集不存在", meta)
                return

            if index == "all":
                directory = self._mt_dir / uuid
                if directory.exists() and _is_safe_uuid(uuid):
                    shutil.rmtree(directory, ignore_errors=True)
                self._remove_uuid(uuid)
                self._save()
                await self.ctx.bot.send(f"已删除全部 {name} 图片", meta)
                return
            if index == "":
                await self.ctx.bot.send("请提供要删除的图片索引，或使用'all'删除全部图片", meta)
                return

            parsed = _parse_leading_int(index)
            if parsed is None:
                await self.ctx.bot.send("索引无效", meta)
                return
            index_num = parsed - 1
            directory = self._mt_dir / uuid
            if not directory.is_dir():
                await self.ctx.bot.send("图集不存在", meta)
                return

            size = self._size(uuid)
            if size == 0:
                await self.ctx.bot.send("图集为空", meta)
                return
            if index_num < 0 or index_num >= size:
                await self.ctx.bot.send("索引超出范围", meta)
                return

            try:
                (directory / str(index_num)).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                self.ctx.logger.warning(f"img: failed to delete image file: {exc}")
            for current in range(index_num + 1, size):
                source = directory / str(current)
                target = directory / str(current - 1)
                if not source.exists():
                    self.ctx.logger.warning(f"img: missing image file {source}")
                    continue
                try:
                    os.replace(source, target)
                except OSError as exc:
                    self.ctx.logger.warning(f"img: failed to renumber image: {exc}")

            self._image_size[uuid] = size - 1
            if self._image_size[uuid] <= 0:
                self._remove_uuid(uuid)
            self._save()
            await self.ctx.bot.send(f"已删除图集 {name} 编号 {index}", meta)

    # ------------------------------------------------------------------ get
    async def _handle_get(self, text: str, meta: MsgMeta) -> None:
        uid = int(meta.user_id)
        if meta.message_type == "private":
            parsed = self._parse_private_request(text)
            if parsed is None:
                return
            name, group_id, index = parsed
            if not await self._is_group_member(group_id, uid):
                return
        else:
            tokens = text.split()
            if not tokens:
                return
            name = tokens[0]
            index = tokens[1] if len(tokens) >= 2 else ""
            group_id = int(meta.group_id)
        if not name:
            return

        group_uuid = self._find_uuid_by_name(group_id, name)
        default_uuid = self._find_default_by_name(name)
        size1 = 0
        if group_uuid is not None and default_uuid is not None:
            size1 = self._size(group_uuid)
            total = size1 + self._size(default_uuid)
        elif group_uuid is not None:
            size1 = self._size(group_uuid)
            total = size1
        elif default_uuid is not None:
            total = self._size(default_uuid)
        else:
            return

        await self._mark_read(meta)
        if index == "all":
            entries: list[Path] = []
            for current in range(total):
                if current < size1:
                    uuid = group_uuid
                    local_index = current
                else:
                    uuid = default_uuid
                    local_index = current - size1
                if uuid is None:
                    continue
                path = self._image_path(uuid, local_index)
                if path is not None and path.is_file():
                    entries.append(path)
                else:
                    self.ctx.logger.warning(f"img: missing image resource for {uuid}/{local_index}")
            if not entries:
                await self.ctx.bot.send("图片不存在", meta)
                return
            bot_qq = self.ctx.bot.qq
            estimated_nodes = len(entries) + (len(entries) + self.ALL_IMAGES_PER_NODE - 1) // (
                self.ALL_IMAGES_PER_NODE
            )
            if estimated_nodes > self.MAX_FORWARD_NODES:
                await self._send_paged_all(entries, meta)
                self.ctx.logger.info(f"美图 {name} all by {uid}")
                return
            lines = ["转发\n"]
            emitted = 0
            for path in entries:
                if emitted % 10 == 0:
                    lines.append(f"{bot_qq} 第 {emitted + 1} 张\n")
                lines.append(f"{bot_qq} [CQ:image,file=file://{path.resolve()},id=40000]\n")
                emitted += 1
            await self._inject(
                {
                    "post_type": "message",
                    "message": "".join(lines),
                    "message_type": meta.message_type,
                    "message_id": meta.message_id,
                    "user_id": meta.user_id,
                    "group_id": meta.group_id,
                }
            )
            self.ctx.logger.info(f"美图 {name} all by {uid}")
            return

        if not index:
            index_num = _randbelow(total) + 1 if total > 0 else 1
        else:
            parsed_index = _parse_leading_int(index)
            if parsed_index is None or parsed_index == 0:
                return
            index_num = parsed_index
        current = index_num - 1
        if current < 0 or current >= total:
            await self.ctx.bot.send(f"索引越界！(1~{total})", meta)
            return
        if current < size1:
            uuid = group_uuid
            local_index = current
        else:
            uuid = default_uuid
            local_index = current - size1
        path = self._image_path(uuid, local_index) if uuid is not None else None
        if path is None or not path.is_file():
            await self.ctx.bot.send("图片不存在", meta)
            return
        await self.ctx.bot.send(_image_cq(path), meta)
        self.ctx.logger.info(f"img at group {meta.group_id}")

    async def _send_paged_all(self, entries: list[Path], meta: MsgMeta) -> None:
        """Group large all-album sends into bounded forward cards."""

        bot_qq = self.ctx.bot.qq
        blocks = [
            entries[index : index + self.ALL_IMAGES_PER_NODE]
            for index in range(0, len(entries), self.ALL_IMAGES_PER_NODE)
        ]
        for page_start in range(0, len(blocks), self.MAX_FORWARD_NODES):
            page_blocks = blocks[page_start : page_start + self.MAX_FORWARD_NODES]
            lines = ["转发\n"]
            for block_offset, block in enumerate(page_blocks):
                first_index = (page_start + block_offset) * self.ALL_IMAGES_PER_NODE + 1
                lines.append(f"{bot_qq} 合并行\n")
                lines.append(f"第 {first_index} 张\n")
                for path in block:
                    lines.append(f"[CQ:image,file=file://{path.resolve()},id=40000]\n")
                lines.append("结束合并\n")
            await self._inject(
                {
                    "post_type": "message",
                    "message": "".join(lines),
                    "message_type": meta.message_type,
                    "message_id": meta.message_id,
                    "user_id": meta.user_id,
                    "group_id": meta.group_id,
                }
            )

    # -------------------------------------------------------------- message
    def check(self, message: str, meta: MsgMeta | None = None) -> bool:
        """Port of ``img::check``; kept for parity with the C++ plugin."""

        uid = int(meta.user_id) if meta is not None else 0
        if uid in self._pending_add:
            return True
        normalized = trim(message)
        if normalized.startswith("美图 "):
            return True
        if meta is not None and meta.message_type == "private":
            return self._parse_private_request(normalized) is not None
        return True

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text or ""
        uid = int(meta.user_id)
        # Our own forwardgenerator text is re-injected into the pipeline.  Do
        # not treat it as album input (it may contain [CQ:image,...] lines).
        if text.startswith("转发") and ("\n" in text or "[CQ:image" in text):
            return

        if text.startswith("美图 "):
            if await self._process_command(text, meta):
                return

        pending = self._pending_add.get(uid)
        if pending is not None and "[CQ:image," in text:
            group_id, name = pending
            self._pending_add.pop(uid, None)
            await self._add_images(text, name, group_id, meta)
            self.ctx.logger.info(f"美图 {name} add by {uid}")
            return
        self._pending_add.pop(uid, None)
        await self._handle_get(text, meta)

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return "美图： 美图 帮助 - 列出所有美图命令"


PLUGIN = Img
