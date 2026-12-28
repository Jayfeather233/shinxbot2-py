# shinxbot2-py plugin development

The Python runtime loads every default plugin through the same hot-pluggable
plugin manager as third-party plugins. A plugin is a Python package (or a
single `.py` file) below `./plugins/`, or a built-in package below
`src/shinxbot_plugins/`.

## Minimal plugin

```python
# plugins/my_plugin/__init__.py  (or plugin.py)
from shinxbot import HelpLevel, Message, MsgMeta, Plugin


class MyPlugin(Plugin):
    name = "my_plugin"          # must equal the directory / file name
    version = "1.0.0"
    description = "One-line summary shown by /plugin info"
    kind = "function"           # "function" for messages, "event" for request/notice

    async def setup(self) -> None:
        # Called once before the plugin becomes active. Create config/timers here.
        self.ctx.every(60.0, self._tick)  # automatically cancelled on unload/reload

    async def _tick(self) -> None:
        ...

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        if message.text == "ping":
            await self.ctx.bot.send("pong", meta)

    async def help(self, meta, level=HelpLevel.PUBLIC_ONLY) -> str:
        return "ping：回复 pong"

    async def reload_state(self, meta) -> bool:
        # called by /plugin reload-config; return False if the plugin has no state to reload
        return False

PLUGIN = MyPlugin
```

- Built-ins and external packages use the same contract.
- `PLUGIN` must be a subclass of `shinxbot.Plugin`; `name` must match the plugin id.
- `on_message` is invoked for every non-admin message, including `internal`
  synthetic messages. Return early when not interested. Exceptions are caught
  per plugin by the runtime (logged and reported to the current chat).
- `on_event` is invoked for OneBot `request` and `notice` events while the bot
  is enabled. Exceptions are caught and logged.
- `setup` errors abort loading and leave any old instance active during reload.
- `teardown` is the place to flush in-memory state. Background work must be
  created with `ctx.spawn`, `ctx.every`, or `asyncio.to_thread` awaited inside a
  handler; never create untracked raw tasks/threads.
- Do not keep module-level mutable state: a code reload imports a fresh module.

## Paths and configuration

`PluginContext` (`self.ctx`) exposes:

| Member | Meaning |
| --- | --- |
| `ctx.bot` | `BotFacade`, see below |
| `ctx.http` | `HttpClient`, see below |
| `ctx.logger` | `.info/.warning/.error` with plugin name prefix |
| `ctx.root` | absolute deployment root |
| `ctx.config_dir` | `./config/plugins/<name>/` (created) |
| `ctx.data_dir` | `./data/plugins/<name>/` (created) |
| `ctx.resource_dir` | `./resource/<resource_name or name>/` |
| `ctx.resource_root` | `./resource/` |
| `ctx.download_dir` | `./resource/download/` |
| `ctx.config_path(*parts)` / `ctx.data_path(*parts)` / `ctx.asset_path(*parts)` | path helpers |
| `ctx.load_config(default, filename="config.json")` | read JSON from config_dir, create with default if missing |
| `ctx.save_config(data, filename="config.json")` | atomically write JSON |
| `ctx.load_data(filename, default=None, create=False)` / `ctx.save_data(filename, data)` | same for data_dir |
| `ctx.every(interval, callback, immediate=False)` | tracked periodic async/sync callback |
| `ctx.spawn(coro)` | tracked background task |
| `ctx.backup_add(path, rele_path="", password="")` | include path in `/backup` (AES-256 zip) |
| `ctx.progress_register(desc, progress=0)` / `ctx.progress_unregister(bar)` | progress shown by `/progress` |

Default plugins use JSON like the C++ implementation; `load_config` returning
the default creates the file on first run. Always handle missing/invalid fields
gracefully. Real API keys must never be logged or committed. New code should
make external base URLs/models configurable while accepting legacy fields.

## BotFacade — `ctx.bot`

All network methods are async:

- `ctx.bot.qq` → bot QQ number; `ctx.bot.is_op(user_id)` → bot operator (admin).
- `await ctx.bot.send(text, meta)` → trimmed `send_msg` in the same chat.
  Empty/whitespace-only text sends nothing and returns `{"data":{"message_id":0}}`.
  Returns the parsed OneBot response dict.
