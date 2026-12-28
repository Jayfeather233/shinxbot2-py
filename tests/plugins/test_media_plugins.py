from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import random
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import pytest
from PIL import Image, ImageDraw

from shinxbot.cq import expand_string_to_message_array
from shinxbot.models import Message, MsgMeta
from shinxbot.progress import BarInfo
from shinxbot.storage import read_json, write_json
from shinxbot_plugins.bilidecode import BiliDecode, format_video_info, get_av, get_bv
from shinxbot_plugins.getJapaneseImage import DEFAULT_ENDPOINT, ERROR_TEXT, JapaneseImage
from shinxbot_plugins.httpcats import HttpCats, parse_status_code
from shinxbot_plugins.img import HELP_MESSAGE as IMG_HELP
from shinxbot_plugins.img import Img, extract_image_urls
from shinxbot_plugins.img_fun import (
    HELP_MESSAGE as IMG_FUN_HELP,
)
from shinxbot_plugins.img_fun import (
    ImgFun,
    Operation,
    build_random_canvas,
    kaleidoscope_symmetry,
    make_rotation_frames,
    mirror_image,
    parse_command,
    process_image_file,
)
from shinxbot_plugins.ocr import Ocr, extract_image_url, ocr_to_string
from shinxbot_plugins.random_color import (
    INVALID_COLOR_TEXT,
    RandomColor,
    parse_requested_color,
    render_color_card,
)

# ---------------------------------------------------------------------------
# Fakes and synthetic media helpers
# ---------------------------------------------------------------------------


def path_from_url(url: str) -> Path:
    raw = url[len("file://") :] if url.startswith("file://") else url
    parsed = urlparse(url)
    if parsed.scheme == "file" and parsed.netloc and not parsed.path:
        # Legacy raw Windows path form: file://C:\dir\image.png
        return Path(unquote(raw))
    path = unquote(parsed.path)
    if os.name == "nt" and re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return Path(path) if path else Path(unquote(raw))


def cq_file_paths(text: str) -> list[Path]:
    return [
        path_from_url("file://" + match.group(1))
        for match in re.finditer(r"file=file://([^,\]]+)", text)
    ]


class FakeLogger:
    def __init__(self) -> None:
        self.entries: list[tuple[str, str]] = []

    def info(self, message: str) -> None:
        self.entries.append(("info", str(message)))

    def warning(self, message: str) -> None:
        self.entries.append(("warning", str(message)))

    def error(self, message: str) -> None:
        self.entries.append(("error", str(message)))

    def messages(self) -> list[str]:
        return [text for _level, text in self.entries]


class FakeBot:
    def __init__(self) -> None:
        self.qq = 10000
        self.ops: set[int] = set()
        self.members: set[tuple[int, int]] = set()
        self.roles: dict[tuple[int, int], str] = {}
        self.sent: list[tuple[str, MsgMeta]] = []
        self.calls: list[tuple[str, Any]] = []
        self.injected: list[dict[str, Any]] = []
        self.responses: dict[str, Any] = {}
        self.captured_files: list[tuple[Path, bytes]] = []

    async def send(self, text: str, meta: MsgMeta) -> Any:
        text = str(text)
        self.sent.append((text, meta))
        for path in cq_file_paths(text):
            if path.is_file():
                self.captured_files.append((path, path.read_bytes()))
        return {"status": "ok", "retcode": 0, "data": {"message_id": 1}}

    async def call(self, action: str, payload: Any = None) -> Any:
        self.calls.append((action, payload))
        value = self.responses.get(action)
        if callable(value):
            value = value(payload)
        if inspect.isawaitable(value):
            value = await value
        if isinstance(value, BaseException):
            raise value
        if value is None:
            if action == "get_group_member_info" and isinstance(payload, dict):
                key = (
                    int(payload.get("group_id", 0)),
                    int(payload.get("user_id", 0)),
                )
                if key in self.roles:
                    return {
                        "status": "ok",
                        "retcode": 0,
                        "data": {
                            "user_id": key[1],
                            "group_id": key[0],
                            "role": self.roles[key],
                        },
                    }
                return {"status": "failed", "retcode": 1, "data": None}
            return {"status": "ok", "retcode": 0, "data": None}
        return value

    async def inject_message(self, payload: dict[str, Any], **kwargs: Any) -> None:
        self.injected.append(payload)

    def is_op(self, user_id: int) -> bool:
        return int(user_id) in self.ops

    async def is_group_member(self, group_id: int, user_id: int) -> bool:
        return (int(group_id), int(user_id)) in self.members

    async def is_group_admin(self, group_id: int, user_id: int) -> bool:
        return self.roles.get((int(group_id), int(user_id))) in {"admin", "owner"}

    def last_text(self) -> str:
        return self.sent[-1][0]

    def clear(self) -> None:
        self.sent.clear()
        self.calls.clear()
        self.injected.clear()
        self.captured_files.clear()


