# Hermes Agent SDK（脚本调用接口）

`hermes_agent_sdk` 让 Python 脚本像调用 `kimix.utils.prompting` / `kimi_agent_sdk` 一样调用 Hermes Agent：
一行 `prompt("...")` 即可启动一个带完整内置工具、会话上下文、压缩与配置继承的 agent 回合；
需要多个独立会话时使用 `Session` 类。

它直接复用现有的 `AIAgent`、工具注册表、`config.yaml`、上下文压缩与 `state.db`，
不是第二个运行时。

## 快速开始

```python
from hermes_agent_sdk import prompt, compact_default_context, clear_default_context

print(prompt("列出这个仓库的 Python 入口文件"))
print(prompt("其中哪一个启动 CLI？"))      # 同一默认会话，自动带上上一轮上下文

compact_default_context()                  # 原地压缩较早的上下文（/compress 的等价操作）
clear_default_context()                    # 丢弃上下文并换一个新的 session id
```

显式会话（推荐在脚本里使用，资源边界清晰）：

```python
from hermes_agent_sdk import Session

with Session(cwd="./my-project") as session:
    answer = session.prompt("运行测试并总结失败原因")
    print(answer)

    print(session.usage())                 # token / 请求数 / 上下文占用
    session.compact()                      # 压缩较早的上下文
    print(session.prompt("继续修复第一个失败用例"))

    session.clear()                        # 清空上下文，重新开始
```

## 与 kimi 接口的对应

| kimix / kimi_agent_sdk | hermes_agent_sdk | 说明 |
|---|---|---|
| `prompt(text)` | `prompt(text, session=None, ...)` | 惰性创建并复用同一个默认会话；返回最终回复文本（kimi 返回 `None`，这里返回值更便于脚本使用） |
| `prompt_async(text)` | `prompt_async(...)` | `asyncio.to_thread` 包装，不阻塞事件循环 |
| `clear_default_context()` | `clear_default_context()` | 清空默认会话上下文；无默认会话时创建一个新的 |
| `compact_default_context()` | `compact_default_context(focus=None, keep_last=None, preview=False)` | 压缩默认会话；无默认会话时为 no-op，返回 `CompressResult \| None` |
| `Session.create(...)` | `Session(...)` / `create_session(...)` | 构造即创建（AIAgent 延迟到首次 prompt 才真正构建） |
| `session.prompt(...)`（async） | `session.prompt(...)` / `session.aprompt(...)` | 同步方法 + 异步包装；返回回复文本 |
| `session.clear()` | `session.clear()` | 丢弃历史并**轮换 session id**（Hermes 的会话身份决定 state.db 行、工具去重/守卫的 task 键，不能复用旧 id） |
| `session.compact(keep_last=...)` | `session.compact(keep_last=..., focus=..., preview=...)` | 压缩较早上下文并返回 `CompressResult`（默认原地；`compression.in_place: false` 时轮换 session id） |
| `session.cancel()` | `session.cancel(message=None, hard_cancel=False)` | 可从其他线程调用以中断当前回合 |
| `Session.resume(id)` | `Session.resume(session_id, ...)` | 从 `state.db` 载入历史继续对话 |
| `print_usage()` | `print_usage(session=None)` / `session.usage()` | 用量汇总，见下 |

## 模块级 API（默认会话）

```python
from hermes_agent_sdk import (
    prompt, prompt_async,
    clear_default_context, compact_default_context,
    create_session, get_default_session, close_session,
    clear_context, compact_context, cancel_prompt, print_usage,
)
```

