from __future__ import annotations

import io
import json
import random
import re
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.config import AppConfig
from shinxbot.paths import RuntimePaths
from shinxbot.plugin import PluginContext
from shinxbot.runtime import BotRuntime
from shinxbot_plugins import guessmap as guessmap_module
from shinxbot_plugins import nonogram as nonogram_module


# --------------------------------------------------------------------- stubs
class StubLogger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def info(self, message: str, *, source: str | None = None) -> None:
        self.infos.append(str(message))

    def warning(self, message: str, *, source: str | None = None) -> None:
        self.warnings.append(str(message))

    warn = warning

    def error(self, message: str, *, source: str | None = None) -> None:
        self.errors.append(str(message))


class StubBot:
    def __init__(self, qq: int = 10000) -> None:
        self._qq = qq
        self.ops: set[int] = set()
        self.group_admins: set[tuple[int, int]] = set()
        self.sent: list[tuple[MsgMeta, str]] = []
        self.attachments: list[list[dict[str, Any]]] = []
        self.calls: list[tuple[str, Any]] = []
        self.reaction_ok = True
        self.get_msg_results: dict[int, Any] = {}
        self._message_id = 100

    @property
    def qq(self) -> int:
        return self._qq

    def is_op(self, user_id: int) -> bool:
        return user_id in self.ops

    async def is_group_admin(self, group_id: int, user_id: int) -> bool:
        return (group_id, user_id) in self.group_admins

    async def send(self, message: str, meta: MsgMeta) -> Any:
        self._message_id += 1
        attachments: list[dict[str, Any]] = []
        for match in re.finditer(r"file=file://([^,\]\n]+)", message):
            path = Path(match.group(1))
            info: dict[str, Any] = {"path": match.group(1), "exists": path.is_file()}
            if path.is_file():
                try:
                    with Image.open(path) as image:
                        image.load()
                        rgb = image.convert("RGB")
                        info["size"] = rgb.size
                        info["image"] = rgb.copy()
                except Exception:
                    info["unreadable"] = True
            attachments.append(info)
        self.sent.append((meta, message))
        self.attachments.append(attachments)
        return {"status": "ok", "data": {"message_id": self._message_id}}

    async def call(self, action: str, payload: Any = None) -> Any:
        self.calls.append((action, payload))
        if action == "set_msg_emoji_like":
            return {"status": "ok" if self.reaction_ok else "failed"}
        if action == "get_msg":
            return self.get_msg_results.get(
                int(payload.get("message_id", 0)), {"status": "failed", "data": None}
            )
        return {"status": "ok", "data": {}}

    def texts(self) -> list[str]:
        return [text for _meta, text in self.sent]

    def last_text(self) -> str:
        return self.sent[-1][1]

    def last_attachments(self) -> list[dict[str, Any]]:
        return self.attachments[-1]

    def clear(self) -> None:
        self.sent.clear()
        self.attachments.clear()
        self.calls.clear()