class FakeHttp:
    def __init__(self) -> None:
        self.downloads: dict[str, bytes] = {}
        self.download_errors: dict[str, BaseException] = {}
        self.get_responses: dict[str, Any] = {}
        self.get_errors: dict[str, BaseException] = {}
        self.downloaded: list[tuple[str, Path, dict[str, Any]]] = []
        self.gets: list[tuple[str, dict[str, Any]]] = []

    def _lookup(self, table: dict[str, Any], url: str) -> Any:
        if url in table:
            return table[url]
        for key, value in table.items():
            if key.endswith("*") and url.startswith(key[:-1]):
                return value
            if key.startswith("*") and url.endswith(key[1:]):
                return value
        return None

    async def download(self, url: str, destination: str | Path, **kwargs: Any) -> Path:
        target = Path(destination)
        self.downloaded.append((url, target, dict(kwargs)))
        error = self._lookup(self.download_errors, url)
        if isinstance(error, BaseException):
            raise error
        data = self._lookup(self.downloads, url)
        if data is None:
            raise RuntimeError(f"unexpected download: {url}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    async def get(self, url: str, **kwargs: Any) -> str:
        self.gets.append((url, dict(kwargs)))
        error = self._lookup(self.get_errors, url)
        if isinstance(error, BaseException):
            raise error
        response = self._lookup(self.get_responses, url)
        if response is None:
            raise RuntimeError(f"unexpected GET: {url}")
        if callable(response):
            response = response(url)
        if isinstance(response, BaseException):
            raise response
        return response


class FakeCtx:
    def __init__(
        self,
        root: Path,
        name: str,
        bot: FakeBot | None = None,
        http: FakeHttp | None = None,
    ) -> None:
        self.root = Path(root)
        self.name = name
        self.resource_root = self.root / "resource"
        self.resource_dir = self.resource_root / name
        self.download_dir = self.resource_root / "download"
        self.config_dir = self.root / "config" / "plugins" / name
        self.data_dir = self.root / "data" / "plugins" / name
        for directory in (
            self.resource_dir,
            self.download_dir,
            self.config_dir,
            self.data_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.bot = bot or FakeBot()
        self.http = http or FakeHttp()
        self.logger = FakeLogger()
        self.backups: list[tuple[Path, str, str]] = []
        self.bars: dict[int, BarInfo] = {}
        self.registered = 0
        self.unregistered = 0

    def config_path(self, *parts: str) -> Path:
        return self.config_dir.joinpath(*parts)

    def data_path(self, *parts: str) -> Path:
        return self.data_dir.joinpath(*parts)

    def load_config(self, default: Any, filename: str = "config.json") -> Any:
        return read_json(self.config_path(filename), default, create_default=True)

    def save_config(self, data: Any, filename: str = "config.json", *, pretty: bool = True) -> None:
        write_json(self.config_path(filename), data, pretty=pretty)

    def backup_add(self, path: str | Path, *, rele_path: str = "", password: str = "") -> None:
        self.backups.append((Path(path), rele_path, password))

    def progress_register(self, desc: str, progress: float = 0.0) -> BarInfo:
        bar = BarInfo(progress, desc)
        self.bars[id(bar)] = bar
        self.registered += 1
        return bar

    def progress_unregister(self, bar: BarInfo) -> None:
        if self.bars.pop(id(bar), None) is not None:
            self.unregistered += 1


async def make_plugin(
    plugin_cls: Any,
    root: Path,
    name: str | None = None,
    *,
    bot: FakeBot | None = None,
    http: FakeHttp | None = None,
) -> tuple[Any, FakeCtx]:
    ctx = FakeCtx(root, name or plugin_cls.name, bot, http)
    plugin = plugin_cls(ctx)
    await plugin.setup()
    return plugin, ctx


def make_message(
    text: str,
    *,
    message_type: str = "group",
    uid: int = 20001,
    gid: int = 30001,
    mid: int = 42,
    segments: list[dict[str, Any]] | None = None,
) -> Message:
    meta = MsgMeta(message_type, uid, gid, mid)
    return Message(
        text=text,
        meta=meta,
        segments=(segments if segments is not None else expand_string_to_message_array(text)),
        raw={},
    )


def png_bytes(color: tuple[int, int, int] = (255, 0, 0), size: tuple[int, int] = (32, 32)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def pattern_image(size: tuple[int, int] = (8, 8)) -> Image.Image:
    image = Image.new("RGBA", size)
    pixels = image.load()
    assert pixels is not None
    for y in range(size[1]):
        for x in range(size[0]):
            pixels[x, y] = (x * 31 % 256, y * 47 % 256, (x + y) * 13 % 256, 255)
    return image


def pattern_png(size: tuple[int, int] = (8, 8)) -> bytes:
    buffer = io.BytesIO()
    pattern_image(size).save(buffer, format="PNG")
    return buffer.getvalue()


def animated_gif(size: tuple[int, int] = (24, 24), duration: int = 50) -> bytes:
    frames: list[Image.Image] = []
    for index in range(2):
        frame = Image.new("RGBA", size, (0, 255, 0, 255))
        draw = ImageDraw.Draw(frame)
        fill = (255, 0, 0, 255) if index == 0 else (0, 0, 255, 255)
        draw.ellipse((0, 0, size[0] - 1, size[1] - 1), fill=fill)
        frames.append(frame)
    buffer = io.BytesIO()
    frames[0].save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[duration, duration],
        loop=0,
        disposal=2,
    )
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# img
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_img_defaults_help_backup_and_empty_list(tmp_path: Path):
    plugin, ctx = await make_plugin(Img, tmp_path)
    config_file = ctx.config_path("img.json")
    assert config_file.is_file()
    assert read_json(config_file) == {
        "default_images": [],
        "image_size": {},
        "name": {},
        "belongs": {},
    }
    assert ctx.backups == [(ctx.resource_root / "mt", "resource/mt/", "")]
    assert (ctx.resource_root / "mt").is_dir()
    assert await plugin.help(None) == "美图： 美图 帮助 - 列出所有美图命令"

    await plugin.on_message(make_message("美图 帮助"), make_message("x").meta)
    assert ctx.bot.last_text() == IMG_HELP
    assert "美图 加入 groupid xxx" in IMG_HELP
    assert "美图 搜索 groupid 关键词" in IMG_HELP

    ctx.bot.clear()
    await plugin.on_message(make_message("美图 列表"), make_message("x").meta)
    assert ctx.bot.last_text() == "本群暂无美图"
    assert ctx.bot.injected == []
    assert await plugin.reload_state(None) is True


@pytest.mark.asyncio
async def test_img_add_get_list_search_and_all_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    plugin, ctx = await make_plugin(Img, tmp_path)
    ctx.bot.members.add((30001, 20001))
    red, blue = png_bytes((255, 0, 0)), png_bytes((0, 0, 255))
    url1, url2 = "https://images.test/red.png", "https://images.test/blue.png"
    ctx.http.downloads[url1] = red
    ctx.http.downloads[url2] = blue
    command = (
        "美图 加入 猫 "
        f"[CQ:image,file=a.png,url={url1},id=40000]"
        f"[CQ:image,file=b.png,url={url2},id=40000]"
    )
    group_meta = MsgMeta("group", 20001, 30001, 42)
    await plugin.on_message(make_message(command), group_meta)
    assert ctx.bot.last_text() == "已加入 2 张至 猫"
    meta = read_json(ctx.config_path("img.json"))
    assert meta["default_images"] == []
    assert len(meta["name"]) == 1
    atlas_uuid, atlas_name = next(iter(meta["name"].items()))
    assert atlas_name == "猫"
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", atlas_uuid)
    assert meta["image_size"] == {atlas_uuid: 2}
    assert meta["belongs"] == {"30001": [atlas_uuid]}
    atlas_dir = ctx.resource_root / "mt" / atlas_uuid
    assert (atlas_dir / "0").read_bytes() == red
    assert (atlas_dir / "1").read_bytes() == blue
    assert not list(atlas_dir.glob("*.part"))

    # Explicit index.
    ctx.bot.clear()
    await plugin.on_message(make_message("猫 2"), group_meta)
    message = ctx.bot.last_text()
    assert message.startswith("[CQ:image,file=file://")
    assert message.endswith(",id=40000]")
    assert cq_file_paths(message) == [(atlas_dir / "1").resolve()]
    assert ctx.bot.captured_files[-1][1] == blue
    assert ("mark_msg_as_read", {"message_id": 42}) in ctx.bot.calls

    # Random index uses the injectable RNG helper.
    import shinxbot_plugins.img as img_module

    ctx.bot.clear()
    monkeypatch.setattr(img_module, "_randbelow", lambda n: 0)
    await plugin.on_message(make_message("猫"), group_meta)
    assert ctx.bot.captured_files[-1][1] == red
    ctx.bot.clear()
    monkeypatch.setattr(img_module, "_randbelow", lambda n: 1)
    await plugin.on_message(make_message("猫"), group_meta)
    assert ctx.bot.captured_files[-1][1] == blue

    # Index errors and ignored zero/non-numeric indexes.
    ctx.bot.clear()
    await plugin.on_message(make_message("猫 3"), group_meta)
    assert ctx.bot.last_text() == "索引越界！(1~2)"
    for invalid in ("猫 0", "猫 abc"):
        ctx.bot.sent.clear()
        await plugin.on_message(make_message(invalid), group_meta)
        assert ctx.bot.sent == []

    # 美图 列表 is passed to forwardgenerator rather than sent directly.
    ctx.bot.clear()
    await plugin.on_message(make_message("美图 列表"), group_meta)
    assert ctx.bot.sent == []
    assert len(ctx.bot.injected) == 1
    payload = ctx.bot.injected[0]
    assert payload["post_type"] == "message"
    assert payload["message_type"] == "group"
    assert payload["group_id"] == 30001
    assert payload["user_id"] == 20001
    assert payload["message_id"] == 42
    assert payload["message"].startswith("转发\n10000 共 1 类 2 张\n10000 合并行\n")
    assert f"{'猫':<10} (2)\n" in payload["message"]
    assert payload["message"].endswith("结束合并\n")

    # "all" produces the C++ forward text with per-image nodes.
    ctx.bot.clear()
    await plugin.on_message(make_message("猫 all"), group_meta)
    assert ctx.bot.sent == []
    assert len(ctx.bot.injected) == 1
    all_message = ctx.bot.injected[0]["message"]
    assert all_message.startswith("转发\n10000 第 1 张\n10000 [CQ:image,file=file://")
    assert all_message.count("[CQ:image,") == 2
    embedded = [Path(unquote(value)) for value in re.findall(r"file=file://([^,\]]+)", all_message)]
    assert embedded == [(atlas_dir / "0").resolve(), (atlas_dir / "1").resolve()]
    assert ("mark_msg_as_read", {"message_id": 42}) in ctx.bot.calls

    # Search formatting/templates.
    ctx.bot.clear()
    await plugin.on_message(make_message("美图 搜索 猫"), group_meta)
    assert ctx.bot.last_text() == f"{'猫':<10}\n"
    await plugin.on_message(make_message("美图 搜索 不存在"), group_meta)
    assert ctx.bot.last_text() == "未找到匹配的美图"


@pytest.mark.asyncio
async def test_img_private_group_syntax_and_permissions(tmp_path: Path):
    plugin, ctx = await make_plugin(Img, tmp_path)
    ctx.bot.members.add((30001, 20001))
    red, blue, green, bird, fish = (
        png_bytes((255, 0, 0)),
        png_bytes((0, 0, 255)),
        png_bytes((0, 255, 0)),
        png_bytes((100, 100, 0)),
        png_bytes((0, 100, 100)),
    )
    urls = {
        "https://images.test/red.png": red,
        "https://images.test/blue.png": blue,
        "https://images.test/green.png": green,
        "https://images.test/bird.png": bird,
        "https://images.test/fish.png": fish,
    }
    ctx.http.downloads.update(urls)
    group_meta = MsgMeta("group", 20001, 30001, 7)
    await plugin.on_message(
        make_message(
            "美图 加入 猫 "
            "[CQ:image,file=r,url=https://images.test/red.png,id=1]"
            "[CQ:image,file=b,url=https://images.test/blue.png,id=1]"
            "[CQ:image,file=g,url=https://images.test/green.png,id=1]"
        ),
        group_meta,
    )
    assert ctx.bot.last_text() == "已加入 3 张至 猫"

    private_meta = MsgMeta("private", 20001, 0, 8)

    # Private list uses "美图 列表 groupid".
    ctx.bot.clear()
    await plugin.on_message(make_message("美图 列表 30001", message_type="private"), private_meta)
    assert len(ctx.bot.injected) == 1
    payload = ctx.bot.injected[0]
    assert payload["message_type"] == "private"
    assert payload["group_id"] == 30001
    assert f"{'猫':<10} (3)\n" in payload["message"]

    # Private search uses "美图 搜索 groupid keyword".
    ctx.bot.clear()
    await plugin.on_message(
        make_message("美图 搜索 30001 猫", message_type="private"), private_meta
    )
    assert ctx.bot.last_text() == f"{'猫':<10}\n"
    await plugin.on_message(make_message("美图 搜索", message_type="private"), private_meta)
    assert ctx.bot.last_text() == "请提供群号和关键词"

    # Private get uses "name groupid index".
    ctx.bot.clear()
    await plugin.on_message(make_message("猫 30001 2", message_type="private"), private_meta)
    assert ctx.bot.captured_files[-1][1] == blue

    # Private add accepts the documented "<gid> <name>" order and the C++
    # parser's "<name> <gid>" order.
    ctx.bot.clear()
    await plugin.on_message(
        make_message(
            "美图 加入 30001 鸟 [CQ:image,file=x,url=https://images.test/bird.png,id=1]",
            message_type="private",
        ),
        private_meta,
    )
    assert ctx.bot.last_text() == "已加入 鸟"
    await plugin.on_message(
        make_message(
            "美图 加入 鱼 30001 [CQ:image,file=x,url=https://images.test/fish.png,id=1]",
            message_type="private",
        ),
        private_meta,
    )
    assert ctx.bot.last_text() == "已加入 鱼"
    meta = read_json(ctx.config_path("img.json"))
    assert set(meta["name"].values()) == {"猫", "鸟", "鱼"}
    assert len(meta["belongs"]["30001"]) == 3

    # Private list from a non-member is rejected; bot operators bypass it.
    stranger_meta = MsgMeta("private", 99999, 0, 9)
    ctx.bot.clear()
    await plugin.on_message(
        make_message("美图 列表 30001", message_type="private", uid=99999), stranger_meta
    )
    assert ctx.bot.last_text() == "用户 99999 不在群 30001 内"
    ctx.bot.ops.add(99999)
    ctx.bot.clear()
    await plugin.on_message(
        make_message("美图 列表 30001", message_type="private", uid=99999), stranger_meta
    )
    assert len(ctx.bot.injected) == 1
    # A private get from a non-member is silently ignored.
    ctx.bot.clear()
    await plugin.on_message(
        make_message("猫 30001 1", message_type="private", uid=99999), stranger_meta
    )
    assert ctx.bot.sent == []

    # Delete requires an operator or a group admin and a member author.
    ctx.bot.clear()
    await plugin.on_message(make_message("美图 删除 猫 1"), group_meta)
    assert ctx.bot.last_text() == "只有管理员才能删除美图"
    ctx.bot.roles[(30001, 20001)] = "admin"
    for command, expected in (
        ("美图 删除 猫", "请提供要删除的图片索引，或使用'all'删除全部图片"),
        ("美图 删除 猫 abc", "索引无效"),
        ("美图 删除 猫 0", "索引超出范围"),
        ("美图 删除 猫 4", "索引超出范围"),
        ("美图 删除 不存在 1", "图集不存在"),
    ):
        await plugin.on_message(make_message(command), group_meta)
        assert ctx.bot.last_text() == expected

    await plugin.on_message(make_message("美图 删除 猫 1"), group_meta)
    assert ctx.bot.last_text() == "已删除图集 猫 编号 1"
    meta = read_json(ctx.config_path("img.json"))
    cat_uuid = next(key for key, value in meta["name"].items() if value == "猫")
    cat_dir = ctx.resource_root / "mt" / cat_uuid
    assert meta["image_size"][cat_uuid] == 2
    # User-facing indexes are 1-based: index 1 removed file 0.
    assert (cat_dir / "0").read_bytes() == blue
    assert (cat_dir / "1").read_bytes() == green
    assert not (cat_dir / "2").exists()

    # Duplicate index after renumbering, and "all" cleanup.
    await plugin.on_message(make_message("美图 删除 猫 3"), group_meta)
    assert ctx.bot.last_text() == "索引超出范围"
    await plugin.on_message(make_message("美图 删除 猫 all"), group_meta)
    assert ctx.bot.last_text() == "已删除全部 猫 图片"
    meta = read_json(ctx.config_path("img.json"))
    assert cat_uuid not in meta["image_size"]
    assert cat_uuid not in meta["name"]
    assert cat_uuid not in meta["belongs"]["30001"]
    assert not cat_dir.exists()
    ctx.bot.clear()
    await plugin.on_message(make_message("美图 列表"), group_meta)
    assert len(ctx.bot.injected) == 1
    assert "鸟" in ctx.bot.injected[0]["message"]
    assert "猫" not in ctx.bot.injected[0]["message"]

    # A non-member author cannot delete.
    ctx.bot.clear()
    await plugin.on_message(
        make_message("美图 删除 鸟 all", uid=88888), MsgMeta("group", 88888, 30001, 10)
    )
    assert ctx.bot.last_text() == "用户 88888 不在群 30001 内"


@pytest.mark.asyncio
async def test_img_pending_add_flow(tmp_path: Path):
    plugin, ctx = await make_plugin(Img, tmp_path)
    ctx.bot.members.add((30001, 20001))
    ctx.http.downloads["https://images.test/dog.png"] = png_bytes((1, 2, 3))
    ctx.http.downloads["https://images.test/rabbit.png"] = png_bytes((4, 5, 6))
    meta = MsgMeta("group", 20001, 30001, 11)
    await plugin.on_message(make_message("美图 加入 狗"), meta)
    assert ctx.bot.last_text() == "图来！"
    ctx.bot.clear()
    await plugin.on_message(
        make_message("[CQ:image,file=d,url=https://images.test/dog.png,id=2]"), meta
    )
    assert ctx.bot.last_text() == "已加入 狗"
    data = read_json(ctx.config_path("img.json"))
    dog_uuid = next(key for key, value in data["name"].items() if value == "狗")
    assert (ctx.resource_root / "mt" / dog_uuid / "0").read_bytes() == png_bytes((1, 2, 3))

    # Pending state is consumed: another image without the command is not added.
    ctx.bot.clear()
    downloads_before = len(ctx.http.downloaded)
    await plugin.on_message(
        make_message("[CQ:image,file=d,url=https://images.test/dog.png,id=2]"), meta
    )
    assert ctx.bot.sent == []
    assert len(ctx.http.downloaded) == downloads_before

    # A non-image message clears pending state.
    await plugin.on_message(make_message("美图 加入 兔"), meta)
    assert ctx.bot.last_text() == "图来！"
    ctx.bot.sent.clear()
    await plugin.on_message(make_message("普通聊天"), meta)
    assert ctx.bot.sent == []
    ctx.bot.sent.clear()
    await plugin.on_message(
        make_message("[CQ:image,file=r,url=https://images.test/rabbit.png,id=2]"), meta
    )
    assert ctx.bot.sent == []
    assert "兔" not in read_json(ctx.config_path("img.json"))["name"].values()

    # A handled 美图 command leaves the pending target intact.
    await plugin.on_message(make_message("美图 加入 兔"), meta)
    ctx.bot.sent.clear()
    await plugin.on_message(make_message("美图 帮助"), meta)
    assert ctx.bot.last_text() == IMG_HELP
    ctx.bot.sent.clear()
    await plugin.on_message(
        make_message("[CQ:image,file=r,url=https://images.test/rabbit.png,id=2]"), meta
    )
    assert ctx.bot.last_text() == "已加入 兔"

    # Private pending add also works with the help-text argument order.
    ctx.bot.members.add((30002, 20001))
    ctx.http.downloads["https://images.test/cat2.png"] = png_bytes((7, 8, 9))
    private_meta = MsgMeta("private", 20001, 0, 12)
    await plugin.on_message(
        make_message("美图 加入 30002 咪", message_type="private"), private_meta
    )
    assert ctx.bot.last_text() == "图来！"
    ctx.bot.sent.clear()
    await plugin.on_message(
        make_message(
            "[CQ:image,file=c,url=https://images.test/cat2.png,id=2]",
            message_type="private",
        ),
        private_meta,
    )
    assert ctx.bot.last_text() == "已加入 咪"
    data = read_json(ctx.config_path("img.json"))
    assert "30002" in data["belongs"]
    assert "咪" in data["name"].values()


@pytest.mark.asyncio
async def test_img_malformed_paths_and_download_failures(tmp_path: Path):
    plugin, ctx = await make_plugin(Img, tmp_path)
    ctx.bot.members.add((30001, 20001))
    meta = MsgMeta("group", 20001, 30001, 13)

    # No URL in the CQ image segment.
    await plugin.on_message(make_message("美图 加入 坏 [CQ:image,file=a.png,id=1]"), meta)
    assert ctx.bot.last_text() == "数据有误，请重试"
    assert read_json(ctx.config_path("img.json"))["image_size"] == {}
    assert list((ctx.resource_root / "mt").iterdir()) == []

    # Download error: no ghost album is kept and temp files are removed.
    ctx.http.download_errors["https://images.test/fail.png"] = RuntimeError("boom")
    ctx.bot.clear()
    await plugin.on_message(
        make_message("美图 加入 坏 [CQ:image,file=a.png,url=https://images.test/fail.png,id=1]"),
        meta,
    )
    assert ctx.bot.last_text() == "图片下载失败，请重试"
    assert read_json(ctx.config_path("img.json"))["image_size"] == {}
    assert list((ctx.resource_root / "mt").iterdir()) == []

    # Partial failure keeps the successfully downloaded images consistent.
    ctx.http.downloads["https://images.test/ok1.png"] = png_bytes((1, 1, 1))
    ctx.http.downloads["https://images.test/ok2.png"] = png_bytes((2, 2, 2))
    ctx.http.download_errors["https://images.test/bad.png"] = RuntimeError("boom")
    ctx.bot.clear()
    await plugin.on_message(
        make_message(
            "美图 加入 半 "
            "[CQ:image,file=a,url=https://images.test/ok1.png,id=1]"
            "[CQ:image,file=b,url=https://images.test/bad.png,id=1]"
            "[CQ:image,file=c,url=https://images.test/ok2.png,id=1]"
        ),
        meta,
    )
    assert ctx.bot.last_text() == "图片下载失败，请重试"
    data = read_json(ctx.config_path("img.json"))
    half_uuid = next(key for key, value in data["name"].items() if value == "半")
    assert data["image_size"][half_uuid] == 1
    assert (ctx.resource_root / "mt" / half_uuid / "0").read_bytes() == png_bytes((1, 1, 1))
    assert not list((ctx.resource_root / "mt" / half_uuid).glob("*.part"))
    # The third URL is not attempted after the failure.
    assert ctx.http.downloaded[-1][0] == "https://images.test/bad.png"
    ctx.bot.clear()
    await plugin.on_message(make_message("半 1"), meta)
    assert ctx.bot.captured_files[-1][1] == png_bytes((1, 1, 1))


@pytest.mark.asyncio
async def test_img_unsafe_config_ids_are_ignored_and_missing_files_are_graceful(
    tmp_path: Path,
):
    root = tmp_path / "unsafe"
    await make_plugin(Img, root, "img_seed")
    # Prepare a config with a traversal UUID and one legitimate but missing file.
    seed_ctx = FakeCtx(root, "img")
    write_json(
        seed_ctx.config_path("img.json"),
        {
            "default_images": ["../../evil"],
            "image_size": {"../../evil": 5, "good-uuid": 1},
            "name": {"../../evil": "坏", "good-uuid": "好"},
            "belongs": {"30001": ["../../evil", "good-uuid"]},
        },
    )
    plugin, ctx = await make_plugin(Img, root, "img")
    assert plugin._size("../../evil") == 0
    assert plugin._find_uuid_by_name(30001, "坏") is None
    meta = MsgMeta("group", 20001, 30001, 14)
    ctx.bot.clear()
    await plugin.on_message(make_message("美图 列表"), meta)
    payload_message = ctx.bot.injected[0]["message"]
    assert "好" in payload_message
    assert "坏" not in payload_message

    # Missing resource file: graceful reply instead of a broken image CQ.
    ctx.bot.clear()
    await plugin.on_message(make_message("好 1"), meta)
    assert ctx.bot.last_text() == "图片不存在"
    assert ctx.bot.captured_files == []

    # Saving after an add drops the unsafe ids from metadata.
    ctx.bot.members.add((30001, 20001))
    ctx.http.downloads["https://images.test/new.png"] = png_bytes((9, 9, 9))
    ctx.bot.clear()
    await plugin.on_message(
        make_message("美图 加入 新 [CQ:image,file=a,url=https://images.test/new.png,id=1]"),
        meta,
    )
    assert ctx.bot.last_text() == "已加入 新"
    data = read_json(ctx.config_path("img.json"))
    assert "../../evil" not in data["image_size"]
    assert "../../evil" not in data["name"]
    assert "../../evil" not in data["default_images"]
    assert "../../evil" not in data["belongs"]["30001"]
    assert not (root / "evil").exists()

    # Invalid JSON also falls back to empty defaults without raising.
    bad_root = tmp_path / "badjson"
    bad_ctx = FakeCtx(bad_root, "img")
    bad_ctx.config_path("img.json").write_text("{not json", encoding="utf-8")
    bad_plugin = Img(bad_ctx)
    await bad_plugin.setup()
    bad_ctx.bot.clear()
    await bad_plugin.on_message(make_message("美图 列表"), meta)
    assert bad_ctx.bot.last_text() == "本群暂无美图"
    assert any("img.json" in message for message in bad_ctx.logger.messages())


@pytest.mark.asyncio
async def test_img_reload_state_and_extract_urls(tmp_path: Path):
    assert extract_image_urls(
        "x [CQ:image,file=a,url=https://e.test/a.png?x=1&amp;y=2,id=1] "
        "[CQ:image,file=b,url=https://e.test/b.png,id=1]"
    ) == ["https://e.test/a.png?x=1&y=2", "https://e.test/b.png"]
    with pytest.raises(ValueError):
        extract_image_urls("[CQ:image,file=a,id=1]")
    with pytest.raises(ValueError):
        extract_image_urls("[CQ:image,file=a,url=https://e.test/a.png")

    plugin, ctx = await make_plugin(Img, tmp_path)
    meta = MsgMeta("group", 20001, 30001, 15)
    ctx.bot.members.add((30001, 20001))
    await plugin.on_message(make_message("美图 加入 苍"), meta)
    assert ctx.bot.last_text() == "图来！"
    write_json(
        ctx.config_path("img.json"),
        {
            "default_images": [],
            "image_size": {"external-uuid": 1},
            "name": {"external-uuid": "外部"},
            "belongs": {"30001": ["external-uuid"]},
        },
    )
    image_path = ctx.resource_root / "mt" / "external-uuid" / "0"
    image_path.parent.mkdir(parents=True, exist_ok=True)
    image_path.write_bytes(png_bytes((12, 34, 56)))
    assert await plugin.reload_state(None) is True
    assert plugin._pending_add == {}
    ctx.bot.clear()
    await plugin.on_message(make_message("外部 1"), meta)
    assert ctx.bot.captured_files[-1][1] == png_bytes((12, 34, 56))


# ---------------------------------------------------------------------------
# img_fun
# ---------------------------------------------------------------------------


def test_img_fun_parse_command_matches_cpp_parameter_parsing():
    assert parse_command("hello") is None
    assert parse_command("对称") == (Operation("mirror", axis=1, order=0), "")
    op, payload = parse_command("对称 axis=0 order=1 [CQ:at,qq=123]")
    assert op == Operation("mirror", axis=0, order=1)
    assert payload == "[CQ:at,qq=123]"
    assert parse_command("对称 order=1 axis=0 extra  stuff") == (
        Operation("mirror", axis=0, order=1),
        "extra stuff",
    )
    assert parse_command("对称 axis=") == (Operation("mirror", axis=1, order=0), "axis=")
    assert parse_command("对称 axis=2 foo") == (
        Operation("mirror", axis=0, order=0),
        "foo",
    )

    assert parse_command("旋转") == (Operation("rotate", fps=24, order=0), "")
    assert parse_command("旋转 fps=100 order=1") == (
        Operation("rotate", fps=50, order=1),
        "",
    )
    assert parse_command("旋转 fps=-3") == (Operation("rotate", fps=0, order=0), "")
    assert parse_command("旋转 fps=abc") == (Operation("rotate", fps=0, order=0), "")
    assert parse_command("旋转 fps=12.9 order=0 other") == (
        Operation("rotate", fps=12, order=0),
        "other",
    )
    assert parse_command("旋转 order=2") == (
        Operation("rotate", fps=24, order=0),
        "",
    )
    assert parse_command("旋转 fps= next") == (
        Operation("rotate", fps=24, order=0),
        "fps= next",
    )

    assert parse_command("万花筒") == (Operation("kaleido", num=8), "")
    assert parse_command("万花筒 num=99") == (Operation("kaleido", num=12), "")
    assert parse_command("万花筒 num=1") == (Operation("kaleido", num=3), "")
    assert parse_command("万花筒 num=abc") == (Operation("kaleido", num=3), "")
    assert parse_command("万花筒 num=6 [CQ:at,qq=1]") == (
        Operation("kaleido", num=6),
        "[CQ:at,qq=1]",
    )


def test_img_fun_mirror_geometry_matches_cpp_helper():
    even = Image.new("RGBA", (4, 4))
    for y in range(4):
        for x in range(4):
            even.putpixel((x, y), (x * 50, y * 60, 0, 255))

    def row(image: Image.Image, y: int = 0) -> list[int]:
        return [image.getpixel((x, y))[0] for x in range(image.width)]

    def column(image: Image.Image, x: int = 0) -> list[int]:
        return [image.getpixel((x, y))[1] for y in range(image.height)]

    assert row(mirror_image(even, 0, 0)) == [0, 50, 100, 150]
    assert column(mirror_image(even, 0, 0)) == [0, 60, 60, 0]
    assert column(mirror_image(even, 0, 1)) == [180, 120, 120, 180]
    assert row(mirror_image(even, 1, 0)) == [0, 50, 50, 0]
    assert row(mirror_image(even, 1, 1)) == [150, 100, 100, 150]
    assert column(mirror_image(even, 1, 1)) == [0, 60, 120, 180]

    odd = Image.new("RGBA", (5, 5))
    for y in range(5):
        for x in range(5):
            odd.putpixel((x, y), (x * 10, y * 10, 0, 255))
    assert column(mirror_image(odd, 0, 0)) == [0, 10, 20, 10, 0]
    assert column(mirror_image(odd, 0, 1)) == [40, 30, 20, 30, 40]
    assert row(mirror_image(odd, 1, 0)) == [0, 10, 20, 10, 0]
    assert row(mirror_image(odd, 1, 1)) == [40, 30, 20, 30, 40]
    with pytest.raises(ValueError):
        mirror_image(even, 2, 0)


def test_img_fun_helpers_rotation_kaleidoscope_and_formats(tmp_path: Path):
    pattern = pattern_image((8, 8))
    frames, durations = make_rotation_frames([pattern], [], 4, True)
    assert len(frames) == 4
    assert durations == [250, 250, 250, 250]
    for frame in frames:
        assert frame.size == (8, 8)
        assert frame.mode == "RGBA"
        assert frame.getpixel((0, 0))[3] == 0
        assert frame.getpixel((4, 4))[3] > 200
    clockwise, _ = make_rotation_frames([pattern], [], 4, True)
    counter, _ = make_rotation_frames([pattern], [], 4, False)
    assert clockwise[1].tobytes() != counter[1].tobytes()

    canvas = build_random_canvas([pattern], random.Random(42))[0]
    assert canvas.size == (32, 32)
    assert canvas.mode == "RGBA"
    assert any(canvas.getchannel("A").tobytes())
    symmetrical = kaleidoscope_symmetry(canvas, 6)
    assert symmetrical.size == (32, 32)
    assert any(symmetrical.getchannel("A").tobytes())

    png_path = tmp_path / "in.png"
    png_path.write_bytes(pattern_png((8, 8)))
    result = process_image_file(
        png_path, tmp_path, "a", Operation("mirror", axis=1, order=0), random.Random(1)
    )
    assert result.name == "a_mir.png"
    with Image.open(result) as opened:
        assert opened.format == "PNG"
        assert opened.size == (8, 8)
        assert opened.convert("RGBA").tobytes() == mirror_image(pattern, 1, 0).tobytes()
    result = process_image_file(
        png_path, tmp_path, "a", Operation("kaleido", num=6), random.Random(1)
    )
    assert result.name == "a_kal.png"
    with Image.open(result) as opened:
        assert opened.format == "PNG"
        assert opened.size == (32, 32)

    gif_path = tmp_path / "in.gif"
    gif_path.write_bytes(animated_gif((16, 16), duration=50))
    mirrored = process_image_file(
        gif_path, tmp_path, "b", Operation("mirror", axis=0, order=1), random.Random(1)
    )
    assert mirrored.name == "b_mir.gif"
    with Image.open(mirrored) as opened:
        assert opened.format == "GIF"
        assert opened.n_frames == 2
        assert opened.size == (16, 16)
    rotated = process_image_file(
        gif_path, tmp_path, "b", Operation("rotate", fps=3, order=1), random.Random(1)
    )
    assert rotated.name == "b_rot.gif"
    with Image.open(rotated) as opened:
        assert opened.format == "GIF"
        assert opened.n_frames == 3
        assert opened.size == (16, 16)
    kaleido = process_image_file(
        gif_path, tmp_path, "b", Operation("kaleido", num=5), random.Random(3)
    )
    assert kaleido.name == "b_kal.gif"
    with Image.open(kaleido) as opened:
        assert opened.format == "GIF"
        assert opened.n_frames == 2
        assert opened.size == (64, 64)


@pytest.mark.asyncio
async def test_img_fun_help_pending_progress_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    plugin, ctx = await make_plugin(ImgFun, tmp_path)
    meta = MsgMeta("group", 20001, 30001, 43)
    pattern = pattern_image((8, 8))
    download_dir = ctx.resource_root / "download"

    # Help path registers and unregisters its bar.
    await plugin.on_message(make_message("img_fun.help"), meta)
    assert ctx.bot.last_text() == IMG_FUN_HELP
    assert ctx.bars == {}
    assert ctx.registered == 1 and ctx.unregistered == 1
    assert await plugin.help(None) == "图片处理。 img_fun.help 获得更多帮助。"

    # Unrelated messages are ignored.
    ctx.bot.clear()
    await plugin.on_message(make_message("hello"), meta)
    assert ctx.bot.sent == []

    # 对称 with nothing pending asks "图来" and stores the operation.
    await plugin.on_message(make_message("对称"), meta)
    assert ctx.bot.last_text() == "图来"
    assert ctx.bars == {}
    assert ctx.registered == ctx.unregistered
    assert 20001 in plugin._pending

    ctx.bot.clear()
    url = "https://images.test/pattern.png"
    ctx.http.downloads[url] = pattern_png((8, 8))
    await plugin.on_message(make_message(f"[CQ:image,file=p.png,url={url},id=40000]"), meta)
    assert len(ctx.bot.sent) == 1
    cq = ctx.bot.last_text()
    assert cq.startswith("[CQ:image,file=file://")
    assert cq.endswith("_mir.png,id=40000]")
    assert ctx.bot.captured_files[-1][1]
    with Image.open(io.BytesIO(ctx.bot.captured_files[-1][1])) as opened:
        assert opened.format == "PNG"
        assert opened.convert("RGBA").tobytes() == mirror_image(pattern, 1, 0).tobytes()
    input_name = ctx.http.downloaded[-1][1].name
    assert input_name.startswith("20001_")
    assert not ctx.http.downloaded[-1][1].exists()
    assert list(download_dir.iterdir()) == []
    assert ctx.bars == {}
    assert ctx.registered == ctx.unregistered
    assert 20001 not in plugin._pending

    # Pending is cleared after the payload: the next plain message is ignored.
    ctx.bot.clear()
    await plugin.on_message(make_message("hello again"), meta)
    assert ctx.bot.sent == []

    # @ payload downloads the QQ avatar URL into resource_root/download/qq<uid>.
    ctx.bot.clear()
    avatar_url = "http://q1.qlogo.cn/g?b=qq&nk=12345&s=160"
    ctx.http.downloads[avatar_url] = pattern_png((8, 8))
    await plugin.on_message(make_message("对称 axis=0 order=1 [CQ:at,qq=12345]"), meta)
    assert ctx.http.downloaded[-1][0] == avatar_url
    assert ctx.http.downloaded[-1][1].name == "qq12345"
    assert ctx.bot.last_text().endswith("qq12345_mir.png,id=40000]")
    with Image.open(io.BytesIO(ctx.bot.captured_files[-1][1])) as opened:
        assert opened.convert("RGBA").tobytes() == mirror_image(pattern, 0, 1).tobytes()
    assert not ctx.http.downloaded[-1][1].exists()
    assert list(download_dir.iterdir()) == []
    assert ctx.bars == {}

    # Explicit rotate with the image payload yields a GIF and cleans up.
    ctx.bot.clear()
    await plugin.on_message(
        make_message(f"旋转 fps=4 order=1 [CQ:image,file=p.png,url={url},id=40000]"),
        meta,
    )
    assert ctx.bot.last_text().endswith("_rot.gif,id=40000]")
    with Image.open(io.BytesIO(ctx.bot.captured_files[-1][1])) as opened:
        assert opened.format == "GIF"
        assert opened.is_animated
        assert opened.n_frames == 4
        assert opened.size == (8, 8)
    assert list(download_dir.iterdir()) == []
    assert ctx.bars == {}

    # Kaleidoscope PNG.
    ctx.bot.clear()
    plugin.rng = random.Random(42)
    await plugin.on_message(
        make_message(f"万花筒 num=6 [CQ:image,file=p.png,url={url},id=40000]"),
        meta,
    )
    assert ctx.bot.last_text().endswith("_kal.png,id=40000]")
    with Image.open(io.BytesIO(ctx.bot.captured_files[-1][1])) as opened:
        assert opened.format == "PNG"
        assert opened.size == (32, 32)
    assert list(download_dir.iterdir()) == []
    assert ctx.bars == {}

    # Deterministic timestamp input name for an explicit image command.
    ctx.bot.clear()
    monkeypatch.setattr(plugin, "_now", lambda: datetime(2024, 1, 2, 3, 4, 5))
    await plugin.on_message(
        make_message(f"对称 [CQ:image,file=p.png,url={url},id=40000]"),
        meta,
    )
    assert ctx.http.downloaded[-1][1].name == "20001_03_04_05"
    assert ctx.bot.last_text().endswith("20001_03_04_05_mir.png,id=40000]")
    assert ctx.registered == ctx.unregistered


@pytest.mark.asyncio
async def test_img_fun_errors_clean_up_and_clear_bar(tmp_path: Path):
    plugin, ctx = await make_plugin(ImgFun, tmp_path)
    meta = MsgMeta("group", 20001, 30001, 44)
    download_dir = ctx.resource_root / "download"

    bad_url = "https://images.test/missing.png"
    ctx.http.download_errors[bad_url] = RuntimeError("network down")
    await plugin.on_message(
        make_message(f"对称 [CQ:image,file=p.png,url={bad_url},id=40000]"),
        meta,
    )
    assert ctx.bot.last_text() == "图片处理失败，请稍后重试"
    assert ctx.bars == {}
    assert ctx.registered == ctx.unregistered
    assert list(download_dir.iterdir()) == []

    # Undecodable bytes also produce the graceful error and no leftover files.
    ctx.bot.clear()
    bad_image_url = "https://images.test/not-an-image.png"
    ctx.http.downloads[bad_image_url] = b"definitely not a picture"
    await plugin.on_message(
        make_message(f"旋转 fps=4 [CQ:image,file=p.png,url={bad_image_url},id=40000]"),
        meta,
    )
    assert ctx.bot.last_text() == "图片处理失败，请稍后重试"
    assert ctx.bars == {}
    assert ctx.registered == ctx.unregistered
    assert list(download_dir.iterdir()) == []

    # fps=0 is clamped by the parser but rendering must not divide by zero.
    ctx.bot.clear()
    ok_url = "https://images.test/ok.png"
    ctx.http.downloads[ok_url] = pattern_png((8, 8))
    await plugin.on_message(
        make_message(f"旋转 fps=0 [CQ:image,file=p.png,url={ok_url},id=40000]"),
        meta,
    )
    assert ctx.bot.last_text().endswith("_rot.gif,id=40000]")
    with Image.open(io.BytesIO(ctx.bot.captured_files[-1][1])) as opened:
        assert opened.format == "GIF"
        assert opened.n_frames == 1
    assert ctx.bars == {}
    assert list(download_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# random_color
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_random_color_render_cache_contrast_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    plugin, ctx = await make_plugin(RandomColor, tmp_path)
    meta = MsgMeta("group", 20001, 30001, 45)
    cache = ctx.resource_root / "r_color"
    assert cache.is_dir()

    await plugin.on_message(make_message("来点色图#12abEF"), meta)
    assert ("mark_msg_as_read", {"message_id": 45}) in ctx.bot.calls
    cq = ctx.bot.last_text()
    match = re.fullmatch(r"\[CQ:image,file=file://([^,]+),id=40000\]", cq)
    assert match is not None
    target = path_from_url("file://" + match.group(1))
    assert target == (cache / "12ABEF.png").resolve()
    assert target.is_file()
    with Image.open(target) as opened:
        assert opened.format == "PNG"
        assert opened.size == (256, 256)
        assert opened.mode == "RGB"
        rgb = opened.convert("RGB")
        assert rgb.getpixel((0, 0)) == (18, 171, 239)
        colors = {color for _count, color in rgb.getcolors(maxcolors=65536)}
        # (18 + 171 + 239) >= 383, so the card uses black text like the C++.
        assert (0, 0, 0) in colors
        assert (255, 255, 255) not in colors

    # Dark background gets white text; light background gets black text.
    await plugin.on_message(make_message("来点色图#000000"), meta)
    dark = cq_file_paths(ctx.bot.last_text())[0]
    assert dark.name == "000000.png"
    with Image.open(dark) as opened:
        colors = {color for _count, color in opened.convert("RGB").getcolors(maxcolors=65536)}
        assert (255, 255, 255) in colors
    await plugin.on_message(make_message("来点色图 #FFFFEE "), meta)
    light_path = cq_file_paths(ctx.bot.last_text())[0]
    assert light_path.name == "FFFFEE.png"
    with Image.open(light_path) as opened:
        rgb = opened.convert("RGB")
        assert rgb.getpixel((0, 0)) == (255, 255, 238)
        colors = {color for _count, color in rgb.getcolors(maxcolors=65536)}
        assert (0, 0, 0) in colors
        assert (255, 255, 255) not in colors

    # Valid cache entries are reused; corrupt ones are regenerated.
    cached = cache / "12ABEF.png"
    marker = io.BytesIO()
    Image.new("RGB", (256, 256), (1, 2, 3)).save(marker, format="PNG")
    cached.write_bytes(marker.getvalue())
    await plugin.on_message(make_message("来点色图#12ABEF"), meta)
    assert cached.read_bytes() == marker.getvalue()
    cached.write_bytes(b"corrupt")
    await plugin.on_message(make_message("来点色图#12ABEF"), meta)
    with Image.open(cached) as opened:
        assert opened.size == (256, 256)
        assert opened.convert("RGB").getpixel((0, 0)) == (18, 171, 239)

    # Random colour path uses the injectable helper.
    import shinxbot_plugins.random_color as random_color_module

    monkeypatch.setattr(random_color_module, "_random_color_int", lambda: 0x0A0B0C)
    ctx.bot.clear()
    await plugin.on_message(make_message("来点色图"), meta)
    assert cq_file_paths(ctx.bot.last_text())[0].name == "0A0B0C.png"
    with Image.open(cache / "0A0B0C.png") as opened:
        assert opened.convert("RGB").getpixel((0, 0)) == (10, 11, 12)
    assert cq_file_paths(ctx.bot.last_text())[0].exists()

    # Invalid explicit colours are rejected without generating files.
    ctx.bot.clear()
    before = set(cache.iterdir())
    for invalid in ("来点色图#12345", "来点色图#GGGGGG", "来点色图#", "来点色图#12345g"):
        await plugin.on_message(make_message(invalid), meta)
        assert ctx.bot.last_text() == INVALID_COLOR_TEXT
        assert "[CQ:image" not in ctx.bot.last_text()
    assert set(cache.iterdir()) == before
    # The C++ parser ignores everything after the first six hex digits.
    await plugin.on_message(make_message("来点色图#ABCDEFxyz"), meta)
    assert cq_file_paths(ctx.bot.last_text())[0].name == "ABCDEF.png"
    await plugin.on_message(make_message("来点色图 #abcdef "), meta)
    assert cq_file_paths(ctx.bot.last_text())[0].name == "ABCDEF.png"

    assert parse_requested_color("来点色图#12abEF") == (0x12ABEF, None)
    assert parse_requested_color("来点色图") == (None, None)
    assert parse_requested_color("来点色图 #xyzxyz") == (None, INVALID_COLOR_TEXT)
    assert await plugin.reload_state(None) is False
    assert await plugin.help(None) == "来点色图：来点色图+#color_hex_code"


def test_random_color_font_fallback_still_renders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import shinxbot_plugins.random_color as random_color_module

    # No OS font is discovered, so the Pillow-bundled default font is used.
    monkeypatch.setattr(random_color_module, "_font_candidates", lambda: [])
    target = render_color_card(0x00FF00, tmp_path / "fallback.png")
    with Image.open(target) as opened:
        assert opened.format == "PNG"
        assert opened.size == (256, 256)
        assert opened.convert("RGB").getpixel((0, 0)) == (0, 255, 0)
        assert len(opened.convert("RGB").getcolors(maxcolors=65536)) > 1


# ---------------------------------------------------------------------------
# httpcats
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_httpcats_codes_templates_and_configurable_endpoint(tmp_path: Path):
    plugin, ctx = await make_plugin(HttpCats, tmp_path)
    meta = MsgMeta("group", 20001, 30001, 46)
    await plugin.on_message(make_message("httpcat 404"), meta)
    assert ctx.bot.last_text() == "[CQ:image,file=https://httpcats.com/404.jpg,id=40000]"
    assert ("mark_msg_as_read", {"message_id": 46}) in ctx.bot.calls
    await plugin.on_message(make_message("httpcat 200"), meta)
    assert ctx.bot.last_text() == "[CQ:image,file=https://httpcats.com/200.jpg,id=40000]"
    await plugin.on_message(make_message("httpcat 599"), meta)
    assert "https://httpcats.com/599.jpg" in ctx.bot.last_text()
    for invalid in (
        "httpcat 99",
        "httpcat 600",
        "httpcat -1",
        "httpcat abc",
        "httpcat",
    ):
        await plugin.on_message(make_message(invalid), meta)
        assert ctx.bot.last_text() == "[CQ:image,file=https://httpcats.com/404.jpg,id=40000]"
    # Port of stoi(message.substr(8)): "httpcat200" parses "00" -> 404.
    assert parse_status_code("httpcat200") == 404
    assert parse_status_code("httpcat 200") == 200
    assert parse_status_code("httpcat 404 extra") == 404

    ctx.bot.clear()
    await plugin.on_message(make_message("hello"), meta)
    assert ctx.bot.sent == []

    write_json(
        ctx.config_path("config.json"),
        {"endpoint": "https://cats.example/status/{code}.png", "timeout": 5},
    )
    assert await plugin.reload_state(None) is True
    await plugin.on_message(make_message("httpcat 418"), meta)
    assert ctx.bot.last_text() == "[CQ:image,file=https://cats.example/status/418.png,id=40000]"

    write_json(ctx.config_path("config.json"), {"base_url": "https://mirror.example/"})
    await plugin.setup()
    await plugin.on_message(make_message("httpcat 500"), meta)
    assert ctx.bot.last_text() == "[CQ:image,file=https://mirror.example/500.jpg,id=40000]"

    # Broken optional config falls back to the default endpoint.
    ctx.config_path("config.json").write_text("{broken", encoding="utf-8")
    await plugin.reload_state(None)
    await plugin.on_message(make_message("httpcat 503"), meta)
    assert ctx.bot.last_text() == "[CQ:image,file=https://httpcats.com/503.jpg,id=40000]"
    assert await plugin.help(None) == "Http status code with cats. httpcats 404"


# ---------------------------------------------------------------------------
# getJapaneseImage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_japanese_image_success_error_and_configurable_endpoint(tmp_path: Path):
    plugin, ctx = await make_plugin(JapaneseImage, tmp_path)
    meta = MsgMeta("group", 20001, 30001, 47)
    ctx.http.get_responses[DEFAULT_ENDPOINT] = json.dumps(
        {"imgurl": "https://img.example/anime.png"}
    )
    await plugin.on_message(make_message("来点二次元"), meta)
    assert ctx.http.gets[-1][0] == DEFAULT_ENDPOINT
    assert ctx.http.gets[-1][1]["timeout"] == 10.0
    assert ctx.http.gets[-1][1]["use_proxy"] is False
    assert ctx.bot.last_text() == "[CQ:image,file=https://img.example/anime.png,id=40000]"
    assert ("mark_msg_as_read", {"message_id": 47}) in ctx.bot.calls
    ctx.bot.clear()
    await plugin.on_message(make_message("来点三次元"), meta)
    assert ctx.bot.sent == []

    # Transport/JSON/shape errors all use the legacy template.
    ctx.http.get_errors[DEFAULT_ENDPOINT] = RuntimeError("network down")
    await plugin.on_message(make_message("来点二次元"), meta)
    assert ctx.bot.last_text() == ERROR_TEXT
    assert any("Connect error" in message for message in ctx.logger.messages())
    del ctx.http.get_errors[DEFAULT_ENDPOINT]

    ctx.http.get_responses[DEFAULT_ENDPOINT] = "not json"
    ctx.bot.clear()
    await plugin.on_message(make_message("来点二次元"), meta)
    assert ctx.bot.last_text() == ERROR_TEXT

    ctx.http.get_responses[DEFAULT_ENDPOINT] = json.dumps({"foo": "bar"})
    ctx.bot.clear()
    await plugin.on_message(make_message("来点二次元"), meta)
    assert ctx.bot.last_text() == ERROR_TEXT

    custom_url = "https://anime.example/random"
    write_json(ctx.config_path("config.json"), {"url": custom_url, "timeout": 3.0})
    assert await plugin.reload_state(None) is True
    ctx.http.get_responses[custom_url] = json.dumps({"imgurl": "https://img.example/b.png"})
    ctx.bot.clear()
    await plugin.on_message(make_message("来点二次元"), meta)
    assert ctx.http.gets[-1][0] == custom_url
    assert ctx.http.gets[-1][1]["timeout"] == 3.0
    assert ctx.bot.last_text() == "[CQ:image,file=https://img.example/b.png,id=40000]"

    base_url = "https://anime2.example"
    write_json(ctx.config_path("config.json"), {"base_url": base_url})
    await plugin.setup()
    expected = base_url + "/random.php?return=json"
    ctx.http.get_responses[expected] = json.dumps({"imgurl": "https://img.example/c.png"})
    ctx.bot.clear()
    await plugin.on_message(make_message("来点二次元"), meta)
    assert ctx.http.gets[-1][0] == expected
    assert ctx.bot.last_text() == "[CQ:image,file=https://img.example/c.png,id=40000]"
    assert await plugin.help(None) == "纸片人图片：来点二次元"


# ---------------------------------------------------------------------------
# ocr
# ---------------------------------------------------------------------------


def ocr_items() -> list[dict[str, Any]]:
    return [
        {"text": "Hello", "pt1": {"y": 10}, "pt3": {"y": 20}},
        {"text": "World", "pt1": {"y": 12}, "pt3": {"y": 22}},
        {"text": "Second", "pt1": {"y": 40}, "pt3": {"y": 50}},
        {"text": "line", "pt1": {"y": 41}, "pt3": {"y": 51}},
        {"text": "Third", "pt1": {"y": 70}, "pt3": {"y": 80}},
    ]


def test_ocr_line_merging_format_exactly():
    assert ocr_to_string(ocr_items()) == "Hello World\nSecond line\nThird\n"
    assert ocr_to_string([]) == "\n"
    assert ocr_to_string([{"text": "solo", "pt1": {"y": 1}, "pt3": {"y": 3}}]) == "solo\n"
    # The original centre is not updated while merging a line.
    assert (
        ocr_to_string(
            [
                {"text": "a", "pt1": {"y": 10}, "pt3": {"y": 20}},
                {"text": "b", "pt1": {"y": 14}, "pt3": {"y": 30}},
                {"text": "c", "pt1": {"y": 18}, "pt3": {"y": 20}},
            ]
        )
        == "a b\nc\n"
    )
    # Missing/invalid fields degrade to zeros instead of raising.
    assert (
        ocr_to_string(
            [
                {"text": "x", "pt1": {"y": 10}, "pt3": {"y": 20}},
                {"text": "y"},
            ]
        )
        == "x\ny\n"
    )


@pytest.mark.asyncio
async def test_ocr_pending_queue_extraction_and_response_formats(tmp_path: Path):
    plugin, ctx = await make_plugin(Ocr, tmp_path)
    meta = MsgMeta("group", 20001, 30001, 48)
    ctx.bot.responses["ocr_image"] = {"status": "ok", "retcode": 0, "data": ocr_items()}

    # .ocr without an image prompts, waits, and clears on a non-image reply.
    await plugin.on_message(make_message(".ocr"), meta)
    assert ctx.bot.last_text() == "图来！"
    assert 20001 in plugin._waiting
    ctx.bot.clear()
    await plugin.on_message(make_message("not an image"), meta)
    assert ctx.bot.sent == []
    assert 20001 not in plugin._waiting

    # Pending user sends a bare image message; URL is CQ-decoded.
    await plugin.on_message(make_message(".ocr"), meta)
    ctx.bot.clear()
    await plugin.on_message(
        make_message("[CQ:image,file=a.png,url=https://ocr.example/a.png?x=1&amp;y=2,id=40000]"),
        meta,
    )
    assert ctx.bot.calls[-1] == (
        "ocr_image",
        {"image": "https://ocr.example/a.png?x=1&y=2"},
    )
    assert ctx.bot.last_text() == "Hello World\nSecond line\nThird\n"
    assert any("OCR at group 30001 by 20001" in message for message in ctx.logger.messages())
    assert 20001 not in plugin._waiting

    # Inline image with .ocr and .OCR works directly.
    for prefix in (".ocr", ".OCR"):
        ctx.bot.clear()
        await plugin.on_message(
            make_message(f"{prefix} [CQ:image,file=a.png,url=https://ocr.example/direct.png,id=1]"),
            meta,
        )
        assert ctx.bot.calls[-1] == (
            "ocr_image",
            {"image": "https://ocr.example/direct.png"},
        )
        assert ctx.bot.last_text() == "Hello World\nSecond line\nThird\n"

    # Segments provide a URL when the flattened CQ string has none.
    ctx.bot.clear()
    segmented = make_message(
        ".ocr [CQ:image,file=abc,id=1]",
        segments=[
            {"type": "text", "data": {"text": ".ocr "}},
            {"type": "image", "data": {"file": "abc", "url": "https://seg.example/1.png"}},
        ],
    )
    await plugin.on_message(segmented, meta)
    assert ctx.bot.calls[-1] == ("ocr_image", {"image": "https://seg.example/1.png"})
    assert ctx.bot.last_text() == "Hello World\nSecond line\nThird\n"

    # data:null is silent, matching the C++ early return.
    ctx.bot.responses["ocr_image"] = {"status": "ok", "retcode": 0, "data": None}
    ctx.bot.clear()
    await plugin.on_message(
        make_message(".ocr [CQ:image,file=a.png,url=https://ocr.example/none.png,id=1]"),
        meta,
    )
    assert ctx.bot.sent == []

    # A dict wrapper with a texts list is accepted defensively.
    ctx.bot.responses["ocr_image"] = {"data": {"texts": ocr_items()}}
    ctx.bot.clear()
    await plugin.on_message(
        make_message(".ocr [CQ:image,file=a.png,url=https://ocr.example/obj.png,id=1]"),
        meta,
    )
    assert ctx.bot.last_text() == "Hello World\nSecond line\nThird\n"

    # Transport errors are reported gracefully and leave no pending state.
    ctx.bot.responses["ocr_image"] = RuntimeError("ocr backend down")
    ctx.bot.clear()
    await plugin.on_message(
        make_message(".ocr [CQ:image,file=a.png,url=https://ocr.example/err.png,id=1]"),
        meta,
    )
    assert "OCR识别失败" in ctx.bot.last_text()
    assert 20001 not in plugin._waiting
    ctx.bot.responses.pop("ocr_image")
    ctx.bot.clear()
    await plugin.on_message(make_message("hello", uid=20002), MsgMeta("group", 20002, 30001, 49))
    assert ctx.bot.sent == []
    assert await plugin.help(None) == "图片ocr。 .ocr 图片"

    # Direct extraction helper: segments win, CQ text is decoded.
    assert (
        extract_image_url(
            Message(
                text="[CQ:image,file=x,url=https://cq.example/x.png]",
                meta=meta,
                segments=[{"type": "image", "data": {"url": "https://seg.example/x.png"}}],
            )
        )
        == "https://seg.example/x.png"
    )
    assert (
        extract_image_url(
            Message(
                text="[CQ:image,file=x,url=https://cq.example/x.png?a=1&amp;b=2]",
                meta=meta,
                segments=[],
            )
        )
        == "https://cq.example/x.png?a=1&b=2"
    )


@pytest.mark.asyncio
async def test_ocr_call_timeout_releases_runtime_handler(tmp_path: Path):
    plugin, ctx = await make_plugin(Ocr, tmp_path)
    meta = MsgMeta("group", 20001, 30001, 50)

    async def hanging_ocr(payload: Any) -> Any:
        await asyncio.sleep(60)
        return {"status": "ok", "retcode": 0, "data": ocr_items()}

    ctx.bot.responses["ocr_image"] = hanging_ocr
    plugin.request_timeout = 0.05
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(
        plugin.on_message(
            make_message(".ocr [CQ:image,file=a.png,url=https://ocr.example/hang.png,id=1]"),
            meta,
        ),
        timeout=1.0,
    )
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed < 1.0
    assert "OCR识别失败" in ctx.bot.last_text()
    assert 20001 not in plugin._waiting
    assert any("ocr_image timed out" in message for message in ctx.logger.messages())


# ---------------------------------------------------------------------------
# bilidecode
# ---------------------------------------------------------------------------


def bili_sample() -> dict[str, Any]:
    return {
        "code": 0,
        "data": {
            "bvid": "BV1xx411c7mD",
            "tname": "测试区",
            "title": "标题[CQ:at,qq=1] & 测试",
            "desc": "第一行\n第二行",
            "pic": "https://i0.example/cover.jpg",
            "owner": {"name": "UP主"},
            "stat": {
                "view": 1234,
                "like": 999,
                "reply": 1001,
                "danmaku": 1234567,
            },
        },
    }


def pad8(value: str) -> str:
    return value + " " * max(0, 8 - len(value))


def test_bili_parsers_and_exact_format_output():
    assert get_bv("prefix BV1xx411c7mD suffix") == ("BV1xx411c7mD", 19)
    assert get_bv("no id") == ("", -1)
    assert get_bv("xxBV1abc_DEF") == ("BV1abc", 8)
    assert get_bv("BV1xx411c7mD and BV1yy411c7mE", 12) == ("BV1yy411c7mE", 29)
    assert get_av("av170001x") == (170001, 8)
    assert get_av("prefix av123 rest", 0) == (123, 12)
    assert get_av("av") == (0, 2)
    assert get_av("nothing") == (0, -1)

    expected = "\n".join(
        [
            "[CQ:image,file=https://i0.example/cover.jpg,id=40000]",
            "BV1xx411c7mD 分区：测试区",
            "标题：标题&#91;CQ:at,qq=1&#93; &amp; 测试",
            "简介：第一行\n    第二行",
            "UP: UP主",
            f"播放 {pad8('1.23k')} 点赞 {pad8('999')}",
            f"回复 {pad8('1.00k')} 弹幕 {pad8('1.23M')}",
            "Link: https://www.bilibili.com/video/BV1xx411c7mD/",
        ]
    )
    result = format_video_info(bili_sample())
    assert result == expected
    assert not result.endswith("\n")
    assert "[CQ:at" not in result

    # Description truncation at 100 wide characters + "..." (including
    # exactly 100), before newline indentation and CQ sanitisation.
    sample = bili_sample()
    sample["data"]["desc"] = "甲" * 100 + "尾巴"
    formatted = format_video_info(sample)
    assert f"简介：{'甲' * 100}...\nUP:" in formatted
    assert "尾巴" not in formatted
    sample["data"]["desc"] = "甲" * 99
    assert f"简介：{'甲' * 99}\nUP:" in format_video_info(sample)

    # Image URL parameters are CQ-encoded.
    sample = bili_sample()
    sample["data"]["pic"] = "https://i0.example/cover.jpg?a=1&b=2"
    assert "[CQ:image,file=https://i0.example/cover.jpg?a=1&amp;b=2,id=40000]" in format_video_info(
        sample
    )

    # Threshold boundaries use the core to_human_string rules.
    sample = bili_sample()
    sample["data"]["stat"] = {
        "view": 1001,
        "like": 1000,
        "reply": 1_000_000,
        "danmaku": 1_000_000_001,
    }
    formatted = format_video_info(sample)
    assert f"播放 {pad8('1.00k')} 点赞 {pad8('1000')}" in formatted
    assert f"回复 {pad8('1000.00k')} 弹幕 {pad8('1.00B')}" in formatted


@pytest.mark.asyncio
async def test_bili_uses_text_segments_bv_av_and_fallback(tmp_path: Path):
    plugin, ctx = await make_plugin(BiliDecode, tmp_path)
    sample = bili_sample()
    bv_url = "https://api.bilibili.com/x/web-interface/view?bvid=BV1xx411c7mD"
    aid_url = "https://api.bilibili.com/x/web-interface/view?aid=170001"
    ctx.http.get_responses[bv_url] = json.dumps(sample)
    ctx.http.get_responses[aid_url] = json.dumps(sample)
    meta = MsgMeta("group", 20001, 30001, 50)

    # message.text is ignored; only text segments are inspected.
    no_text_segments = Message(
        text="BV1xx411c7mD",
        meta=meta,
        segments=[{"type": "image", "data": {"url": "https://x/y.png"}}],
    )
    await plugin.on_message(no_text_segments, meta)
    assert ctx.http.gets == []
    assert ctx.bot.sent == []

    # A text segment is used even if message.text says something else.
    segmented = Message(
        text="totally unrelated",
        meta=meta,
        segments=[{"type": "text", "data": {"text": "看看 BV1xx411c7mD 谢谢"}}],
    )
    await plugin.on_message(segmented, meta)
    assert ctx.http.gets[-1][0] == bv_url
    kwargs = ctx.http.gets[-1][1]
    assert kwargs["headers"] == {
        "user-agent": "curl/8.5.0",
        "accept": "*/*",
        "Referer": "https://www.bilibili.com/",
        "Proxy-Connection": "Keep-Alive",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Connection": "keep-alive",
        "Host": "api.bilibili.com",
    }
    assert kwargs["timeout"] == 10.0
    assert kwargs["use_proxy"] is False
    assert ctx.bot.last_text() == format_video_info(sample)
    assert ("mark_msg_as_read", {"message_id": 50}) not in ctx.bot.calls

    # av path and the av URL query.
    ctx.bot.clear()
    av_msg = Message(
        text="ignored",
        meta=meta,
        segments=[{"type": "text", "data": {"text": "av170001"}}],
    )
    await plugin.on_message(av_msg, meta)
    assert ctx.http.gets[-1][0] == aid_url
    assert ctx.bot.last_text() == format_video_info(sample)

    # BV lookup with non-zero code falls through to av in the same segment.
    other_gid_meta = MsgMeta("group", 20001, 30002, 51)
    bad_bv = "https://api.bilibili.com/x/web-interface/view?bvid=BVbad"
    ctx.http.get_responses[bad_bv] = json.dumps({"code": -404, "data": None})
    ctx.bot.clear()
    before = len(ctx.http.gets)
    both = Message(
        text="",
        meta=other_gid_meta,
        segments=[{"type": "text", "data": {"text": "BVbad av170001"}}],
    )
    await plugin.on_message(both, other_gid_meta)
    assert [url for url, _ in ctx.http.gets[before:]] == [bad_bv, aid_url]
    assert ctx.bot.last_text() == format_video_info(sample)


@pytest.mark.asyncio
async def test_bili_group_dedupe_private_no_dedupe_and_errors(tmp_path: Path):
    plugin, ctx = await make_plugin(BiliDecode, tmp_path)
    sample = bili_sample()
    bv_url = "https://api.bilibili.com/x/web-interface/view?bvid=BV1xx411c7mD"
    other_url = "https://api.bilibili.com/x/web-interface/view?bvid=BV1yy411c7mE"
    ctx.http.get_responses[bv_url] = json.dumps(sample)
    ctx.http.get_responses[other_url] = json.dumps(sample)
    clock = [100.0]
    plugin._clock = lambda: clock[0]

    def msg(text: str, *, gid: int, uid: int = 20001, mtype: str = "group") -> Message:
        return Message(
            text=text,
            meta=MsgMeta(mtype, uid, gid, 52),
            segments=[{"type": "text", "data": {"text": text}}],
        )

    group_meta = MsgMeta("group", 20001, 30001, 52)
    await plugin.on_message(msg("BV1xx411c7mD", gid=30001, mtype="group"), group_meta)
    await plugin.on_message(msg("BV1xx411c7mD", gid=30001, mtype="group"), group_meta)
    assert len(ctx.http.gets) == 1
    assert len(ctx.bot.sent) == 1
    clock[0] = 109.9
    await plugin.on_message(msg("BV1xx411c7mD", gid=30001, mtype="group"), group_meta)
    assert len(ctx.http.gets) == 1
    clock[0] = 110.0
    await plugin.on_message(msg("BV1xx411c7mD", gid=30001, mtype="group"), group_meta)
    assert len(ctx.http.gets) == 2
    assert len(ctx.bot.sent) == 2

    # A different code in the same group is not deduped.
    await plugin.on_message(msg("BV1yy411c7mE", gid=30001, mtype="group"), group_meta)
    assert len(ctx.http.gets) == 3
    await plugin.on_message(msg("BV1yy411c7mE", gid=30001, mtype="group"), group_meta)
    assert len(ctx.http.gets) == 3

    # Dedupe is per group.
    second_group_meta = MsgMeta("group", 20001, 30002, 53)
    await plugin.on_message(msg("BV1yy411c7mE", gid=30002, mtype="group"), second_group_meta)
    assert len(ctx.http.gets) == 4

    # Private chats never dedupe.
    private_meta = MsgMeta("private", 20001, 0, 54)
    await plugin.on_message(msg("BV1xx411c7mD", gid=0, mtype="private"), private_meta)
    await plugin.on_message(msg("BV1xx411c7mD", gid=0, mtype="private"), private_meta)
    assert len(ctx.http.gets) == 6
    assert len(ctx.bot.sent) == 6

    # Malformed JSON / transport failure / API error are silent and logged.
    clock[0] = 200.0
    ctx.http.get_responses[bv_url] = "not json"
    ctx.bot.clear()
    before_gets = len(ctx.http.gets)
    await plugin.on_message(
        msg("BV1xx411c7mD", gid=30003, mtype="group"), MsgMeta("group", 20001, 30003, 55)
    )
    assert len(ctx.http.gets) == before_gets + 1
    assert ctx.bot.sent == []
    assert any("request failed" in message for message in ctx.logger.messages())

    ctx.http.get_responses[bv_url] = "{}"
    clock[0] = 201.0
    await plugin.on_message(
        msg("BV1xx411c7mD", gid=30003, mtype="group"), MsgMeta("group", 20001, 30003, 55)
    )
    assert ctx.bot.sent == []

    ctx.http.get_errors[bv_url] = RuntimeError("network down")
    clock[0] = 202.0
    await plugin.on_message(
        msg("BV1xx411c7mD", gid=30003, mtype="group"), MsgMeta("group", 20001, 30003, 55)
    )
    assert ctx.bot.sent == []
    del ctx.http.get_errors[bv_url]
    assert await plugin.help(None) == "对av和BV号，下载封面图和视频数据"


@pytest.mark.asyncio
async def test_bili_configurable_base_headers_timeout_and_reload(tmp_path: Path):
    ctx = FakeCtx(tmp_path, "bilidecode")
    write_json(
        ctx.config_path("config.json"),
        {
            "base_url": "https://bili.example",
            "timeout": 3.5,
            "use_proxy": True,
            "headers": {"User-Agent": "agent-x", "X-Test": "1"},
            "dedupe_seconds": 0.5,
        },
    )
    plugin = BiliDecode(ctx)
    await plugin.setup()
    sample = bili_sample()
    bv = "BV1xx411c7mD"
    clock = [1000.0]
    plugin._clock = lambda: clock[0]
    url = f"https://bili.example/x/web-interface/view?bvid={bv}"
    ctx.http.get_responses[url] = json.dumps(sample)
    meta = MsgMeta("group", 20001, 30001, 56)
    message = Message(
        text=bv,
        meta=meta,
        segments=[{"type": "text", "data": {"text": bv}}],
    )
    await plugin.on_message(message, meta)
    assert ctx.http.gets[-1][0] == url
    kwargs = ctx.http.gets[-1][1]
    assert kwargs["timeout"] == 3.5
    assert kwargs["use_proxy"] is True
    headers = kwargs["headers"]
    assert headers["User-Agent"] == "agent-x"
    assert "user-agent" not in headers
    assert headers["X-Test"] == "1"
    assert headers["Referer"] == "https://www.bilibili.com/"
    assert headers["Host"] == "bili.example"
    assert ctx.bot.last_text() == format_video_info(sample)

    clock[0] = 1000.5
    await plugin.on_message(message, meta)
    assert len(ctx.http.gets) == 2

    # reload_state re-reads config defaults (omitted keys revert to defaults).
    write_json(ctx.config_path("config.json"), {"api_base": "https://bili2.example"})
    assert await plugin.reload_state(None) is True
    url2 = f"https://bili2.example/x/web-interface/view?bvid={bv}"
    ctx.http.get_responses[url2] = json.dumps(sample)
    clock[0] = 1020.0
    await plugin.on_message(message, meta)
    assert ctx.http.gets[-1][0] == url2
    kwargs = ctx.http.gets[-1][1]
    assert kwargs["timeout"] == 10.0
    assert kwargs["use_proxy"] is False
    assert kwargs["headers"]["user-agent"] == "curl/8.5.0"
    assert "User-Agent" not in kwargs["headers"]
    assert kwargs["headers"]["Host"] == "bili2.example"


# ---------------------------------------------------------------------------
# Runtime integration for img + random_color
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_integration_for_img_and_random_color(fake_onebot, tmp_path: Path):
    from shinxbot.config import AppConfig
    from shinxbot.paths import RuntimePaths
    from shinxbot.runtime import BotRuntime

    write_json(
        tmp_path / "data" / "core" / "plugins.json",
        {"version": 1, "enabled": ["img", "random_color"], "external": {}},
    )
    config = AppConfig()
    config.onebot.api_base = fake_onebot.api_base
    config.onebot.listen_port = 0
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.access_token = "test-token"
    config.onebot.request_timeout = 5.0
    config.admin.operators = [10001]
    config.recovery.enabled = False
    runtime = BotRuntime(RuntimePaths.at(tmp_path), config)
    await runtime.start()
    try:
        assert "img" in runtime.manager.active
        assert "random_color" in runtime.manager.active
        assert "img" in runtime.backup.snapshot()
        loaded = runtime.manager.active["img"]
        fake_http = FakeHttp()
        fake_http.downloads["https://runtime.test/a.png"] = png_bytes((10, 20, 30))
        loaded.ctx.http = fake_http
        fake_onebot.members[30001] = [20001]
        fake_onebot.clear()

        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 30001,
                "user_id": 20001,
                "message_id": 2,
                "message": "美图 加入 猫 [CQ:image,file=a.png,url=https://runtime.test/a.png,id=40000]",
                "raw_message": "美图 加入 猫 [CQ:image,file=a.png,url=https://runtime.test/a.png,id=40000]",
            }
        )
        assert fake_onebot.find("send_msg", group_id=30001)[-1]["message"] == "已加入 猫"
        config_file = tmp_path / "config" / "plugins" / "img" / "img.json"
        data = read_json(config_file)
        atlas_uuid = next(iter(data["name"]))
        assert (tmp_path / "resource" / "mt" / atlas_uuid / "0").read_bytes() == png_bytes(
            (10, 20, 30)
        )

        fake_onebot.clear()
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 30001,
                "user_id": 20001,
                "message_id": 3,
                "message": "猫 1",
                "raw_message": "猫 1",
            }
        )
        sent = fake_onebot.find("send_msg", group_id=30001)[-1]["message"]
        assert sent.startswith("[CQ:image,file=file://")
        assert sent.endswith(",id=40000]")
        assert cq_file_paths(sent) == [(tmp_path / "resource" / "mt" / atlas_uuid / "0").resolve()]
        assert any(
            call["action"] == "mark_msg_as_read"
            and isinstance(call["payload"], dict)
            and call["payload"].get("message_id") == 3
            for call in fake_onebot.calls
        )

        # List injects forwardgenerator text back into the pipeline; with only
        # img and random_color active it must terminate without a new message.
        fake_onebot.clear()
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 30001,
                "user_id": 20001,
                "message_id": 4,
                "message": "美图 列表",
                "raw_message": "美图 列表",
            }
        )
        assert fake_onebot.find("send_msg", group_id=30001) == []

        fake_onebot.clear()
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 30001,
                "user_id": 20001,
                "message_id": 5,
                "message": "来点色图#102030",
                "raw_message": "来点色图#102030",
            }
        )
        sent = fake_onebot.find("send_msg", group_id=30001)[-1]["message"]
        card = tmp_path / "resource" / "r_color" / "102030.png"
        assert cq_file_paths(sent) == [card.resolve()]
        with Image.open(card) as opened:
            assert opened.size == (256, 256)
            assert opened.convert("RGB").getpixel((0, 0)) == (16, 32, 48)
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_img_forwards_work_when_forwardgenerator_is_blocked_in_group(
    fake_onebot, tmp_path: Path
):
    from shinxbot.config import AppConfig
    from shinxbot.paths import RuntimePaths
    from shinxbot.runtime import BotRuntime

    write_json(
        tmp_path / "data" / "core" / "plugins.json",
        {"version": 1, "enabled": ["img", "forwardgenerator"], "external": {}},
    )
    config = AppConfig()
    config.onebot.api_base = fake_onebot.api_base
    config.onebot.listen_port = 0
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.access_token = "test-token"
    config.onebot.request_timeout = 5.0
    config.admin.operators = [10001]
    config.recovery.enabled = False
    runtime = BotRuntime(RuntimePaths.at(tmp_path), config)
    await runtime.start()
    try:
        fake_http = FakeHttp()
        fake_http.downloads["https://runtime.test/cat.png"] = png_bytes((1, 2, 3))
        runtime.manager.active["img"].ctx.http = fake_http
        fake_onebot.members[30001] = [20001]

        # Reproduce the affected group: forwardgenerator is blacklisted, img is not.
        runtime.policy(30001).add_block("forwardgenerator")
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 30001,
                "user_id": 20001,
                "message_id": 10,
                "message": "美图 加入 猫 [CQ:image,file=x.png,url=https://runtime.test/cat.png,id=1]",
                "raw_message": (
                    "美图 加入 猫 [CQ:image,file=x.png,url=https://runtime.test/cat.png,id=1]"
                ),
            }
        )
        assert "已加入 猫" in fake_onebot.find("send_msg", group_id=30001)[-1]["message"]

        # The user-facing forwardgenerator trigger is still blocked in this group.
        fake_onebot.clear()
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 30001,
                "user_id": 20001,
                "message_id": 11,
                "message": "转发\n10000 blocked direct trigger",
                "raw_message": "转发\n10000 blocked direct trigger",
            }
        )
        assert fake_onebot.find("send_group_forward_msg") == []

        # img list and img "all" use an internal renderer exemption only.
        fake_onebot.clear()
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 30001,
                "user_id": 20001,
                "message_id": 12,
                "message": "美图 列表",
                "raw_message": "美图 列表",
            }
        )
        forwards = fake_onebot.find("send_group_forward_msg", group_id=30001)
        assert len(forwards) == 1
        assert any("猫" in str(node) for node in forwards[0]["messages"])

        fake_onebot.clear()
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 30001,
                "user_id": 20001,
                "message_id": 13,
                "message": "猫 all",
                "raw_message": "猫 all",
            }
        )
        forwards = fake_onebot.find("send_group_forward_msg", group_id=30001)
        assert len(forwards) == 1
        assert any("file://" in str(node) for node in forwards[0]["messages"])
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_img_large_list_and_all_are_split_into_bounded_cards(tmp_path: Path):
    plugin, ctx = await make_plugin(Img, tmp_path)
    meta = MsgMeta("group", 20001, 30001, 90)

    # 500 albums would exceed QQ/NapCat's reliable forward-node count in one card.
    uuids = [f"album-{index}" for index in range(500)]
    plugin._belongs = {30001: uuids}
    plugin._uuid_name = {uuid: f"图集{index}" for index, uuid in enumerate(uuids)}
    plugin._image_size = {uuid: 1 for uuid in uuids}
    plugin._default_images = []
    plugin._uuid_groups = {}
    await plugin.on_message(make_message("美图 列表"), meta)
    assert len(ctx.bot.injected) == 2
    first, second = (payload["message"] for payload in ctx.bot.injected)
    assert "共 500 类 500 张（第 1/2 页）" in first
    assert "共 500 类 500 张（第 2/2 页）" in second
    # Each page has at most 15 merged content nodes (+ one header node).
    assert first.count("合并行") == 15
    assert second.count("合并行") == 2
    combined = first + second
    for index in range(500):
        assert f"图集{index}" in combined

    # "all" changes from legacy per-image nodes to bounded merged blocks for big albums.
    ctx.bot.clear()
    uuid = "large-album"
    album_dir = tmp_path / "resource" / "mt" / uuid
    album_dir.mkdir(parents=True)
    for index in range(35):
        (album_dir / str(index)).write_bytes(b"x")
    plugin._belongs = {30001: [uuid]}
    plugin._uuid_name = {uuid: "大猫"}
    plugin._image_size = {uuid: 35}
    plugin._default_images = []
    plugin._uuid_groups = {}
    await plugin.on_message(make_message("大猫 all"), meta)
    assert len(ctx.bot.injected) == 1
    all_message = ctx.bot.injected[0]["message"]
    assert all_message.count("合并行") == 4
    assert all_message.count("[CQ:image,") == 35
    assert "第 1 张" in all_message and "第 31 张" in all_message