| 函数 | 作用 |
|---|---|
| `prompt(prompt_str, session=None, *, stream_callback=None, task_id=None, **turn_kwargs) -> str` | 向指定会话（默认会话）发送一轮；默认会话在首次调用时按当前 profile 配置创建 |
| `prompt_async(...)` | `prompt` 的异步版本 |
| `clear_default_context()` | 清空默认会话的上下文；若默认会话不存在则创建一个新的默认会话 |
| `compact_default_context(*, focus=None, keep_last=None, preview=False)` | 压缩默认会话上下文；无默认会话返回 `None` |
| `create_session(**options) -> Session` | 新建一个独立 `Session`，**不**替换默认会话 |
| `get_default_session() -> Session \| None` | 当前默认会话（已关闭则返回 `None`） |
| `close_session(session=None)` | 关闭指定会话（若它就是默认会话会同时清空默认指针）；`session=None` 关闭默认会话并清空默认指针 |
| `clear_context(session=None)` / `compact_context(session=None, **kw)` | 上下文管理别名；`session=None` 等价于操作默认会话 |
| `cancel_prompt(session=None) -> bool` | 中断指定（默认）会话当前正在运行的回合；没有正在运行的回合（含未构建 agent）时返回 `False` |
| `print_usage(session=None)` | 打印一行用量摘要；无默认会话时打印 `No active session.` |

默认会话是**进程级全局单例**：在测试或多任务脚本里，建议使用显式 `Session`，或在结束时 `close_session()`。

## `Session` 类

### 构造参数

```python
Session(
    *,
    model=None, provider=None, base_url=None, api_key=None, api_mode=None,
    session_id=None,
    cwd=None,
    enabled_toolsets=None, disabled_toolsets=None,
    max_iterations=None, run_budget_seconds=None,
    persist=False, session_db=None,
    quiet=True, platform="sdk",
    **agent_options,
)
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `model` / `provider` | profile 配置 | 缺省读取 `config.yaml` 的 `model.default`（兼容 `model.model`）与 `model.provider`（缺失时为 `auto`）。凭证、`base_url`、代理、credential pool 等按 `AIAgent` 既有路由解析。 |
| `base_url` / `api_key` / `api_mode` | `None` | 显式覆盖服务端地址 / 密钥 / API 模式（`chat_completions`、`codex_responses`、`anthropic_messages`）。 |
| `session_id` | 新建时间戳 id | 同时作为每轮 `task_id`，使 cwd、结果去重（P-110）、文件守卫等按会话隔离。`clear()` 后会轮换。 |
| `cwd` | `None` | 工作目录。设置后每轮回合期间把 `TERMINAL_CWD` 与会话逻辑 cwd 都绑定到该目录：`read_file`/`search_files` 的相对路径、终端命令都在这里解析。不会 `chdir` 进程。 |
| `enabled_toolsets` | profile 的 `platform_toolsets.cli` 工具集 | `None` 跟随 CLI 平台配置（`hermes tools` 配置的那一份）；`[]` 不暴露任何工具（纯聊天）。 |
| `disabled_toolsets` | `None` | 从启用集合中移除的工具集。 |
| `max_iterations` | `agent.max_turns` | 单轮最多工具调用迭代数（未配置则不限）。 |
| `run_budget_seconds` | `agent.run_budget_seconds` | 单轮软时间预算。 |
| `persist` | `False` | `True` 时通过 `hermes_state_registry` 打开 profile 的 `state.db` 并持久化会话（可在 `hermes sessions` 中看到，可用 `Session.resume` 恢复）。默认只保存在内存。 |
| `session_db` | `None` | 传入现成的 `SessionDB` 句柄（隐含持久化；由调用方负责关闭）。 |
| `quiet` | `True` | 静默 agent 的状态输出（`quiet_mode` + `suppress_status_output` + `tool_progress_mode="off"`）；`stream_callback` 与显式传入的回调仍然有效。 |
| `platform` | `"sdk"` | 会话来源标识（写入 `state.db` 的 `source`：默认 `sdk`，进程若继承了 `HERMES_SESSION_SOURCE` 则以该环境变量为准；同时作为上下文引擎的平台）。SDK 平台被视为可进入 coding 提示词姿态的交互界面（`agent/coding_context.py`）。 |
| `**agent_options` | — | 原样转发给 `AIAgent`：各类回调（`tool_progress_callback`、`status_callback`、`thinking_callback`…）、`fallback_model`、`skip_memory`、`skip_context_files`、`max_tokens`、`reasoning_config` 等。`skip_background_review` 默认为 `True`（避免脚本每轮额外触发后台复盘 LLM 调用），需要时显式传 `False`。 |

### 方法与属性

| 成员 | 说明 |
|---|---|
| `prompt(text, *, stream_callback=None, task_id=None, **turn_kwargs) -> str` | 运行一轮并返回最终回复文本。`stream_callback` 接收逐段文本增量（`str`）。`**turn_kwargs` 转发给 `run_conversation`（如 `system_message`、`prelude`）。回合失败（`failed=True`）时抛 `TurnFailedError`。空文本抛 `ValueError`，非字符串抛 `TypeError`。 |
| `run(text, ...) -> dict` | 同 `prompt` 的参数，但返回原始 `run_conversation` 结果字典（`final_response`、`messages`、`failed`、`interrupted`、`completed`…），不抛 `TurnFailedError`。 |
| `aprompt(text, ...) -> str` | `prompt` 的异步包装（工作线程执行）。 |
| `clear() -> None` | 丢弃历史、关闭当前 agent，并轮换 `id`；下一次 `prompt` 使用新的 session id 重建 agent。 |
| `compact(*, focus=None, keep_last=None, preview=False) -> CompressResult \| None` | 压缩上下文（与 `hermes chat` 的 `/compress` 共用 `compress_now`；默认原地，`compression.in_place: false` 时会轮换 session id）。`focus` 为摘要保留主题提示；`keep_last=N` 保留最近 N 组对话原文；`preview=True` 只预览不改动。agent 未构建或历史不足 `MIN_MESSAGES`（4 条）时返回 `None`。若压缩导致会话 id 轮换，会同步更新 `id` 并迁移会话级状态（yolo 会话开关、MCP 累计），持久化时还会 flush。 |
| `cancel(message=None, *, hard_cancel=False) -> bool` | 请求停止当前正在运行的回合（线程安全，不获取会话执行锁）。没有正在运行的回合（含未构建 agent 或回合间隙）或已关闭时返回 `False`；回合间隙调用不会影响下一轮。 |
| `usage() -> dict` | 见下方“用量”。 |
| `close() -> None` | 关闭底层 agent、释放 SDK 自己打开的 `state.db` 句柄；幂等。关闭后 `prompt`/`run`/`clear`/`compact`/`agent` 均抛 `SessionClosedError`。 |
| `agent`（属性） | 底层 `AIAgent`；首次访问时构建（可用于高级操作，例如查看 `agent.tools`）。 |
| `id` / `session_id`（属性） | 当前会话 id（clear 或压缩轮换后变化）。 |
| `history`（属性） | 当前 OpenAI 格式消息历史的浅拷贝（`[{"role": ..., "content": ...}, ...]`）。 |
| `last_result`（属性） | 最近一轮的原始结果字典（尚未运行则为 `None`）。 |
| `model` / `provider` / `closed`（属性） | 生效的模型、提供方、是否已关闭。 |

上下文管理器：`with Session(...) as s:` 退出时自动 `close()`。

### 持久化与恢复

```python
from hermes_agent_sdk import Session