- `await ctx.bot.call(action, payload)` → `POST /<action>` with JSON, returns
  parsed JSON (usually dict with `status`, `retcode`, `data`, optional `wording`/`msg`).
- `await ctx.bot.get(action, payload=None)` → `GET /<action>`.
- `await ctx.bot.send_all_op(text)` → private message to every bot operator.
- `await ctx.bot.get_stranger_name(uid)`, `get_group_member_name(uid, gid)`,
  `get_username(uid, gid)` (gid=0 → stranger), `display_name_in_group(meta, uid)`
  (fallback `用户<uid>`).
- `await ctx.bot.is_group_admin(gid, uid)` (role != "member"; callers combine with `is_op`),
  `is_group_member(gid, uid)`, `is_friend(uid)`.
- `await ctx.bot.send_file_private(uid, path)`.
- `await ctx.bot.inject_message(payload_dict)` → re-enter the whole pipeline
  (admin router + all plugins). Used for `internal` messages and synthetic
  group messages. Calling it from a handler is a direct nested await; calling
  from a timer queues behind current work.

  A trusted built-in plugin that delegates rendering to another plugin may use
  `inject_message(payload, policy_exempt=("renderer_name",))`. This exempts
  only the named renderer from the group blacklist for that synthetic message;
  it does not exempt direct user events. For example, `img` uses this while
  rendering `美图 列表` through `forwardgenerator`.

`MsgMeta`: `message_type` (`group`/`private`/`internal`), `user_id`, `group_id`,
`message_id`. `meta.for_user(uid)` / `meta.for_group(gid, uid)` build synthetic
destinations (zero ids allowed). OneBot helpers expect positive ids for real users.

`Message`: `.text` is the normalized CQ string; `.segments` is the expanded
OneBot message-segment list; `.meta`, `.raw` original event, `.raw_message`.
`.message_type`, `.user_id`, `.group_id`, `.message_id` shortcut `.meta`.

## CQ and helper functions

`from shinxbot.cq import ...`:
`cq_encode`, `cq_decode`, `trim` (ASCII space/tab/CR/LF only, like C++),
`expand_string_to_message_array`, `message_array_to_string`,
`extract_qq_from_at_segment`, `my_string_to_uint64`/`my_string_to_int64`
(first numeric run, matching C++ quirks), `to_human_string`, `similarity`.

`from shinxbot.internal import InternalType, make_internal_message`.

Reverse-HTTP authentication supports `Authorization: Bearer <event_token>`,
`X-ShinxBot-Token`, and the OneBot 11 `X-Signature: sha1=<hex(HMAC-SHA1(token,
raw body))>` used by NapCat's HTTP event reporters.

`from shinxbot.storage import read_json, write_json, read_text, write_text`.

## HttpClient — `ctx.http`

Async wrappers around `aiohttp`, honoring the C++ proxy flag:

- `await ctx.http.get(url, headers=None, params=None, use_proxy=False, timeout=None) -> str`
- `await ctx.http.post(url, json=None, headers=None, use_proxy=False, timeout=None) -> str`
- `await ctx.http.download(url, destination_path, headers=None, use_proxy=False, timeout=None) -> Path`
- `await ctx.http.request("GET"/"POST", url, ...) -> (status, text)`

Non-2xx and network failures raise `shinxbot.http.HttpRequestError` (a
`RuntimeError`; structured `.status` and `.body` are available on HTTP error responses). Default timeout is long (600 s); pass a smaller `timeout` for
chat-facing third-party calls when appropriate. `use_proxy=True` uses
`HTTP_PROXY`/`HTTPS_PROXY` from the environment; `False` is a direct connection.
For tests, monkeypatch/inject a fake `ctx.http` rather than touching real sites.

## Images and CPU work

Pillow is a runtime dependency. Decode/transform/render inside
`await asyncio.to_thread(work)` so the event loop (heartbeat/messages) is not
blocked. Save outputs atomically where practical. C++ ImageMagick output is not
byte-identical; aim for the same behavior, formats, dimensions, visual result
and reply templates. Fonts must be discovered portably (Windows and
Debian/Docker); never rely on a Linux-only absolute path. For nonogram font
discovery may try `fc-match` when available, then Pillow/TTF fallback from
common OS locations.