class StubHttp:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.downloads: list[tuple[str, Path]] = []
        self.fail = False

    async def download(
        self,
        url: str,
        destination: str | Path,
        *,
        headers: dict[str, str] | None = None,
        use_proxy: bool = False,
        timeout: float | None = None,
    ) -> Path:
        target = Path(destination)
        self.downloads.append((url, target))
        if self.fail or url not in self.files:
            raise RuntimeError(f"cannot download {url}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.files[url])
        return target


async def make_plugin(
    tmp_path: Path,
    name: str,
    *,
    bot: StubBot | None = None,
    http: StubHttp | None = None,
) -> tuple[Any, PluginContext, BotRuntime, StubBot, StubHttp, StubLogger]:
    runtime = BotRuntime(RuntimePaths.at(tmp_path), AppConfig())
    stub_bot = bot or StubBot()
    stub_http = http or StubHttp()
    logger = StubLogger()
    runtime.bot = stub_bot  # type: ignore[assignment]
    runtime.http = stub_http  # type: ignore[assignment]
    runtime.log = logger  # type: ignore[assignment]
    ctx = PluginContext(runtime, name, asset_name=name, staged=True)
    module = guessmap_module if name == "guessmap" else nonogram_module
    plugin = module.PLUGIN(ctx)
    await plugin.setup()
    ctx._activate()
    return plugin, ctx, runtime, stub_bot, stub_http, logger


def make_message(
    text: str,
    *,
    gid: int = 30001,
    uid: int = 20001,
    mid: int = 1,
    message_type: str | None = None,
) -> tuple[Message, MsgMeta]:
    if message_type is None:
        message_type = "group" if gid else "private"
    meta = MsgMeta(message_type, uid, gid, mid)
    return Message(text=text, meta=meta), meta


async def deliver(
    plugin: Any,
    text: str,
    *,
    gid: int = 30001,
    uid: int = 20001,
    mid: int = 1,
    message_type: str | None = None,
) -> MsgMeta:
    message, meta = make_message(text, gid=gid, uid=uid, mid=mid, message_type=message_type)
    await plugin.on_message(message, meta)
    return meta


def parse_cq_files(text: str) -> list[str]:
    return re.findall(r"file=file://([^,\]\n]+)", text)


# ------------------------------------------------------------------- fixtures
def noise_image(size: tuple[int, int] = (640, 360), seed: int = 1) -> Image.Image:
    rng = random.Random(seed)
    return Image.frombytes("RGB", size, rng.randbytes(size[0] * size[1] * 3))


def flat_image(size: tuple[int, int] = (640, 360)) -> Image.Image:
    return Image.new("RGB", size, (100, 120, 140))


def save_image(image: Image.Image, path: Path, fmt: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format=fmt)
    return path


async def setup_guessmap(
    tmp_path: Path,
    specs: list[dict[str, Any]],
    *,
    bot: StubBot | None = None,
) -> tuple[Any, PluginContext, BotRuntime, StubBot, StubHttp, StubLogger]:
    images_root = tmp_path / "resource" / "guessmap" / "images"
    for index, spec in enumerate(specs):
        if "dir" in spec:
            directory = images_root / spec["dir"]
        else:
            directory = images_root / spec["file_path"]
        directory.mkdir(parents=True, exist_ok=True)
        for file_index, name in enumerate(spec.get("images", ["map.png"])):
            if name.endswith(".txt") or name.endswith(".gif"):
                (directory / name).write_text("ignored", encoding="utf-8")
                continue
            size = spec.get("size", (640, 360))
            if spec.get("flat"):
                image = flat_image(size)
            else:
                image = noise_image(size, seed=index * 10 + file_index + 1)
            save_image(image, directory / name)
        for name, content in spec.get("raw_files", {}).items():
            (directory / name).write_bytes(content)
    plugin, ctx, runtime, stub_bot, stub_http, logger = await make_plugin(
        tmp_path, "guessmap", bot=bot
    )
    config = [
        {key: spec[key] for key in ("file_path", "answer", "alias") if key in spec}
        for spec in specs
        if "file_path" in spec and "answer" in spec
    ]
    ctx.save_config(config, "maps.json")
    await plugin.reload_state(None)
    return plugin, ctx, runtime, stub_bot, stub_http, logger


def cache_pngs(plugin: Any) -> list[Path]:
    return sorted(plugin.cache_root.glob("*.png"))


# ================================================================== guessmap
@pytest.mark.asyncio
async def test_guessmap_missing_and_malformed_config(tmp_path: Path):
    plugin, ctx, runtime, bot, _http, logger = await make_plugin(tmp_path, "guessmap")

    # First run creates default config files and registers the image backup.
    assert json.loads((ctx.config_dir / "maps.json").read_text(encoding="utf-8")) == []
    cooldown = json.loads((ctx.config_dir / "cooldown.json").read_text(encoding="utf-8"))
    assert cooldown["default_guess_cooldown"] == 4
    assert cooldown["scope"] == {}
    snapshot = runtime.backup.snapshot()
    assert plugin.ctx.name in snapshot
    entries = snapshot[plugin.ctx.name]
    assert len(entries) == 1
    assert entries[0].path == plugin.images_dir
    assert str(entries[0].rele_path) == "resource/guessmap/images"

    assert await plugin.reload_state(None) is False
    await deliver(plugin, "*guess_check")
    assert bot.last_text() == "guessmap状态: 可用地图=0, 可用图片=0"
    await deliver(plugin, "*guess_start_easy")
    assert bot.last_text() == (
        "题库未就绪，请检查 ./resource/guessmap/images 与 ./config/plugins/guessmap/maps.json"
    )
    assert cache_pngs(plugin) == []

    # Malformed JSON must not crash setup/reload or the start command.
    maps_path = ctx.config_dir / "maps.json"
    maps_path.write_text("{not valid json", encoding="utf-8")
    assert await plugin.reload_state(None) is False
    await deliver(plugin, "*guess_start")
    assert bot.last_text().startswith("题库未就绪")

    # A valid entry without screenshots is ignored; once a map is present it loads.
    maps = [
        {"file_path": "不存在/地图", "answer": "Missing"},
        {"file_path": "合集/大厅1", "answer": "地图甲", "alias": ["Alpha"]},
    ]
    maps_path.write_text(json.dumps(maps, ensure_ascii=False), encoding="utf-8")
    assert await plugin.reload_state(None) is False
    valid_dir = plugin.images_dir / "合集" / "大厅1"
    save_image(noise_image((320, 180)), valid_dir / "a.png")
    (valid_dir / "notes.txt").write_text("ignored", encoding="utf-8")
    assert await plugin.reload_state(None) is True
    assert len(plugin.maps) == 1
    assert plugin.maps[0].answer == "地图甲"
    assert "alpha" in plugin.maps[0].aliases
    assert plugin.maps[0].images == [str((valid_dir / "a.png").resolve())]
    await deliver(plugin, "*guess_check")
    assert bot.last_text() == (
        "guessmap状态: 可用地图=1, 可用图片=1\n"
        "合集大厅统计(仅统计已存在截图的地图):\n"
        "- 合集 (1)\n"
        "  - 大厅1: 1"
    )
    assert any("failed to load maps" in item for item in logger.warnings)


@pytest.mark.asyncio
async def test_guessmap_help_cd_permissions_and_persistence(tmp_path: Path):
    plugin, ctx, _runtime, bot, _http, _logger = await setup_guessmap(
        tmp_path,
        [{"file_path": "合集/大厅1", "answer": "测试地图"}],
    )
    await deliver(plugin, "*guess.help")
    assert bot.last_text() == guessmap_module.DETAIL_HELP
    await deliver(plugin, "*guess_help")
    assert bot.last_text() == guessmap_module.DETAIL_HELP
    assert await plugin.help(None, HelpLevel.PUBLIC_ONLY) == guessmap_module.PLUGIN_HELP

    await deliver(plugin, "*guess_cd")
    assert bot.last_text() == "当前提示冷却: 每猜 4 次可使用 1 次 roll/hint（二选一）"
    await deliver(plugin, "*guess_cd 2", uid=20002)
    assert bot.last_text() == "只有群管理员或OP可以设置冷却"
    assert plugin._get_assist_cooldown_guess("g30001") == 4

    # Group admins and bot operators may set the per-scope cooldown.
    bot.group_admins.add((30001, 20003))
    await deliver(plugin, "*guess_cd 2", uid=20003)
    assert bot.last_text() == "已设置本会话提示冷却为: 2"
    saved = json.loads((ctx.config_dir / "cooldown.json").read_text(encoding="utf-8"))
    assert saved == {"default_guess_cooldown": 4, "scope": {"g30001": 2}}
    await deliver(plugin, "*guess_cd", uid=20004)
    assert bot.last_text() == "当前提示冷却: 每猜 2 次可使用 1 次 roll/hint（二选一）"
    await deliver(plugin, "*guess_cd", gid=0, uid=20002)
    assert bot.last_text() == "当前提示冷却: 每猜 4 次可使用 1 次 roll/hint（二选一）"

    bot.ops.add(20002)
    await deliver(plugin, "*guess_cd 0", gid=0, uid=20002)
    assert bot.last_text() == "已设置本会话提示冷却为: 0"
    saved = json.loads((ctx.config_dir / "cooldown.json").read_text(encoding="utf-8"))
    assert saved["scope"]["u20002"] == 0
    await deliver(plugin, "*guess_cd", gid=0, uid=20002)
    assert bot.last_text() == "当前提示冷却: 0（roll/hint 不受猜测次数限制）"
    await deliver(plugin, "*guess_cd -3", gid=0, uid=20002)
    assert bot.last_text() == "冷却次数不能小于0"
    await deliver(plugin, "*guess_cd abc", gid=0, uid=20002)
    assert bot.last_text() == "已设置本会话提示冷却为: 0"

    # Reload reads edited values (clamping negatives and parsing leading ints).
    (ctx.config_dir / "cooldown.json").write_text(
        json.dumps(
            {
                "default_guess_cooldown": 3,
                "scope": {"g30001": -5, "u20002": "2x"},
            }
        ),
        encoding="utf-8",
    )
    assert await plugin.reload_state(None) is True
    await deliver(plugin, "*guess_cd", gid=0, uid=20005)
    assert bot.last_text() == "当前提示冷却: 每猜 3 次可使用 1 次 roll/hint（二选一）"
    await deliver(plugin, "*guess_cd", gid=0, uid=20002)
    assert bot.last_text() == "当前提示冷却: 每猜 2 次可使用 1 次 roll/hint（二选一）"
    await deliver(plugin, "*guess_cd", uid=20003)
    assert bot.last_text() == "当前提示冷却: 0（roll/hint 不受猜测次数限制）"

    # A corrupt/object-less cooldown file is ignored gracefully (default 4).
    (ctx.config_dir / "cooldown.json").write_text("[]", encoding="utf-8")
    assert await plugin.reload_state(None) is True
    await deliver(plugin, "*guess_cd", uid=20005)
    assert bot.last_text() == "当前提示冷却: 每猜 4 次可使用 1 次 roll/hint（二选一）"
    (ctx.config_dir / "cooldown.json").write_text("{bad", encoding="utf-8")
    assert await plugin.reload_state(None) is True
    await deliver(plugin, "*guess_cd", uid=20005)
    assert bot.last_text() == "当前提示冷却: 每猜 4 次可使用 1 次 roll/hint（二选一）"


def test_guessmap_crop_math_and_helpers():
    assert guessmap_module.get_center_16_9_region(640, 360) == (0, 0, 640, 360)
    assert guessmap_module.get_center_16_9_region(400, 300) == (0, 37, 400, 225)
    # 104 * 9 / 16 = 58.5 -> C++ std::round gives 59, Python round would give 58.
    assert guessmap_module.get_center_16_9_region(104, 200) == (0, 70, 104, 59)
    assert guessmap_module.get_center_16_9_region(0, 10) == (0, 0, 0, 0)

    calls: list[tuple[int, int]] = []

    def fixed(low: int, high: int) -> int:
        calls.append((low, high))
        return low

    assert guessmap_module.resolve_start_crop("*guess_start_easy", fixed) == 256
    assert guessmap_module.resolve_start_crop("*guess_start_hard", fixed) == 128
    assert guessmap_module.resolve_start_crop("*guess_start_ultra", fixed) == 64
    assert guessmap_module.resolve_start_crop("*guess_start_hard more", fixed) == 128
    assert guessmap_module.resolve_start_crop("*guess_start_imp", fixed) == 8
    assert calls[-1] == (8, 16)
    assert guessmap_module.resolve_start_crop("*guess_start_whatever", fixed) == 16
    assert calls[-1] == (16, 256)
    assert guessmap_module.resolve_start_crop("*guess_start", fixed) == 256
    assert guessmap_module.resolve_start_crop("*guess_start_", fixed) == 256
    # Uppercase mode names are not prefix-matched; after lower-casing they are
    # in the allow-list, so the C++ code falls through to the easy crop.
    assert guessmap_module.resolve_start_crop("*guess_start_HARD", fixed) == 256
    assert guessmap_module.resolve_start_crop("*guess_start_foo bar", fixed) == 16
    assert guessmap_module.get_guess_arg("*guess  Answer  ") == "Answer"
    assert guessmap_module.get_guess_arg("*guess") == ""
    assert guessmap_module.get_guess_arg("*guess_cd") == "_cd"

    assert guessmap_module.normalize_answer(" Test-Map! 地图：甲，A_B。… ") == "testmap地图甲ab"
    assert guessmap_module.parse_collection_and_hall("合集\\大厅 / 子") == ("合集", "大厅")
    assert guessmap_module.parse_collection_and_hall("独立") == ("独立", "(未分大厅)")

    assert guessmap_module.is_nonsense(flat_image((64, 64))) is True
    assert guessmap_module.is_nonsense(noise_image((64, 64))) is False
    assert guessmap_module.is_nonsense(Image.new("RGB", (0, 0))) is True


@pytest.mark.asyncio
async def test_guessmap_start_modes_crop_images_and_variance(tmp_path: Path):
    plugin, _ctx, _runtime, bot, _http, _logger = await setup_guessmap(
        tmp_path,
        [{"file_path": "合集/大厅1", "answer": "测试地图", "alias": ["Test Map"]}],
    )
    plugin.rng = random.Random(12345)
    sid = "g30001"
    expected_sizes = {
        "*guess_start_hard": (128, 128),
        "*guess_start_ultra": (64, 64),
        "*guess_start_easy": (256, 256),
        "*guess_start_unknown_mode": None,
    }
    mid = 100
    for command, expected in expected_sizes.items():
        mid += 1
        bot.clear()
        await deliver(plugin, command, mid=mid)
        assert len(bot.sent) == 1
        text = bot.last_text()
        assert text.startswith("这个截图是出自哪张图呢？\n输入*guess 你的答案 以回答\n")
        files = parse_cq_files(text)
        assert len(files) == 1
        attachment = bot.last_attachments()[0]
        assert attachment["exists"] is True
        if expected is not None:
            assert attachment["size"] == expected
        else:
            assert 16 <= attachment["size"][0] == attachment["size"][1] <= 256
        state = plugin.sessions[sid]
        assert state.active is True
        assert state.crop_size == attachment["size"][0]
        assert Path(files[0]).is_file()
        assert plugin.cooldown[sid] > time.monotonic()

        # Starting a second round in the same chat is rejected.
        bot.clear()
        await deliver(plugin, "*guess_start_easy", mid=mid)
        assert bot.last_text() == "请先输入*guess_giveup结束目前的题目！"
        assert plugin.sessions[sid] is state

        # Give up after bypassing the 45 second protection and verify cleanup.
        plugin.cooldown[sid] = 0.0
        bot.clear()
        await deliver(plugin, "*guess_giveup", mid=mid)
        reveal = bot.last_attachments()[0]
        assert reveal["exists"] is True
        assert reveal["size"] == (640, 360)
        assert bot.last_text().startswith("你放弃了！答案是：测试地图。")
        assert sid not in plugin.sessions
        assert sid not in plugin.cooldown
        assert cache_pngs(plugin) == []

    # imp gives a random crop between 8 and 16 inclusive.
    bot.clear()
    await deliver(plugin, "*guess_start_imp", mid=300)
    state = plugin.sessions[sid]
    assert 8 <= state.crop_size <= 16
    assert bot.last_attachments()[0]["size"] == (state.crop_size, state.crop_size)
    plugin.cooldown[sid] = 0.0
    await deliver(plugin, "*guess_giveup", mid=300)

    # Flat images are filtered by variance when possible; tiny play areas fail.
    flat_specs = [{"file_path": "合集/大厅1", "answer": "测试地图", "flat": True}]
    plugin2, _ctx2, _runtime2, bot2, _http2, _logger2 = await setup_guessmap(
        tmp_path / "flat", flat_specs
    )
    plugin2.rng = random.Random(1)
    await deliver(plugin2, "*guess_start_ultra", mid=1)
    # All 20 candidate crops are flat, so the last random position is used anyway.
    assert plugin2.sessions["g30001"].crop_size == 64
    assert bot2.last_attachments()[0]["size"] == (64, 64)


@pytest.mark.asyncio
async def test_guessmap_corrupt_and_small_images_are_skipped(tmp_path: Path):
    # Only a corrupt png exists: start must fail gracefully, not raise.
    plugin, ctx, _runtime, bot, _http, logger = await setup_guessmap(
        tmp_path,
        [
            {
                "file_path": "合集/大厅1",
                "answer": "测试地图",
                "images": [],
                "raw_files": {"bad.png": b"this is not an image"},
            }
        ],
    )
    assert len(plugin.maps) == 1
    await deliver(plugin, "*guess_start_hard")
    assert bot.last_text().startswith("题库未就绪，请检查 ")
    assert plugin.sessions == {}
    assert cache_pngs(plugin) == []

    # Add a valid image: retries eventually skip the corrupt one.
    valid_dir = plugin.images_dir / "合集" / "大厅1"
    save_image(noise_image((640, 360)), valid_dir / "good.png")
    assert await plugin.reload_state(None) is True
    plugin.rng = random.Random(4)
    bot.clear()
    await deliver(plugin, "*guess_start_hard")
    assert "g30001" in plugin.sessions
    assert plugin.sessions["g30001"].source_image.endswith("good.png")

    # A valid but too-small image: easy fails, hard succeeds.
    small_dir = tmp_path / "small"
    plugin_small, _ctx_small, _rt_small, bot_small, _http_small, _log_small = await setup_guessmap(
        small_dir,
        [
            {
                "file_path": "小图",
                "answer": "小地图",
                "images": ["tiny.png"],
                "size": (240, 140),
            }
        ],
    )
    plugin_small.rng = random.Random(2)
    await deliver(plugin_small, "*guess_start_easy", mid=1)
    assert bot_small.last_text().startswith("题库未就绪")
    assert plugin_small.sessions == {}
    await deliver(plugin_small, "*guess_start_hard", mid=2)
    assert plugin_small.sessions["g30001"].crop_size == 128
    assert bot_small.last_attachments()[0]["size"] == (128, 128)


@pytest.mark.asyncio
async def test_guessmap_check_grouping_and_recent_history(tmp_path: Path):
    specs = [
        {
            "file_path": "合集/大厅1",
            "answer": "地图甲",
            "alias": ["Alpha", 123],
            "images": ["a1.png", "a2.jpg", "ignored.txt", "ignored.gif"],
        },
        {"file_path": "合集\\大厅2", "answer": "地图乙", "images": ["b.png"]},
        {"file_path": "独立图", "answer": "地图丙", "images": ["c.png"]},
        {"file_path": "不存在/地图", "answer": "地图丁", "images": []},
    ]
    plugin, _ctx, _runtime, bot, _http, _logger = await setup_guessmap(tmp_path, specs)
    assert len(plugin.maps) == 3
    await deliver(plugin, "*guess_check")
    assert bot.last_text() == (
        "guessmap状态: 可用地图=3, 可用图片=4\n"
        "合集大厅统计(仅统计已存在截图的地图):\n"
        "- 合集 (2)\n"
        "  - 大厅1: 1\n"
        "  - 大厅2: 1\n"
        "- 独立图 (1)\n"
        "  - (未分大厅): 1"
    )
    assert plugin.maps[0].aliases >= {"地图甲", "alpha"}

    plugin.rng = random.Random(7)
    sid = "g30001"
    chosen: list[int] = []
    for index in range(6):
        mid = 500 + index * 2
        await deliver(plugin, "*guess_start_hard", mid=mid)
        assert sid in plugin.sessions
        chosen.append(plugin.sessions[sid].map_index)
        plugin.cooldown[sid] = 0.0
        await deliver(plugin, "*guess_giveup", mid=mid + 1)
        assert sid not in plugin.sessions
    assert set(chosen[:3]) == {0, 1, 2}
    # Once every map is in the recent history, the C++ code falls back to the
    # full pool, so later picks may repeat any map.
    assert all(map_index in {0, 1, 2} for map_index in chosen)
    assert len(plugin.recent_map_history[sid]) == 3

    plugin.recent_map_history["other"] = type(plugin.recent_map_history[sid])(maxlen=10)
    for map_index in [0, 1, 0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]:
        plugin._record_recent_map("other", map_index)
    history = list(plugin.recent_map_history["other"])
    assert len(history) == 10
    assert history == [2, 3, 4, 5, 6, 7, 8, 9, 10, 11]
    assert len(set(history)) == len(history)
    assert history[-1] == 11
    # Picking for a scope without fresh candidates falls back to all maps.
    plugin.recent_map_history[sid] = type(plugin.recent_map_history[sid])([0, 1, 2], maxlen=10)
    assert plugin._pick_map_index(sid) in {0, 1, 2}


@pytest.mark.asyncio
async def test_guessmap_wrong_and_correct_guess_responses(tmp_path: Path):
    plugin, _ctx, _runtime, bot, _http, _logger = await setup_guessmap(
        tmp_path,
        [{"file_path": "合集/大厅1", "answer": "Test Map!", "alias": ["别名"]}],
    )
    plugin.rng = random.Random(42)
    sid = "g30001"
    await deliver(plugin, "*guess_start_hard", mid=10)
    state = plugin.sessions[sid]
    hint_path = state.hint_images[0]
    assert Path(hint_path).is_file()

    def last_reaction() -> tuple[str, Any]:
        for action, payload in reversed(bot.calls):
            if action == "set_msg_emoji_like":
                return action, payload
        raise AssertionError("no reaction was sent")

    # Active session with no argument: reacts "10068" (no text while API succeeds).
    bot.clear()
    await deliver(plugin, "*guess", mid=11)
    action, payload = last_reaction()
    assert payload == {"message_id": 11, "emoji_id": "10068"}
    assert bot.texts() == []
    assert state.total_guess_count == 0

    # Wrong guess with a working emoji API: only the reaction, no fallback text.
    await deliver(plugin, "*guess wrong", mid=12)
    action, payload = last_reaction()
    assert payload == {"message_id": 12, "emoji_id": "424"}
    assert bot.texts() == []
    assert state.total_guess_count == 1
    assert state.guessed_users == {20001}
    assert state.active is True
    assert Path(hint_path).is_file()

    # Failed emoji API falls back to a CQ reply with the original template.
    bot.reaction_ok = False
    bot.clear()
    await deliver(plugin, "*guess wrong2", mid=13)
    assert bot.texts() == ["[CQ:reply,id=13]答案错误"]
    assert state.total_guess_count == 2

    # Every eighth wrong guess re-sends all hint images with the C++ template.
    for count in range(3, 8):
        await deliver(plugin, "*guess wrong" + str(count), mid=20 + count)
    assert state.total_guess_count == 7
    assert bot.last_text() == "[CQ:reply,id=27]答案错误"
    bot.clear()
    await deliver(plugin, "*guess wrong8", mid=28)
    assert state.total_guess_count == 8
    assert len(bot.sent) == 2
    assert bot.texts()[0] == "[CQ:reply,id=28]答案错误"
    assert bot.texts()[1].startswith("你的猜测是错误的！你的题目是：\n[CQ:image,file=file://")
    assert parse_cq_files(bot.texts()[1]) == [str(Path(hint_path).resolve())]
    assert state.active is True

    # Correct alias guess (normalized "别 名！" -> "别名"). It is not the
    # user's first guess; fast solve still picks the alien reaction.
    bot.clear()
    await deliver(plugin, "*guess 别 名！", mid=29)
    assert any(
        action == "set_msg_emoji_like" and payload["emoji_id"] == "128125"
        for action, payload in bot.calls
    )
    assert bot.texts()[0] == "[CQ:reply,id=29]外星人啊"
    reveal_text = bot.texts()[-1]
    assert reveal_text.startswith("你猜对了！答案是：Test Map!。")
    assert reveal_text.endswith(",id=40000]")
    reveal_files = parse_cq_files(reveal_text)
    assert len(reveal_files) == 1
    assert Path(reveal_files[0]).name == "g30001_reveal.png"
    assert bot.last_attachments()[0]["exists"] is True
    assert bot.last_attachments()[0]["size"] == (640, 360)
    assert sid not in plugin.sessions
    assert sid not in plugin.cooldown
    assert cache_pngs(plugin) == []
    assert not Path(hint_path).exists()

    # Wrong answer while no game is active: react "10068" / fallback "?".
    bot.clear()
    await deliver(plugin, "*guess something", mid=30)
    assert any(
        action == "set_msg_emoji_like" and payload["emoji_id"] == "10068"
        for action, payload in bot.calls
    )
    assert bot.texts() == ["[CQ:reply,id=30]?"]

    # Not-first, slow correct answer uses reaction 9989 with no text fallback.
    bot.reaction_ok = True
    await deliver(plugin, "*guess_start_hard", mid=40)
    state = plugin.sessions[sid]
    state.started_at -= 100.0
    state.guessed_users.add(20001)
    bot.clear()
    bot.reaction_ok = False
    await deliver(plugin, "*guess testmap", mid=41)
    assert any(
        action == "set_msg_emoji_like" and payload["emoji_id"] == "9989"
        for action, payload in bot.calls
    )
    assert len(bot.sent) == 1
    assert bot.last_text().startswith("你猜对了！答案是：Test Map!。")
    assert bot.last_attachments()[0]["exists"] is True
    assert cache_pngs(plugin) == []


@pytest.mark.asyncio
async def test_guessmap_giveup_cooldown_and_reveal_after_roll(tmp_path: Path):
    plugin, _ctx, _runtime, bot, _http, _logger = await setup_guessmap(
        tmp_path, [{"file_path": "合集/大厅1", "answer": "揭晓地图"}]
    )
    plugin.rng = random.Random(11)
    sid = "u20002"
    await deliver(plugin, "*guess_start_hard", gid=0, uid=20002, mid=1)
    state = plugin.sessions[sid]
    initial_hint = state.hint_images[0]
    assert Path(initial_hint).is_file()
    bot.clear()
    await deliver(plugin, "*guess_giveup", gid=0, uid=20002, mid=2)
    assert bot.last_text() == "刚开局，先猜一会再放弃吧。"
    assert state.active is True
    assert Path(initial_hint).is_file()

    # No active game for another user: giveup is silently ignored.
    bot.clear()
    await deliver(plugin, "*guess_giveup", gid=0, uid=20003, mid=3)
    assert bot.sent == []

    # Grant assistance without guess cooldown, roll once, then give up.
    bot.ops.add(20002)
    await deliver(plugin, "*guess_cd 0", gid=0, uid=20002, mid=4)
    bot.clear()
    await deliver(plugin, "*guess_roll", gid=0, uid=20002, mid=5)
    assert bot.last_text().startswith("已重roll同尺寸新位置，以下是当前全部提示图：\n")
    assert len(state.tracks) == 2
    assert len(state.hint_images) == 2
    first_box = state.tracks[0]
    second_box = state.tracks[1]
    assert (first_box.left, first_box.top) != (second_box.left, second_box.top)
    assert state.assist_used_count == 0
    assert Path(initial_hint).is_file()

    plugin.cooldown[sid] = time.monotonic() - 1.0
    bot.clear()
    await deliver(plugin, "*guess_giveup", gid=0, uid=20002, mid=6)
    text = bot.last_text()
    assert text.startswith("你放弃了！答案是：揭晓地图。")
    reveal = bot.last_attachments()[0]
    assert reveal["exists"] is True
    assert reveal["size"] == (640, 360)
    pixels: Image.Image = reveal["image"]
    for box in state.tracks:
        x = box.left - 0
        y = box.top - 0
        assert pixels.getpixel((x, y)) == (255, 0, 0)
        assert pixels.getpixel((x + 3, y + 3)) == (255, 0, 0)
        assert pixels.getpixel((x + 10, y + 10)) != (255, 0, 0)
    assert sid not in plugin.sessions
    assert sid not in plugin.cooldown
    assert cache_pngs(plugin) == []


@pytest.mark.asyncio
async def test_guessmap_assist_unlimited_hints_rolls_and_track_replacement(
    tmp_path: Path,
):
    plugin, _ctx, _runtime, bot, _http, _logger = await setup_guessmap(
        tmp_path, [{"file_path": "合集/大厅1", "answer": "测试地图"}]
    )
    plugin.rng = random.Random(99)
    bot.ops.add(90001)
    sid = "g30001"
    await deliver(plugin, "*guess_start_hard", mid=1)
    state = plugin.sessions[sid]
    assert state.crop_size == 128
    assert state.image_seq == 1
    first_hint = state.hint_images[0]
    assert Path(first_hint).name == "g30001_hint_0.png"

    # No guesses yet: hint is blocked by the default cooldown of 4 guesses.
    bot.clear()
    await deliver(plugin, "*guess_hint", mid=2)
    assert any(
        action == "set_msg_emoji_like" and payload["emoji_id"] == "424"
        for action, payload in bot.calls
    )
    assert bot.last_text() == "[CQ:reply,id=2]才刚提示过啦~再猜一猜！"
    assert state.crop_size == 128
    assert state.hint_count == 0
    assert state.hint_images == [first_hint]

    for count in range(4):
        await deliver(plugin, "*guess wrong" + str(count), mid=10 + count)
    assert state.total_guess_count == 4
    bot.clear()
    await deliver(plugin, "*guess_hint", mid=20)
    expanded_text = bot.last_text()
    assert expanded_text.startswith("已扩大提示范围，以下是当前全部提示图：\n")
    assert state.crop_size == 160
    assert state.hint_count == 1
    assert state.assist_used_count == 1
    assert state.image_seq == 2
    second_hint = state.hint_images[0]
    assert Path(second_hint).name == "g30001_hint_1.png"
    assert second_hint != first_hint
    assert not Path(first_hint).exists()
    assert Path(second_hint).is_file()
    assert state.temp_files == [second_hint]
    assert state.tracks[0].left == state.left
    assert state.tracks[0].crop_size == 160
    assert parse_cq_files(expanded_text) == [str(Path(second_hint).resolve())]
    assert bot.last_attachments()[0]["exists"] is True
    assert bot.last_attachments()[0]["size"] == (160, 160)

    # Used assist is spent; 4 more guesses earn the next one.
    bot.clear()
    await deliver(plugin, "*guess_hint", mid=21)
    assert bot.last_text() == "[CQ:reply,id=21]才刚提示过啦~再猜一猜！"
    for count in range(4):
        await deliver(plugin, "*guess wrong" + str(count), mid=30 + count)
    assert state.total_guess_count == 8
    bot.clear()
    await deliver(plugin, "*guess_hint", mid=40)
    assert state.crop_size == 192
    assert state.hint_count == 2
    assert state.assist_used_count == 2
    assert state.image_seq == 3
    third_hint = state.hint_images[0]
    assert Path(third_hint).name == "g30001_hint_2.png"
    assert not Path(second_hint).exists()
    assert state.temp_files == [third_hint]

    # Operator sets this group's assist cooldown to zero: hints/rolls are free
    # for the rest of the game and ignore the usage caps.
    await deliver(plugin, "*guess_cd 0", uid=90001, mid=50)
    assert bot.last_text() == "已设置本会话提示冷却为: 0"
    bot.clear()
    await deliver(plugin, "*guess_roll", mid=51)
    roll_text = bot.last_text()
    assert roll_text.startswith("已重roll同尺寸新位置，以下是当前全部提示图：\n")
    assert len(state.tracks) == 2
    assert state.current_track == 1
    assert state.roll_count == 1
    assert state.assist_used_count == 2
    assert len(state.hint_images) == 2
    assert state.hint_images[0] == third_hint
    rolled_hint = state.hint_images[1]
    assert Path(rolled_hint).name == "g30001_hint_3.png"
    assert len(parse_cq_files(roll_text)) == 2
    assert [a["path"] for a in bot.last_attachments()] == [
        str(Path(p).resolve()) for p in state.hint_images
    ]

    # Hint expands the current (rolled) track in place and replaces its image.
    await deliver(plugin, "*guess_hint", mid=52)
    assert state.crop_size == 224
    assert state.hint_count == 3
    assert state.assist_used_count == 2
    assert len(state.tracks) == 2
    assert state.tracks[1].crop_size == 224
    assert state.tracks[1].left == state.left
    replaced_hint = state.hint_images[1]
    assert Path(replaced_hint).name == "g30001_hint_4.png"
    assert not Path(rolled_hint).exists()
    assert Path(third_hint).is_file()
    assert state.hint_images[0] == third_hint
    assert state.temp_files == [third_hint, replaced_hint]

    # With cooldown 0 the C++ code ignores the 4-roll / 6-hint usage caps.
    for _ in range(4):
        await deliver(plugin, "*guess_roll", mid=60)
        assert bot.last_text().startswith("已重roll同尺寸新位置")
    assert state.roll_count == 5
    assert len(state.tracks) == 6
    assert len(state.hint_images) == 6
    assert state.assist_used_count == 2
    await deliver(plugin, "*guess_hint", mid=61)
    assert state.hint_count == 4
    assert state.crop_size == 256
    assert len(state.hint_images) == 6
    for path in state.temp_files:
        assert Path(path).is_file()
    assert sorted(p.name for p in cache_pngs(plugin)) == sorted(
        Path(p).name for p in state.temp_files
    )


@pytest.mark.asyncio
async def test_guessmap_assist_caps_with_positive_cooldown(tmp_path: Path):
    plugin, _ctx, _runtime, bot, _http, _logger = await setup_guessmap(
        tmp_path, [{"file_path": "合集/大厅1", "answer": "测试地图"}]
    )
    plugin.rng = random.Random(3)
    sid = "u20002"
    await deliver(plugin, "*guess_start_hard", gid=0, uid=20002, mid=1)
    state = plugin.sessions[sid]
    # 640x360 playable: six 32px expansions fit (128 -> 320), so the next
    # attempt fails strictly because of the six-hint cap.
    for hint_index in range(6):
        state.total_guess_count = (hint_index + 1) * 4
        bot.clear()
        await deliver(plugin, "*guess_hint", gid=0, uid=20002, mid=10 + hint_index)
        assert bot.last_text().startswith("已扩大提示范围")
        assert state.hint_count == hint_index + 1
        assert state.crop_size == 128 + 32 * (hint_index + 1)
        assert state.assist_used_count == hint_index + 1
    assert state.image_seq == 7
    assert state.hint_images[0].endswith("u20002_hint_6.png")
    state.total_guess_count = 28
    bot.clear()
    await deliver(plugin, "*guess_hint", gid=0, uid=20002, mid=30)
    assert bot.last_text() == "hint次数已达上限或已到边界，无法继续扩大。"
    assert state.hint_count == 6
    assert state.assist_used_count == 6
    assert state.crop_size == 320

    # Restart and test the four-roll cap with a positive cooldown.
    plugin.cooldown[sid] = 0.0
    await deliver(plugin, "*guess_giveup", gid=0, uid=20002, mid=31)
    await deliver(plugin, "*guess_start_hard", gid=0, uid=20002, mid=32)
    state = plugin.sessions[sid]
    state.total_guess_count = 20
    for roll_index in range(4):
        bot.clear()
        await deliver(plugin, "*guess_roll", gid=0, uid=20002, mid=40 + roll_index)
        assert bot.last_text().startswith("已重roll同尺寸新位置")
        assert state.roll_count == roll_index + 1
        assert state.assist_used_count == roll_index + 1
    assert len(state.tracks) == 5
    assert len(state.hint_images) == 5
    bot.clear()
    await deliver(plugin, "*guess_roll", gid=0, uid=20002, mid=50)
    assert bot.last_text() == "roll次数已达上限或无法继续roll。"
    assert state.roll_count == 4
    assert state.assist_used_count == 4
    assert len(state.tracks) == 5


# ================================================================== nonogram
def level_config_entry(data: list[list[bool]], pic: str) -> dict[str, Any]:
    return {"data": [[bool(cell) for cell in row] for row in data], "pic": pic}


SMALL_DATA = [
    [True, True, False, False, False],
    [True, False, False, False, False],
    [False, False, True, False, False],
    [False, False, False, False, False],
    [False, False, False, False, True],
]


def make_levels() -> list[dict[str, Any]]:
    data6 = [[False] * 6 for _ in range(6)]
    for i, j in [(0, 0), (1, 1), (1, 2), (2, 2), (3, 3), (3, 4), (4, 4), (5, 5)]:
        data6[i][j] = True
    data7 = [[False] * 7 for _ in range(7)]
    for i in range(7):
        data7[i][i] = True
        data7[i][6 - i] = True
    return [
        level_config_entry(SMALL_DATA, "answer_small.png"),
        level_config_entry(data6, "answer_six.png"),
        level_config_entry(data7, "answer_seven.png"),
    ]


async def setup_nonogram(
    tmp_path: Path,
    levels: list[dict[str, Any]] | None = None,
    *,
    bot: StubBot | None = None,
) -> tuple[Any, PluginContext, BotRuntime, StubBot, StubHttp, StubLogger]:
    if levels is None:
        levels = make_levels()
    plugin, ctx, runtime, stub_bot, stub_http, logger = await make_plugin(
        tmp_path, "nonogram", bot=bot
    )
    ctx.save_config(levels, "nonogram.json")
    await plugin.reload_state(None)
    # A synthetic answer picture for the first level.
    save_image(noise_image((120, 80), seed=5), plugin.answer_dir / "answer_small.png")
    return plugin, ctx, runtime, stub_bot, stub_http, logger


def build_submission(
    plugin: Any,
    level: Any,
    *,
    filled: set[tuple[int, int]] | None = None,
    holes: set[tuple[int, int]] | None = None,
) -> Image.Image:
    """Render a solved screenshot: fill target cells, optionally clear holes."""

    image = nonogram_module.render_puzzle(level.row_clues, level.col_clues, font=plugin._get_font())
    layout = nonogram_module.compute_layout(level.row_clues, level.col_clues)
    draw = ImageDraw.Draw(image)
    cells = (
        filled
        if filled is not None
        else {
            (i, j)
            for i in range(len(level.data))
            for j in range(len(level.data[0]))
            if level.data[i][j]
        }
    )
    for i, j in cells:
        x = layout.col_header + 50 * j
        y = layout.row_header + 50 * i
        draw.rectangle([x, y, x + 49, y + 49], fill=(0, 0, 0))
    for i, j in holes or set():
        x = layout.col_header + 50 * j
        y = layout.row_header + 50 * i
        draw.rectangle([x, y, x + 49, y + 49], fill=nonogram_module.BACKGROUND_COLOR)
    return image


def png_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def nonogram_pngs(plugin: Any) -> list[Path]:
    return sorted(plugin.nonogram_dir.glob("*.png"))


@pytest.mark.asyncio
async def test_nonogram_missing_malformed_config_and_backup(tmp_path: Path):
    plugin, ctx, runtime, bot, _http, logger = await make_plugin(tmp_path, "nonogram")
    assert json.loads((ctx.config_dir / "nonogram.json").read_text(encoding="utf-8")) == []
    assert plugin.levels == []
    snapshot = runtime.backup.snapshot()
    entries = snapshot[plugin.ctx.name]
    assert len(entries) == 1
    assert entries[0].path == plugin.answer_dir
    assert str(entries[0].rele_path) == "resource/nonogram/answer"
    assert plugin.answer_dir.is_dir()

    await deliver(plugin, "*nonogram.help")
    assert bot.last_text() == nonogram_module.HELP_MESSAGE
    assert await plugin.help(None, HelpLevel.PUBLIC_ONLY) == nonogram_module.PLUGIN_HELP
    bot.clear()
    await deliver(plugin, "*nonogram")
    assert bot.last_text() == "无效的关卡索引"
    await deliver(plugin, "*nonogram 1")
    assert bot.last_text() == "无效的关卡索引"
    assert nonogram_pngs(plugin) == []

    config_path = ctx.config_dir / "nonogram.json"
    config_path.write_text("{bad json", encoding="utf-8")
    assert await plugin.reload_state(None) is True
    assert plugin.levels == []
    assert any("Failed to load nonogram levels" in item for item in logger.warnings)
    await deliver(plugin, "*nonogram 1")
    assert bot.last_text() == "无效的关卡索引"

    config_path.write_text('{"data": []}', encoding="utf-8")
    assert await plugin.reload_state(None) is True
    assert plugin.levels == []

    malformed_levels = [
        "not a dict",
        {"pic": "missing_data.png"},
        {"data": [], "pic": "empty.png"},
        {"data": [[True, False], [True]], "pic": "ragged.png"},
        {"data": [[], []], "pic": "zero_cols.png"},
        {"data": [[1, 0], [0, "x"]], "pic": "coerced.png"},
        level_config_entry(SMALL_DATA, "answer_small.png"),
    ]
    config_path.write_text(json.dumps(malformed_levels), encoding="utf-8")
    assert await plugin.reload_state(None) is True
    assert len(plugin.levels) == 2
    assert plugin.levels[0].pic == "coerced.png"
    assert plugin.levels[0].data == [[True, False], [False, True]]
    assert plugin.levels[1].data == [[bool(cell) for cell in row] for row in SMALL_DATA]
    assert plugin.levels[1].row_clues == [[2], [1], [1], [], [1]]
    bot.clear()
    await deliver(plugin, "*nonogram 2", mid=5)
    assert plugin.group_current_levels[30001].pic == "answer_small.png"
    assert len(bot.sent) == 2


@pytest.mark.asyncio
async def test_nonogram_start_numbered_random_existing_and_quit(tmp_path: Path):
    plugin, _ctx, _runtime, bot, _http, _logger = await setup_nonogram(tmp_path)
    assert [level.pic for level in plugin.levels] == [
        "answer_small.png",
        "answer_six.png",
        "answer_seven.png",
    ]
    gid = 30001
    bot.clear()
    await deliver(plugin, "*nonogram 2", mid=1)
    assert len(bot.sent) == 2
    second = plugin.levels[1]
    assert plugin.group_current_levels[gid] is second
    layout = nonogram_module.compute_layout(second.row_clues, second.col_clues)
    first_text = bot.texts()[0]
    assert first_text.startswith("[CQ:image,file=file://")
    assert first_text.endswith(",id=40000]")
    puzzle_attachment = bot.attachments[0][0]
    assert puzzle_attachment["exists"] is True
    assert puzzle_attachment["size"] == (layout.width, layout.height)
    assert bot.texts()[1] == "@bot并回复图片以提交答案"
    assert nonogram_pngs(plugin) == []

    # Starting again while a group game is active re-sends the existing puzzle.
    bot.clear()
    await deliver(plugin, "*nonogram 1", mid=2)
    assert len(bot.sent) == 2
    assert bot.attachments[0][0]["size"] == (layout.width, layout.height)
    assert (
        bot.texts()[1]
        == "本群已经有一个正在进行的nonogram游戏了，请完成它或者等待它结束后再开始新的游戏"
    )
    assert plugin.group_current_levels[gid] is second
    assert nonogram_pngs(plugin) == []

    # Private chats are independent and accept leading-integer quirks.
    await deliver(plugin, "*nonogram 3abc", gid=0, uid=20002, mid=3)
    assert plugin.user_current_levels[20002] is plugin.levels[2]
    assert bot.texts()[-1] == "@bot并回复图片以提交答案"
    layout7 = nonogram_module.compute_layout(plugin.levels[2].row_clues, plugin.levels[2].col_clues)
    assert bot.attachments[-2][0]["size"] == (layout7.width, layout7.height)
    bot.clear()
    await deliver(plugin, "*nonogram 1", gid=0, uid=20002, mid=4)
    assert (
        bot.texts()[-1]
        == "你已经有一个正在进行的nonogram游戏了，请完成它或者等待它结束后再开始新的游戏"
    )
    assert plugin.user_current_levels[20002] is plugin.levels[2]
    assert bot.attachments[0][0]["size"] == (layout7.width, layout7.height)

    # Random start with no index uses the injected RNG.
    class FixedRng:
        def __init__(self, value: int) -> None:
            self.value = value
            self.calls: list[tuple[int, int]] = []

        def randint(self, low: int, high: int) -> int:
            self.calls.append((low, high))
            return self.value

    fixed = FixedRng(1)
    plugin.rng = fixed
    bot.clear()
    await deliver(plugin, "*nonogram", gid=0, uid=20003, mid=5)
    assert fixed.calls == [(0, 2)]
    assert plugin.user_current_levels[20003] is plugin.levels[1]
    assert bot.texts()[-1] == "@bot并回复图片以提交答案"

    # Invalid indices never create sessions or send images.
    for offset, command in enumerate(
        ["*nonogram 0", "*nonogram 4", "*nonogram -1", "*nonogram x", "*nonogram.help extra"]
    ):
        bot.clear()
        await deliver(plugin, command, gid=30099, uid=20004, mid=10 + offset)
        assert bot.texts() == ["无效的关卡索引"]
        assert 30099 not in plugin.group_current_levels

    # quit clears only the current chat's session and always replies.
    bot.clear()
    await deliver(plugin, "*nonogram.quit", gid=gid, uid=20001, mid=20)
    assert bot.texts() == ["游戏已退出"]
    assert gid not in plugin.group_current_levels
    assert 20002 in plugin.user_current_levels
    bot.clear()
    await deliver(plugin, "*nonogram.quit", gid=0, uid=20002, mid=21)
    assert bot.texts() == ["游戏已退出"]
    assert 20002 not in plugin.user_current_levels
    assert len(plugin.levels) == 3


def test_nonogram_layout_fonts_and_rendering():
    layout = nonogram_module.compute_layout([[1], [1, 1], [2]], [[1], [1, 1], [1]])
    assert (layout.rows, layout.cols) == (3, 3)
    assert (layout.col_header, layout.row_header) == (100, 100)
    assert (layout.width, layout.height) == (300, 300)
    # max row clue length 1 -> header_cols = (1+1)//2+1 = 2
    # max col clue length 3 -> header_rows = (3+1)//2+1 = 3
    layout2 = nonogram_module.compute_layout([[1], [1], [1]], [[1], [1], [1, 1, 1]])
    assert layout2.col_header == 100
    assert layout2.row_header == 150
    assert layout2.width == 50 * (3 + 2) + 50
    assert layout2.height == 50 * (3 + 3) + 50

    font_path = nonogram_module.discover_font_path()
    if font_path is not None:
        assert Path(font_path).is_file()
    font = nonogram_module.load_font(20, font_path)
    bbox = font.getbbox("8")
    assert bbox[2] - bbox[0] > 0
    assert bbox[3] - bbox[1] > 0

    level = nonogram_module.NonogramLevel(
        [[bool(cell) for cell in row] for row in SMALL_DATA], "answer_small.png"
    )
    assert level.get_row_clues() == [[2], [1], [1], [], [1]]
    assert level.get_col_clues() == [[2], [1], [1], [], [1]]
    assert level.get_pic() == "answer_small.png"
    assert level.get_data() == level.data
    image = nonogram_module.render_puzzle(level.row_clues, level.col_clues)
    layout = nonogram_module.compute_layout(level.row_clues, level.col_clues)
    assert image.mode == "RGB"
    assert image.size == (layout.width, layout.height)
    background = nonogram_module.BACKGROUND_COLOR
    assert image.getpixel((0, 0)) == background
    # Interior of an empty cell stays background.
    assert image.getpixel((layout.col_header + 25, layout.row_header + 25)) == background
    # Thin grid line at cell boundary 1 (non-bold).
    thin = image.getpixel((layout.col_header + 50, layout.row_header + 25))
    assert thin != background
    # Bold line every five cells (including the left/top boundary).
    assert image.getpixel((layout.col_header, layout.row_header + 25)) == (0, 0, 0)
    assert image.getpixel((layout.col_header + 25, layout.row_header)) == (0, 0, 0)
    # Clue numbers are drawn inside the header areas.
    left_header_pixels = [
        image.getpixel((x, y))
        for x in range(0, layout.col_header)
        for y in range(layout.row_header, layout.row_header + 50 * layout.rows)
    ]
    top_header_pixels = [
        image.getpixel((x, y))
        for x in range(layout.col_header, layout.col_header + 50 * layout.cols)
        for y in range(0, layout.row_header)
    ]
    assert any(pixel != background for pixel in left_header_pixels)
    assert any(pixel != background for pixel in top_header_pixels)

    # Threshold helpers: sparse input falls back, bimodal input splits.
    assert nonogram_module.find_threshold([[0.0, 0.0], [0.0, 0.0]]) == 0.0
    assert nonogram_module.find_threshold([[0.5, 0.0], [0.0, 0.0]]) == 0.0
    assert nonogram_module.find_threshold([[0.5, 0.5], [0.5, 0.5]]) == 0.07
    assert nonogram_module.find_threshold([[0.1, 0.5], [0.5, 0.1]]) == 0.07
    threshold = nonogram_module.find_threshold([[0.12, 0.48], [0.16, 0.49]])
    assert 0.07 <= threshold < 0.48


@pytest.mark.asyncio
async def test_nonogram_correct_wrong_conditional_and_cleanup(tmp_path: Path):
    plugin, _ctx, _runtime, bot, http, logger = await setup_nonogram(tmp_path)
    level = plugin.levels[0]
    solution = build_submission(plugin, level)
    wrong = build_submission(plugin, level, holes={(0, 1)})
    http.files["http://example.org/sol.png"] = png_bytes(solution)
    http.files["http://example.org/wrong.png"] = png_bytes(wrong)
    http.files["http://example.org/bad.png"] = b"not an image"
    gid = 30001
    bot.clear()
    await deliver(plugin, "*nonogram 1", mid=1)
    assert plugin.group_current_levels[gid] is level
    assert bot.attachments[0][0]["exists"] is True
    assert nonogram_pngs(plugin) == []

    at = "[CQ:at,qq=10000]"
    # Plain group chatter while a game is active is ignored.
    bot.clear()
    await deliver(plugin, "hello there", mid=2)
    await deliver(plugin, at + " hello there", mid=3)
    await deliver(plugin, at + "[CQ:image,file=x.png]", mid=4)
    assert bot.sent == []
    assert http.downloads == []

    # Wrong submission: one target cell left blank -> wrong, game stays active.
    bot.clear()
    await deliver(
        plugin,
        at + "[CQ:image,file=wrong.png,url=http://example.org/wrong.png]",
        mid=5,
    )
    assert bot.texts() == ["答案不正确，请继续努力！"]
    assert plugin.group_current_levels[gid] is level
    assert len(http.downloads) == 1
    downloaded_url, downloaded_path = http.downloads[0]
    assert downloaded_url == "http://example.org/wrong.png"
    assert downloaded_path.parent == plugin.nonogram_dir
    assert not downloaded_path.exists()
    assert nonogram_pngs(plugin) == []
    assert any("Calculated threshold for user 20001" in i for i in logger.infos)

    # Failed download: template error message, game stays active, no temp file.
    http.fail = True
    bot.clear()
    await deliver(
        plugin,
        at + "[CQ:image,file=missing.png,url=http://example.org/missing.png]",
        mid=6,
    )
    assert bot.texts() == ["无法下载图片，请检查图片链接是否有效"]
    assert plugin.group_current_levels[gid] is level
    assert nonogram_pngs(plugin) == []
    http.fail = False

    # Unreadable image: C++-style read error plus classification against zeros.
    bot.clear()
    await deliver(
        plugin,
        at + "[CQ:image,file=bad.png,url=http://example.org/bad.png]",
        mid=7,
    )
    assert bot.texts() == [
        "无法读取提交的图片，请检查图片是否有效",
        "答案不正确，请继续努力！",
    ]
    assert any("Failed to read submitted image" in w for w in logger.warnings)
    assert plugin.group_current_levels[gid] is level
    assert nonogram_pngs(plugin) == []

    # Correct submission: answer image CQ uses the configured pic and root.
    bot.clear()
    await deliver(
        plugin,
        at + "[CQ:image,file=sol.png,url=http://example.org/sol.png]",
        mid=8,
    )
    answer_path = (tmp_path / "resource" / "nonogram" / "answer" / "answer_small.png").resolve()
    expected = f"恭喜你，答案正确！\n[CQ:image,file=file://{answer_path},id=40000]"
    assert bot.texts() == [expected]
    assert gid not in plugin.group_current_levels
    attachment = bot.last_attachments()[0]
    assert attachment["exists"] is True
    assert attachment["size"] == (120, 80)
    assert len(http.downloads) == 4
    assert not http.downloads[-1][1].exists()
    assert nonogram_pngs(plugin) == []
    assert any("Calculated threshold for user 20001" in i for i in logger.infos)


@pytest.mark.asyncio
async def test_nonogram_reply_submission_get_msg_and_private_flow(tmp_path: Path):
    plugin, _ctx, _runtime, bot, http, logger = await setup_nonogram(tmp_path)
    level = plugin.levels[0]
    solution = png_bytes(build_submission(plugin, level))
    wrong = png_bytes(build_submission(plugin, level, holes={(1, 0)}))
    http.files["http://example.org/reply.png"] = solution
    http.files["http://example.org/reply-wrong.png"] = wrong
    uid = 20002
    bot.clear()
    await deliver(plugin, "*nonogram 1", gid=0, uid=uid, mid=1)
    assert plugin.user_current_levels[uid] is level
    assert bot.attachments[0][0]["exists"] is True

    at = "[CQ:at,qq=10000]"
    # Reply message stored as a OneBot segment array.
    bot.get_msg_results[555] = {
        "status": "ok",
        "data": {
            "message_id": 555,
            "message": [
                {"type": "image", "data": {"url": "http://example.org/reply.png"}},
                {"type": "text", "data": {"text": "ignored"}},
            ],
        },
    }
    bot.clear()
    await deliver(plugin, at + "[CQ:reply,id=555]", gid=0, uid=uid, mid=2)
    assert ("get_msg", {"message_id": 555}) in bot.calls
    assert http.downloads[-1][0] == "http://example.org/reply.png"
    assert bot.texts()[-1].startswith("恭喜你，答案正确！\n[CQ:image,file=file://")
    assert uid not in plugin.user_current_levels
    assert nonogram_pngs(plugin) == []

    # Reply message stored as a CQ string; wrong screenshot keeps the game.
    bot.clear()
    await deliver(plugin, "*nonogram 1", gid=0, uid=uid, mid=3)
    bot.get_msg_results[556] = {
        "status": "ok",
        "data": {"message": "[CQ:image,file=x.png,url=http://example.org/reply-wrong.png]"},
    }
    bot.clear()
    await deliver(plugin, at + "[CQ:reply,id=556]", gid=0, uid=uid, mid=4)
    assert ("get_msg", {"message_id": 556}) in bot.calls
    assert http.downloads[-1][0] == "http://example.org/reply-wrong.png"
    assert bot.texts() == ["答案不正确，请继续努力！"]
    assert plugin.user_current_levels[uid] is level
    assert nonogram_pngs(plugin) == []

    # Malformed reply tag logs and returns before any API call or download.
    downloads_before = len(http.downloads)
    bot.clear()
    await deliver(plugin, at + "[CQ:reply]", gid=0, uid=uid, mid=5)
    assert bot.sent == []
    assert len(http.downloads) == downloads_before
    assert logger.warnings[-1] == "Failed to parse reply message id"

    # get_msg response without data.message -> no image found warning.
    bot.get_msg_results[557] = {"status": "ok", "data": {}}
    bot.clear()
    await deliver(plugin, at + "[CQ:reply,id=557]", gid=0, uid=uid, mid=6)
    assert ("get_msg", {"message_id": 557}) in bot.calls
    assert bot.sent == []
    assert len(http.downloads) == downloads_before
    assert logger.warnings[-1] == "No image found in the message"

    # Direct @bot + image message with no url attribute -> warning, no reply.
    bot.clear()
    await deliver(plugin, at + "[CQ:image,file=no-url.png]", gid=0, uid=uid, mid=7)
    assert bot.sent == []
    assert logger.warnings[-1] == "No image found in the message"

    # Non-reply image message still works for private chats.
    bot.clear()
    await deliver(
        plugin,
        at + "[CQ:image,file=x.png,url=http://example.org/reply.png]",
        gid=0,
        uid=uid,
        mid=8,
    )
    assert bot.texts()[-1].startswith("恭喜你，答案正确！\n[CQ:image,file=file://")
    assert uid not in plugin.user_current_levels


@pytest.mark.asyncio
async def test_nonogram_debug_test_mode(tmp_path: Path):
    plugin, _ctx, _runtime, bot, http, _logger = await setup_nonogram(tmp_path)
    level = plugin.levels[0]
    solution = png_bytes(build_submission(plugin, level))
    http.files["http://example.org/solution.png"] = solution
    http.files["http://example.org/test-bad.png"] = b"broken"
    gid = 30001
    await deliver(plugin, "*nonogram 1", mid=1)
    assert plugin.group_current_levels[gid] is level
    bot.clear()
    await deliver(
        plugin,
        "[CQ:at,qq=10000][CQ:image,file=s.png,url=http://example.org/solution.png] test",
        mid=2,
    )
    expected = "用户数据：\n"
    for row in SMALL_DATA:
        expected += "".join("1.00 " if cell else "0.00 " for cell in row) + "\n"
    assert bot.texts() == [expected]
    assert plugin.group_current_levels[gid] is level
    assert nonogram_pngs(plugin) == []

    # "test" also matches inside the URL, exactly like the C++ substring check.
    bot.clear()
    await deliver(
        plugin,
        "[CQ:at,qq=10000][CQ:image,file=x.png,url=http://example.org/test-bad.png]",
        mid=3,
    )
    assert len(bot.texts()) == 2
    assert bot.texts()[0] == "无法读取提交的图片，请检查图片是否有效"
    assert bot.texts()[1].startswith("用户数据：\n0.00 0.00 0.00 0.00 0.00 \n")
    assert plugin.group_current_levels[gid] is level
    assert nonogram_pngs(plugin) == []

    # Quit clears the group game.
    bot.clear()
    await deliver(plugin, "*nonogram.quit", mid=4)
    assert bot.texts() == ["游戏已退出"]
    assert gid not in plugin.group_current_levels


@pytest.mark.asyncio
async def test_nonogram_reload_command_and_reload_state(tmp_path: Path):
    plugin, ctx, _runtime, bot, _http, _logger = await setup_nonogram(tmp_path)
    gid = 30001
    await deliver(plugin, "*nonogram 1", mid=1)
    assert gid in plugin.group_current_levels
    # Non-operator reload is silent and keeps the active game.
    bot.clear()
    await deliver(plugin, "*nonogram.reload", mid=2)
    assert bot.sent == []
    assert gid in plugin.group_current_levels

    # Operator reload re-reads config and clears all active sessions.
    bot.ops.add(20001)
    new_config = make_levels() + [level_config_entry(SMALL_DATA, "answer_new.png")]
    ctx.save_config(new_config, "nonogram.json")
    bot.clear()
    await deliver(plugin, "*nonogram.reload", mid=3)
    assert bot.texts() == ["关卡已重新加载"]
    assert len(plugin.levels) == 4
    assert gid not in plugin.group_current_levels
    assert plugin.user_current_levels == {}

    # reload_state also clears sessions and returns True.
    await deliver(plugin, "*nonogram 2", mid=4)
    await deliver(plugin, "*nonogram 3", gid=0, uid=20002, mid=5)
    assert gid in plugin.group_current_levels
    assert 20002 in plugin.user_current_levels
    changed = make_levels()
    changed[0]["pic"] = "changed.png"
    ctx.save_config(changed, "nonogram.json")
    assert await plugin.reload_state(None) is True
    assert plugin.group_current_levels == {}
    assert plugin.user_current_levels == {}
    assert len(plugin.levels) == 3
    assert plugin.levels[0].pic == "changed.png"

    # Missing config after deletion falls back to an empty level list.
    (ctx.config_dir / "nonogram.json").unlink()
    assert await plugin.reload_state(None) is True
    assert plugin.levels == []
    assert json.loads((ctx.config_dir / "nonogram.json").read_text(encoding="utf-8")) == []


def test_plugin_exports_and_types():
    assert issubclass(guessmap_module.PLUGIN, Plugin)
    assert issubclass(nonogram_module.PLUGIN, Plugin)
    assert guessmap_module.PLUGIN.name == "guessmap"
    assert nonogram_module.PLUGIN.name == "nonogram"
    assert guessmap_module.PLUGIN is guessmap_module.GuessMap
    assert nonogram_module.PLUGIN is nonogram_module.Nonogram


def test_runtime_discovers_builtin_packages(tmp_path: Path):
    runtime = BotRuntime(RuntimePaths.at(tmp_path), AppConfig())
    sources = runtime.manager.refresh_sources()
    assert "guessmap" in sources
    assert "nonogram" in sources
    assert sources["guessmap"].origin == "builtin"
    assert sources["nonogram"].origin == "builtin"
    assert sources["guessmap"].entry.name == "__init__.py"


def _private_event(text: str, uid: int, mid: int) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


def _group_event(text: str, uid: int, gid: int, mid: int) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": gid,
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


@pytest.mark.asyncio
async def test_guessmap_and_nonogram_through_real_runtime(fake_onebot, tmp_path: Path):
    """Load both built-ins through PluginManager and drive them over OneBot."""

    config_dir = tmp_path / "config" / "plugins"
    maps_dir = config_dir / "guessmap"
    maps_dir.mkdir(parents=True)
    (maps_dir / "maps.json").write_text(
        json.dumps(
            [{"file_path": "合集/大厅1", "answer": "集成地图", "alias": ["integration"]}],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    save_image(
        noise_image((640, 360), seed=77),
        tmp_path / "resource" / "guessmap" / "images" / "合集" / "大厅1" / "map.png",
    )

    nonogram_dir = config_dir / "nonogram"
    nonogram_dir.mkdir(parents=True)
    (nonogram_dir / "nonogram.json").write_text(
        json.dumps([level_config_entry(SMALL_DATA, "answer_small.png")]),
        encoding="utf-8",
    )
    save_image(
        noise_image((120, 80), seed=6),
        tmp_path / "resource" / "nonogram" / "answer" / "answer_small.png",
    )

    registry = tmp_path / "data" / "core" / "plugins.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps({"version": 1, "enabled": ["guessmap", "nonogram"], "external": {}}),
        encoding="utf-8",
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
        assert "guessmap" in runtime.manager.active
        assert "nonogram" in runtime.manager.active
        snapshot = runtime.backup.snapshot()
        assert snapshot["guessmap"][0].path == (tmp_path / "resource" / "guessmap" / "images")
        assert str(snapshot["guessmap"][0].rele_path) == "resource/guessmap/images"
        assert snapshot["nonogram"][0].path == (tmp_path / "resource" / "nonogram" / "answer")
        assert str(snapshot["nonogram"][0].rele_path) == "resource/nonogram/answer"
        fake_onebot.clear()

        gid, uid = 30001, 20001
        await runtime.submit_event(_group_event("*guess.help", uid, gid, 1))
        assert (
            fake_onebot.find("send_msg", group_id=gid)[-1]["message"] == guessmap_module.DETAIL_HELP
        )

        fake_onebot.clear()
        await runtime.submit_event(_group_event("*guess_start_hard", uid, gid, 2))
        start_reply = fake_onebot.find("send_msg", group_id=gid)[-1]["message"]
        assert "这个截图是出自哪张图呢？" in start_reply
        hint_files = parse_cq_files(start_reply)
        assert len(hint_files) == 1
        assert Path(hint_files[0]).is_file()
        with Image.open(hint_files[0]) as hint_image:
            assert hint_image.size == (128, 128)
        guess_plugin = runtime.manager.active["guessmap"].plugin
        assert "g30001" in guess_plugin.sessions

        fake_onebot.clear()
        await runtime.submit_event(_group_event("*guess integration!", 20002, gid, 3))
        assert fake_onebot.find("set_msg_emoji_like", message_id=3)
        guess_reply = fake_onebot.find("send_msg", group_id=gid)[-1]["message"]
        assert guess_reply.startswith("你猜对了！答案是：集成地图。")
        assert parse_cq_files(guess_reply)
        assert guess_plugin.sessions == {}
        assert cache_pngs(guess_plugin) == []
        assert not Path(hint_files[0]).exists()

        # Nonogram: start in a private chat, submit a synthetic solution via a
        # fake HTTP download, and verify the final CQ answer message.
        private_uid = 20003
        fake_onebot.clear()
        await runtime.submit_event(_private_event("*nonogram 1", private_uid, 10))
        private_messages = [
            call["payload"]["message"]
            for call in fake_onebot.calls
            if call["action"] == "send_msg"
            and isinstance(call["payload"], dict)
            and call["payload"].get("user_id") == private_uid
        ]
        assert private_messages[0].startswith("[CQ:image,file=file://")
        assert private_messages[1] == "@bot并回复图片以提交答案"

        nonogram_plugin = runtime.manager.active["nonogram"].plugin
        solution_bytes = png_bytes(build_submission(nonogram_plugin, nonogram_plugin.levels[0]))

        async def fake_download(url: str, destination: str | Path, **kwargs: Any) -> Path:
            target = Path(destination)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(solution_bytes)
            return target

        runtime.http.download = fake_download  # type: ignore[method-assign]
        fake_onebot.clear()
        await runtime.submit_event(
            _private_event(
                "[CQ:at,qq=10000][CQ:image,file=sol.png,url=http://example.org/sol.png]",
                private_uid,
                11,
            )
        )
        answer_messages = [
            call["payload"]["message"]
            for call in fake_onebot.calls
            if call["action"] == "send_msg"
            and isinstance(call["payload"], dict)
            and call["payload"].get("user_id") == private_uid
        ]
        assert answer_messages[-1].startswith("恭喜你，答案正确！\n[CQ:image,file=file://")
        assert nonogram_plugin.user_current_levels == {}
        assert nonogram_pngs(nonogram_plugin) == []

        # /plugin reload-config drives both reload_state hooks.
        fake_onebot.clear()
        await runtime.submit_event(_private_event("/plugin reload-config guessmap", 10001, 20))
        assert "已重载 guessmap" in fake_onebot.find("send_msg", user_id=10001)[-1]["message"]
        fake_onebot.clear()
        await runtime.submit_event(_private_event("/plugin reload-config nonogram", 10001, 21))
        assert "已重载 nonogram" in fake_onebot.find("send_msg", user_id=10001)[-1]["message"]
    finally:
        await runtime.stop()