with Session(persist=True) as s:
    sid = s.id
    s.prompt("记住：项目代号是 bluebird")

# 之后的进程 / 下一次运行：
with Session.resume(sid) as s2:
    print(s2.history)            # 已恢复上一段对话
    print(s2.prompt("项目代号是什么？"))
```

- `Session.resume(session_id, **options)` 默认 `persist=True`，从 profile 的 `state.db` 读取会话行与历史；
  会话不存在时抛 `SDKError`，且已经打开的 DB 句柄会被释放。
- 也可以传 `session_db=...` 使用自定义数据库（由调用方管理其生命周期）。
- `persist=False`（默认）时不会写 `state.db`，该会话不可 `resume`。

### 用量

`session.usage()` 返回字典，包含：

- 身份：`session_id`、`model`、`provider`、`messages`
- 累计：`requests`（API 调用数）、`input_tokens`、`output_tokens`、`total_tokens`、
  `cache_read_tokens`、`cache_write_tokens`、`reasoning_tokens`、
  `estimated_cost_usd`、`cost_status`
- 上下文占用（已有请求上报用量后出现）：`context_used`、`context_max`、`context_percent`、
  `context_source`、`context_estimated`

`print_usage()` 输出一行摘要，例如：

```
Session 20270101_082605_221bd9 | model=claude-sonnet-4-5 | messages=4 | requests=2 | tokens=240 (in 200 / out 40) | context=12% (15,000/128,000)
```

## 异常

| 异常 | 触发 |
|---|---|
| `SDKError` | 基类（`RuntimeError` 子类）；如 `Session.resume` 找不到会话 / 未启用持久化 |
| `SessionClosedError` | 对已关闭会话执行 prompt/run/clear/compact/agent |
| `TurnFailedError` | `prompt()`/`aprompt()` 的回合以 `failed=True` 结束（provider 错误、计费、策略拦截等）；原始结果在 `exc.result`，历史仍保留在 `session.history` |

`run()` 不抛 `TurnFailedError`，适合需要自行判断 `failed`/`interrupted` 的调用方。

## 流式与回调

```python
chunks = []
answer = session.prompt("解释一下这个报错", stream_callback=chunks.append)
print(answer == "".join(chunks))   # 增量拼接即最终回复
```

需要工具事件时通过 `agent_options` 传入 `AIAgent` 已有回调：

```python
Session(
    tool_progress_callback=...,
    event_callback=...,
    status_callback=...,
)
```

在 `quiet=True`（默认）下状态输出被抑制，但显式回调照常触发；`quiet=False` 时恢复 CLI 式的状态打印。

## 配置来源

SDK 会话与 CLI 共用同一个 profile（`HERMES_HOME` / `config.yaml` / `.env`）：

- `model.default`、`model.provider`、`model.base_url`、凭证池：默认模型路由
- `platform_toolsets.cli`：默认启用工具集（与 `hermes tools --platform cli` 一致）
- `agent.max_turns`、`agent.run_budget_seconds`：默认迭代上限与预算
- 其余配置项（压缩 `compression.*`、结果去重 `result_dedup.*`、审批 `approvals.*`、记忆、技能等）与正常会话完全一致地生效

审批（危险命令/写入）沿用 Hermes 的非交互规则：无交互界面且未启用网关审批时按 `approvals.*`
配置解析（默认自动放行，`approvals.mode: off` 等照常生效）。

## 注意事项与限制

- **同步阻塞**：`prompt`/`run`/`compact` 会阻塞调用线程（Hermes 核心是同步的）。在 asyncio 中请用
  `await session.aprompt(...)`、`await prompt_async(...)` 或自行 `asyncio.to_thread`。
- **单会话串行**：同一个 `Session` 上的多线程 `prompt` 会被内部锁串行化；需要并行请开多个 `Session`。
  只有 `cancel()` 设计为执行期间从其他线程调用。
- **`clear()` 会轮换 session id**：这是 Hermes 的会话边界语义（工具去重/守卫按 task/session id 记录，
  旧 id 的缓存引用的是已丢弃的上下文）。需要保留会话身份请继续使用同一个 `Session` 而不调用 `clear()`。
- **`compact()` 的摘要调用**：与其他 Hermes 面一致，使用当前模型/辅助模型配置做摘要；
  历史过短（<4 条）不会执行并返回 `None`。`preview=True` 可无损预演。
- **默认不做后台复盘**：`skip_background_review=True` 避免脚本每轮额外触发复盘 agent 的 LLM 调用；
  如需自改进记忆/技能复盘，传 `skip_background_review=False`。
- **默认不落盘**：只有 `persist=True` 或显式 `session_db=` 才写入 `state.db`。
- **无内置超时参数**：需要超时/主动停止时，在另一个线程调用 `session.cancel()`，或自行用线程/信号控制。

## 测试

- `tests/hermes_agent_sdk/test_session.py`：Session 行为（配置默认值/工具集、历史累积、流式、clear、compact（含轮换）、持久化/resume、取消、错误、异步）
- `tests/hermes_agent_sdk/test_default_api.py`：默认会话模块函数
- `tests/hermes_agent_sdk/test_workspace.py`：cwd 绑定与 `sdk` 平台的 coding 姿态
- 相关回归：`tests/agent/test_coding_context.py`（coding 姿态判定）与 `tests/ci/test_prompt_surface.py`（提示面快照未变）