`asyncio.to_thread` is only for moving a **synchronous CPU/blocking call**
inside your own handler off the event loop. It is not a sandbox: a Python
thread cannot be forcibly killed, a non-cooperative loop keeps consuming CPU
and can exhaust the thread pool, and fatal interpreter/native crashes still
take down the process. Never wrap the whole async `on_message` handler with
it: calling an async function in a worker thread only creates a coroutine;
awaiting it back on the main loop does not move execution, while running it
under a separate loop breaks the main-loop affinity of `ctx.bot`, aiohttp
sessions and plugin locks. Keep plugin handlers async, await IO normally, and
offload only self-contained synchronous work to `asyncio.to_thread`.

Each plugin handler has a cooperative async timeout from
`[plugins].handler_timeout_seconds` (default 120 seconds). If your plugin has
an intentionally long operation, override it on the plugin class:

```python
class Exporter(Plugin):
    name = "exporter"
    handler_timeout_seconds = 600  # shorter or longer than the global default
```

Set it to `0` (or a negative number) to disable the guard for that plugin.
Prefer specific timeouts around individual external calls for ordinary chat
commands, and reserve long-lived budgets or background tasks for operations
such as export/import and large uploads. File uploads through `ctx.bot`
already use `[onebot].file_transfer_timeout_seconds` (default 1800 seconds).
The guard is cooperative and cannot stop synchronous CPU loops or interpreter
crashes; use a separate process when hard isolation is required.

## Testing built-ins

Run `.venv/Scripts/python.exe -m pytest -q` from the project root. Use the
`fake_onebot` fixture in `tests/conftest.py`; it records every API call and
implements login/message/member lookups. Typical test:

```python
runtime = BotRuntime(RuntimePaths.at(tmp_path), config)
await runtime.start()                 # requires fake_onebot fixture/api_base
try:
    await runtime.manager.enable("my_plugin")
    await runtime.submit_event({... OneBot message ...})
    assert fake_onebot.find("send_msg", ...)
finally:
    await runtime.stop()
```

Do not call real QQ, real OpenAI/Gemini/Bilibili endpoints or read production
secrets in tests. Deterministic outputs/templates should follow the C++
plugin; random IDs, timestamps and external values should be injectable or
normalized in assertions.

## Default-plugin storage map

Old data is imported by `shinxbot migrate`; Python built-ins use these paths:

| Plugin(s) | Config / state in new layout |
| --- | --- |
| `openai` | config_dir `openai.json`; data_dir `gpt3_5/<session>.json`, `gpt3_5/backups/<session>/…` |
| `gemini`, `randomReply`, `auto_approve`, `birthday`, `memberchangef`, `guessmap` (`maps.json`, `cooldown.json`), `guessletter` (`letterbank.json`), `nonogram` (`nonogram.json`), `img` (`img.json`), `msg_forwarder` (`forwarder.json`), `responder` (`responder.json`), `poke` (`poke.json`) | `ctx.config_dir/<legacy filename>` |
| `responder` assets | `resource/reply/` (register backup) |
| `img` assets | `resource/mt/` (register backup) |
| `guessmap` assets | `resource/guessmap/images/` (register backup); hint caches in `resource/guessmap/` |
| `nonogram` assets/config pictures | `resource/nonogram/answer/` (register backup), temp files in `resource/nonogram/` |
| `auto114` | `resource/auto114/homodata.txt` |
| `cat` | `resource/cat/cat_text.json`; state `ctx.data_dir/user_list.json`, `ctx.data_dir/users/<qq>.json` |
| `warn_recorder` | `ctx.data_dir/warns.json` |
| `informer` | `ctx.data_dir/informer.json` |
| `op_gray` | `ctx.data_dir/g_list.json` |
| `img_fun` temp | `resource/download/` (delete temp outputs after sending) |
| `random_color` cache | `resource/r_color/<RRGGBB>.png` |

Plugins with no config (`dice`, `hhsh`, `original`, `fudu`, `luck`, `httpcats`,
`getJapaneseImage`, `ocr`, `bilidecode`, `nativeQuery`, `NGgame`, `recall`,
`forwardgenerator`, `img_fun`, `random_color`, `warn_recorder` config keys,
and all event plugins) use only their own `resource_name` if needed. Override
`resource_name = "reply"` (etc.) on the class when the resource folder name
differs from the plugin id.
