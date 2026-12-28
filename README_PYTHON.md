# shinxbot2-py

`shinxbot2-py` 是 [shinxbot2](https://github.com/Jayfeather233/shinxbot2) 的 Python 重写版：
基于 `asyncio` + OneBot 11 HTTP，保留 C++ 版默认插件的能力与使用习惯，同时把动态库插件
改成可热插拔的 Python 插件运行时，并提供新的中英双语管理员命令、旧数据迁移和便捷部署。

原始的 C++ 仓库保持不动，可作为对照测试 oracle。Python 项目独立位于本目录。

## 特性

- **单机器人 OneBot 11 HTTP**：反向 HTTP 接收事件（`POST /`），正向 HTTP 调用 API，Bearer Token 可配置。
- **同进程异步插件运行时**：统一插件发现、启停、持久化、代码热重载、配置重载；
  每个插件拥有自己的生命周期上下文，卸载/重载时自动回收消息处理器、定时任务、备份登记、进度条。
- **默认功能完整移植**：32 个功能插件 + 5 个事件插件，见下表。
- **新的管理员命令**：`/插件 列表` 等价 `/plugin list`，按主题分组、权限感知、自动生成帮助；
  旧 `bot.*` 命令保留为隐藏兼容别名。
- **配置/存档迁移**：可从旧版工作目录或 AES-256 加密备份导入，不修改原目录；
  非默认/未知插件数据保留到 `data/migration/unmapped/`。
- **安全加固**：不通过 shell 拼接执行 Git；校验插件名、Git 地址与安装路径；
  修复任意消息窃听转发、SSRF/路径穿越、越界/崩溃等问题。
- **易部署**：`uv` 锁文件、Dockerfile / Docker Compose、原生 venv + systemd 示例。
- **本地回归测试**：pytest 单元/集成测试；从隔离编译的 C++ 参考实现采集 golden，
  对照默认插件的确定性输入输出。线上运行实例从不参与构建或测试。

## 默认插件范围

| 类别 | 插件 |
| --- | --- |
| AI / 对话 / 文本 | `openai`、`gemini`、`responder`、`randomReply`、`original`、`luck`、`fudu`、`hhsh`、`auto114` |
| 游戏 | `dice`（骰子表达式解析与过程输出）、`NGgame`、`guessletter`、`guessmap`、`nonogram` |
| 媒体 / 信息 | `img_fun`（对称/旋转 GIF/万花筒）、`random_color`、`httpcats`、`getJapaneseImage`、`img`（表情包管理）、`ocr`、`bilidecode` |
| 管理 / 社交 | `auto_approve`、`warn_recorder`、`op_gray`、`recall`、`informer`、`msg_forwarder`、`forwardgenerator`、`memberchangef`、`birthday`、`cat`、`nativeQuery` |
| 事件 | `friendadd`、`groupinvite`（联动 `auto_approve`）、`memberchange`（联动 `memberchangef`）、`poke`、`talkative` |

各插件保留原有普通用户命令、中文/英文关键词与文案风格。明显的转义错误（如把 `\n` 两字符显示给用户）
和崩溃/越权行为属于有意修复项。需要真实密钥或第三方网络的功能（OpenAI、Gemini、Bilibili、hhsh、
httpcats、dmoe、OCR 等）均把端点/模型做成可配置，默认不附带任何真实密钥；离线测试使用假实现。

`recall` 按原版行为和当前部署要求保持开放：不校验请求者身份、目标发送者或群归属，任何用户回复消息并输入
`recall` 都会调用 `delete_msg` 删除被回复的目标（是否成功由 OneBot/QQ 账号自身权限决定）。请只在可信群使用，
或将 `recall` 加入群黑名单。

`img` 的 `美图 列表` 与 `名称 all` 内部借用 `forwardgenerator` 渲染合并转发卡片；在群里屏蔽
`forwardgenerator` 只屏蔽用户直接发送的 `转发` 指令，不会破坏美图列表与全量发送。`forwardgenerator`
仍需全局启用（默认启用）。

为避免 QQ/NapCat 的多转发路径又慢又可能报错，超过 450 个图集的超大列表会改为分段纯文本回复
（每段不超过 2600 字符并标注第 x/y 页）；一次发送大量图片的 `名称 all` 会从逐图节点改为每组 10 张的
合并块，并在超过 160 张时继续分页发送。

## 快速开始（原生 Python）

要求 Python 3.11+（推荐 3.12）与 [uv](https://docs.astral.sh/uv/)。Windows / Linux 均可运行框架与绝大多数插件。

```bash
cd shinxbot2-py
uv sync --extra dev

# 生成配置（也可手动复制 config/shinxbot.example.toml 为 config/shinxbot.toml）
uv run shinxbot init \
  --api-base http://127.0.0.1:3001 \
  --listen-port 8080 \
  --token '你的OneBot Token' \
  --operators 123456789

# 编辑 config/shinxbot.toml 后再启动
uv run shinxbot run
```

不使用 uv 时：`python -m venv .venv`、激活后 `pip install -e '.[dev]'`，再运行 `shinxbot ...`。
本仓库开发机上已有 `.venv`（Windows：`.venv/Scripts/python.exe -m pytest -q`）。

启动顺序：先启动 Lagrange.OneBot / NapCat 等 OneBot 11 实现，再运行 `shinxbot run`。
首次连接会像原版一样轮询 `get_login_info` 直到成功。按 `Ctrl+C` 或发送 `SIGTERM` 会优雅关闭并回收插件任务。

### 配置说明（`config/shinxbot.toml`）

| 段 | 字段 | 说明 |
| --- | --- | --- |
| `[bot]` | `name`、`timezone` | 名称与 IANA 时区（默认 `Asia/Shanghai`，定时提醒/luck 等使用） |
| `[onebot]` | `api_base` | OneBot 正向 HTTP API，例如 `http://127.0.0.1:3001` |
|  | `access_token` | 调用 API 的 Bearer Token |
|  | `event_token` | 可选的反向事件共享密钥；非空时接受 `Authorization: Bearer <event_token>`、`X-ShinxBot-Token` 或 NapCat/OneBot 标准 `X-Signature: sha1=<HMAC-SHA1(token, body)>`，否则返回 401 |
|  | `listen_host`、`listen_port` | Python 反向 HTTP 事件监听地址与端口；默认只监听 `127.0.0.1` |
|  | `request_timeout` | OneBot API / HTTP 超时秒数，默认 600 |
|  | `file_transfer_timeout_seconds` | `upload_private_file` / `upload_group_file` 专用上传预算，默认 1800 秒；普通 API 超时仍为 `request_timeout` |
| `[admin]` | `operators` | 机器人管理员 QQ 号列表（旧 `op_list.json`） |
| `[recovery]` | `enabled`、`timeout_hours`、`check_interval_seconds`、`commands` | 超过时长未收到心跳时执行的可选恢复命令（旧 `recover.json`） |
| `[backup]` | `enabled`、`password`、`include_config` | 备份开关；`password` 为空时像原版一样使用机器人 QQ 号作为默认密码 |
| `[plugins]` | `allow_file_git_urls`、`git_timeout_seconds`、`handler_timeout_seconds` | `file://` Git 地址默认禁止（仅测试/可信环境显式开启）；Git 超时；插件单次消息/事件处理器异步超时默认 120 秒，设 `0` 全局关闭 |

任意字段可用环境变量覆盖：`SHINXBOT_<SECTION>__<FIELD>`，例如
`SHINXBOT_ONEBOT__API_BASE=http://10.0.0.2:3001`、`SHINXBOT_ADMIN__OPERATORS='[123,456]'`。
环境变量优先于 TOML。
非法的端口、管理员列表、布尔值或时区在启动时即报 `ConfigError`，不会静默变成错误默认值。

**反向 HTTP 安全**：默认只监听回环地址，只有同机进程能提交事件；若 OneBot 在另一台机器/容器，
需要显式设 `listen_host = "0.0.0.0"` 并配置足够长的随机 `event_token`（同时让 OneBot 上报时带对应请求头）。
`access_token` 用于调用 OneBot API，不是入站口令。不要把无口令的监听端口暴露到公网。

每个内置插件的可编辑配置位于 `config/plugins/<插件名>/`，运行状态位于 `data/plugins/<插件名>/`，
资源和缓存沿用 `resource/` 下的清晰子目录；插件注册表为 `data/core/plugins.json`，
群级黑/白名单为 `data/core/groups.json`。首次启动默认启用全部内置插件；之后严格按注册表和群策略加载。

## 管理员命令

在私聊或群聊中发送斜杠命令；中英文根命令、子命令可混用。完整、实时、按权限和已启用插件生成的帮助：
`/管理帮助`、`/help admin`（机器人管理员私聊；群内由群主/管理员查看群管理帮助）。

| 用途 | 新命令（中 / 英） |
| --- | --- |
| 公开功能帮助 | `/帮助`、`/help`、`/help <插件名>` |
| 管理帮助 | `/管理帮助`、`/help admin`、`/admin-help` |
| 运行状态 | `/状态`、`/status`、`/bot status` |
| 开启 / 关闭机器人消息处理 | `/开启` `/on`、`/关闭` `/off`、`/bot on|off`（关闭时核心管理命令仍可用） |
| 创建并发送加密备份 | `/备份`、`/backup` |
| 查看进度条（公开，和原 `bot.progress` 一样任何用户可查） | `/进度`、`/progress` |
| 管理员名单 | `/管理员 列表|添加 QQ|移除 QQ`、`/admin list|add|remove QQ` |
| 插件总览 / 详情 | `/插件 列表`、`/plugin list`、`/plugins`；`/插件 信息 <名>`、`/plugin info <名>` |
| 启用 / 停用 | `/插件 启用 <名…>`、`/plugin enable <名…>`；`/插件 停用 <名…>`、`/plugin disable <名…>` |
| 热重载代码 | `/插件 重载 <名|all>`、`/plugin reload <名|all>` |
| 重读插件配置/状态 | `/插件 重载配置 <名|all>`、`/plugin reload-config <名|all>` |
| 安装 Git 插件 | `/插件 安装 <git-url> [名称]`、`/plugin install <git-url> [名称]` |
| 更新 / 移除外部插件 | `/插件 更新 <名|all>`、`/plugin update <名|all>`；`/插件 移除 <名>`、`/plugin uninstall <名>` |
| 群策略查看 | `/群 状态`、`/group status` |
| 群屏蔽 / 解除 | `/群 屏蔽 <插件…>`、`/group block <插件…>`；`/群 解除屏蔽 <插件…>`、`/group unblock <插件…>` |
| 群白名单 / 移除 | `/群 白名单 <插件…>`、`/group whitelist <插件…>`；`/群 移除白名单 <插件…>`、`/group unwhitelist <插件…>` |
| 重置群策略 | `/群 重置`、`/group reset` |

说明：

- 机器人管理员（`[admin].operators`）可管理全局开关、插件、备份、管理员名单；插件管理命令任何会话均可使用。
- 群策略仅群聊可用，群主/群管理员或机器人管理员可改；普通成员会得到明确的权限不足提示。
  黑名单模式屏蔽名单内插件；白名单模式仅允许名单内插件；重置恢复默认黑名单模式且名单为空。
- `/plugin reload` **重载代码**：重新导入磁盘上的插件并原子替换，新版本失败时旧实例继续运行。
  `/plugin reload-config` **重读配置/状态**：调用插件自身的热重载钩子，对应原 `bot.reload function …`。
- 旧 `bot.*` 管理命令保留为隐藏兼容别名：`bot.help/help/op_help`、`bot.on/off`、`bot.backup`、`bot.progress`、
  `bot.load function|event …`、`bot.unload …`、`bot.reload function …`、`bot.list_module`、`bot.list_alias`、
  `@bot bot.block/unblock/white/unwhite/blockclear …`、`bot.module.list/clone`。Python 插件无需编译，
  旧 `bot.module.compile_and_load` 已由 `/plugin update` + `/plugin reload` 取代。
- 插件自带的管理命令（如 `approve.*`、`date.*`、`inform.*`、`reply.*`、`rp.*`、`/warn`、`welcome.help` 等）
  保持原触发方式，并自动汇总到 `/管理帮助` 对应权限的列表中。

### 并发与故障隔离

- 每个入站事件独立调度，各插件在独立任务中并发处理；某个插件等待网络、OCR、图片下载或其他异步操作时，
  其他插件和后续事件仍会正常运行和回复。
- 同一插件保持 single-flight（同一时刻只执行一个处理器）。处理器尚未完成时，新事件只会**跳过该忙插件**并记录一次
  warning，不会跳过其他插件；该处理器完成后自动重新接收事件。这样不需要牺牲插件内部状态的顺序一致性。
- `[plugins].handler_timeout_seconds`（默认 120 秒）统一限制单次消息/事件处理器的异步等待；超时会取消该协程、
  记录错误并释放插件忙状态，后续事件继续处理。`ocr_image` 另有 30 秒超时并回复 `OCR识别失败，请稍后重试`。
- 单个插件可在类上设置 `handler_timeout_seconds`：正数为自己的预算（如长任务 `600`），`0` 为该插件关闭全局守卫。
  管理员核心命令（包括 `/backup`）不走插件处理器超时；`/backup` 的上传调用使用单独的
  `[onebot].file_transfer_timeout_seconds`（默认 1800 秒），不会因为普通交互的 120 秒预算被中断。
- 更推荐按操作分级，而不是给长任务硬套短超时：聊天交互 / OCR / 外部查询用短预算；备份上传、导入导出、
  大文件处理用明确的长预算或后台任务；底层普通 API 与文件传输使用不同的超时配置。
- 这些超时是**协作式**的：只能取消可响应 `CancelledError` 的异步操作。纯同步 `while True` CPU 死循环会占住
  Python 事件循环，使超时无法触发；`asyncio.to_thread` 也不能杀死线程、阻止段错误/`os._exit` 或保证内存安全。
  需要强制隔离不可信第三方插件时，应运行在独立进程中，由父进程限时并回收/重启子进程。

## 编写 / 热插拔第三方插件

把 Python 插件包放到 `./plugins/<name>/`（含 `__init__.py` 或 `plugin.py`，导出 `PLUGIN = 类`），
或通过管理员命令 `/plugin install <git-url> [name]` 安装。安装、更新只使用参数化的 `git` 子进程，
不拼接 shell，不执行 `compile_and_load`。`/plugin enable|disable|reload` 全程无需重启机器人进程。

完整 SDK、路径约定、服务接口和示例见 [docs/plugin-development.md](docs/plugin-development.md)。
简要示例：

```python
from shinxbot import Plugin

class Hello(Plugin):
    name = "hello"
    description = "最小示例"
    async def setup(self):
        self.ctx.every(60, self.heartbeat)
    async def heartbeat(self):
        ...
    async def on_message(self, message, meta):
        if message.text == "ping":
            await self.ctx.bot.send("pong", meta)
    async def help(self, meta=None, level=None):
        return "ping：回复 pong"

PLUGIN = Hello
```

## 从 C++ 版迁移

迁移是**单向、非破坏性**的：只读来源目录/备份，原目录与已有备份不改；目标已有文件默认跳过，`--overwrite` 才覆盖。

```bash
# 从旧版运行目录（包含 config/ 和 resource/）
uv run shinxbot migrate --legacy /path/to/old-shinxbot2

# 或直接从 C++ 版生成的备份 ZIP（AES-256）；密码通常是机器人 QQ 号或单独设置的口令
uv run shinxbot migrate --backup /path/to/backup.zip --password '备份密码'

# 先演练不写文件；不复制大体积资源；指定目标根目录
uv run shinxbot migrate --legacy ../shinxbot2 --dry-run
uv run shinxbot migrate --legacy ../shinxbot2 --no-resources
uv run shinxbot migrate --backup backup.zip --password '...' --root ./deploy-data
```

转换内容：

- `config/port.txt` → `[onebot]` 的 `api_base`、`listen_port`、`access_token`；
  `config/core/op_list.json` → `[admin].operators`；`recover.json` → `[recovery].commands`；
  `module_load.json` → `data/core/plugins.json` 的启用列表。
- 旧 `config/core/blocklist.json` 的群级黑/白名单（含原黑名单/白名单模式）→ `data/core/groups.json`。
- `config/features/<插件>/…` → `config/plugins/<插件>/…`（按插件归属的持久化状态放入 `data/plugins/`）；
  旧 `config/gpt3_5/`（及旧位置 `config/features/gpt3_5/`）的会话/归档 → `data/plugins/openai/gpt3_5/`；
  旧 `features/forwarder/forwarder.json` → `config/plugins/msg_forwarder/forwarder.json`。
- `resource/` 原样复制（跳过瞬态 `resource/download/` 与 `resource/r_color/`）。
- 非默认插件（如线上独有的 `pkm`、`621`、未知/已下线的 `module_load` 条目）**不启用、不删除**，
  数据保留到 `data/migration/unmapped/config/features/<原名>/`，报告会列出跳过项与警告。

迁移后先检查 `config/shinxbot.toml`，用新端口启动 Python 版；确认期间不要同时让两个版本连接同一个
OneBot 反向事件端口，否则两边会各自处理同一事件。C++ 版仍在原目录运行，不受迁移影响。
真实生产备份可能含 API Key、Token 与用户隐私数据：迁移工具不会打印密钥，请勿把真实
`config/shinxbot.toml`、`config/plugins/`、`data/`、`backup/`、`log/` 提交到版本库（已在 `.gitignore`）。

## 部署

### Docker Compose（Linux 推荐，一条命令）

```bash
cp config/shinxbot.example.toml config/shinxbot.toml   # 编辑 Token/管理员/端口（或先运行 shinxbot migrate）
cp .env.example .env                                   # 可选：设置 TZ
mkdir -p data log backup plugins                       # 由当前宿主用户创建可写目录
docker compose up -d --build
docker compose logs -f shinxbot
```

Compose 默认使用 `network_mode: host`：容器与宿主共享网络，迁移来的 `127.0.0.1` API 地址和原反向 HTTP
端口无需修改。配置、数据、资源、日志、备份、外部插件统一绑定挂载到 `./config ./data ./resource ./log ./backup ./plugins`。
镜像基于 `python:3.12-slim`，只装运行依赖，不需要 g++、CMake、ImageMagick。
容器以 `${SHINXBOT_UID:-1000}:${SHINXBOT_GID:-1000}` 运行以匹配宿主目录属主；如果你的 `id -u`/`id -g`
不是 1000，请在 `.env` 设置 `SHINXBOT_UID`、`SHINXBOT_GID`，并确保这些目录属于该用户。

Docker Desktop / 非 Linux 不支持 host 网络时，用附带的桥接覆盖文件：

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.bridge.yml up -d --build
```

该覆盖以桥接模式运行，容器内监听 `8080`、API 默认为 `http://host.docker.internal:3001`（可在 `.env`
设置 `SHINXBOT_ONEBOT__API_BASE`、`SHINXBOT_LISTEN_PORT`）。宿主机的 OneBot 正向 API 必须监听容器可达
的地址（不能只绑定宿主 `127.0.0.1`）；反向 HTTP 上报发到宿主机回环映射端口。若 OneBot 也在容器中，
请让两个容器处于同一网络并使用服务名作为 `api_base`，按需调整端口发布与 `event_token`。

### 与 NapCat 容器同机联调

当 NapCat 也运行在 Docker 中时，反向 HTTP 上报会带 `X-Signature: sha1=<HMAC-SHA1(token, body)>`；
将 NapCat HTTP 客户端配置里的 `token` 同时写入本项目的 `[onebot].event_token` 即可通过验签。

此外，`img`、`responder`、`img_fun`、`random_color`、`nonogram`、`guessmap` 等插件会发送
`/app/resource/...` 下的本地图片，`/backup` 会把生成的 ZIP 交给 OneBot `upload_*_file` 上传，
因此 NapCat 容器必须能在**同一路径**读取本项目的 `resource/` 与 `backup/`。完整可用的 Compose
示例已放在 [deploy/napcat.compose.yaml](deploy/napcat.compose.yaml)，关键挂载为：

```yaml
volumes:
  - /path/to/shinxbot2-py/resource:/app/resource
  - /path/to/shinxbot2-py/backup:/app/backup
```

该挂载需可写（NapCat 入口脚本会对 `/app` 执行 `chown`，只读挂载会产生大量报错）；两边使用相同 UID/GID 更稳妥。
本项目发送私聊 `send_msg` 时按 OneBot 11 约定只带 `user_id`，不再附带 `group_id: 0`（NapCat 会拒绝该参数）。
示例里的 `WEBUI_TOKEN` 从 `~/napcat/.env` 读取，真实口令不要提交到 Git。

### 原生 uv / systemd

```bash
sudo useradd --system --home /opt/shinxbot2-py --shell /usr/sbin/nologin shinx
sudo rsync -a --exclude .venv --exclude .git --exclude .pytest_cache ./ /opt/shinxbot2-py/
sudo chown -R shinx:shinx /opt/shinxbot2-py
# uv 可安装在 /usr/local/bin/uv（或改成实际路径/全局 uv）
cd /opt/shinxbot2-py && sudo -u shinx /usr/local/bin/uv sync --frozen --no-dev
sudo cp deploy/shinxbot.service /etc/systemd/system/shinxbot.service
sudo systemctl daemon-reload && sudo systemctl enable --now shinxbot
journalctl -u shinxbot -f
```

按实际安装目录/用户调整 `deploy/shinxbot.service`。`Restart=on-failure` / Compose `restart: unless-stopped`
负责进程级崩溃重启；插件异常由运行时隔离，不会导致整个进程退出。
OneBot 不可达时启动会重试登录；期间收到 `Ctrl+C`/`SIGTERM` 会立即取消启动并清理资源。

## 测试

```bash
# 本地全部单元/集成/golden 回归（不访问真实 QQ/第三方服务）
uv run pytest -q

# 仅核心框架
uv run pytest tests/test_cq.py tests/test_config.py tests/test_runtime.py tests/test_migration.py tests/test_plugin_git.py -q
```

- `tests/test_*.py`：CQ 编解码、配置、运行时/HTTP、热重载、Git 安装更新、备份、迁移、AES 兼容。
- `tests/plugins/`：每个默认插件的命令、状态、权限、模板与假 OneBot 交互测试。图片用合成图；网络用本地 mock。
- `tests/golden/` + `tests/test_oracle_parity.py`：由隔离编译的 C++ 参考实现采集的真实响应；
  Python 版本在本地假 OneBot 上重放同样输入并比较确定性输出/API 调用。随机数、时间、外部 API 等
  非确定量按不变量/格式/范围验证，不要求逐字节相同；图片/动画按格式、尺寸、可视化语义验证。
- `tools/cpp_oracle/`：远端隔离构建/探测脚本。参考构建只在一个唯一命名的 `/tmp` 副本里编译/运行，
  使用独立端口与假 OneBot；**不停止、不连接、不读写** `~/shinxbot2/shinxbot2` 的线上进程、配置或端口。
  线上实例仅用于经授权的备份样本冒烟迁移（配置只在本地忽略目录处理，不提交）。

## 目录结构

```
src/shinxbot/            框架：配置、CQ、OneBot、运行时、插件 SDK/管理器、核心命令、备份、迁移、CLI
src/shinxbot_plugins/    37 个默认可热插拔 Python 插件（同第三方插件契约）
plugins/                 运行时外部插件安装目录（Git 安装目标）
config/                  shinxbot.toml + 每插件配置（真实配置 gitignored）
data/                    每插件状态、注册表、群策略（gitignored）
resource/                题库/宠物文案及运行时媒体缓存
tests/                   单元、集成、golden 回归
tools/cpp_oracle/        隔离 C++ oracle 构建与采集脚本
docs/                    插件开发与其他说明
deploy/                  systemd 与 Docker 桥接覆盖
```

## 许可证

延续上游 [LGPLv3](LICENSE)。仅编写独立插件而不修改框架代码时，插件可采用其他许可证。
