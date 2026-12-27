# Fork notes - Eynzof/hermes-agent-cn

英文版：[`FORK_NOTES.md`](./FORK_NOTES.md)

本文记录 `main` 分支相对官方上游 `NousResearch/hermes-agent` 的 fork 专属改动。新的行为补丁应使用 `[CN-fork] P-NNN: ...` 提交信息，并在本文登记。

## 补丁总览

| ID | 目标文件 | 做了什么 | 为什么需要 | 上游状态 |
|---|---|---|---|---|
| P-198 | `hermes_cli/config.py`、`hermes_cli/web_routers/{config_env,oauth,models,skills}.py`、`tools/skills_tool.py`、`hermes_cli/auth_qwen.py`、`hermes_cli/web_server_app.py`、`hermes_cli/web_server_messaging.py`、`hermes_cli/{model_switch_providers,models,models_local,model_catalog,providers}.py`、`tests/hermes_cli/{test_p198_instant_page_tier1,test_auth_qwen_provider,test_web_oauth_dispatch,test_web_server_config_offloop}.py` | 消除桌面端/仪表盘配置页切换的 Tier-1 内核加载瓶颈：(1) **纯只读 GET 解除全局 `_SKILLS_PROFILE_LOCK` 锁竞争**——将 `/api/config`、`/api/env`、`/api/providers/oauth`、`/api/model/info`、`/api/model/moa` 与 `/api/skills` 由 `_profile_scope` 切换为仅含 ContextVar 档案/密钥作用域的 `_config_profile_scope`（`config_scoped_to_thread`）；同时保持 `ensure_starter_config_file()` 存在即无锁快返、仅首次建档时持有 `CONFIG_MUTATION_LOCK`，为 `tools/skills_tool.py::_SKILLS_CACHE` 字典读写补齐短锁 `_SKILLS_CACHE_LOCK`，并完整保留全部写接口的 `config_write_scope`；(2) **已停服 `qwen-oauth` 被动状态改为纯本地只读**——`get_qwen_auth_status()` 改为 `resolve_qwen_runtime_credentials(refresh_if_expiring=False)` 并本地校验过期时间，被动轮询零网络请求；(3) **修复多档案 OAuth 缓存键串扰并引入文件 mtime 即时失效**——`_oauth_cache_key` 改为 `(hermes_home_key(), auth_files_mtime_stamp)`（覆盖 `auth.json` 与 `.anthropic_oauth.json` stat 签名，并辅以代际号防止并发刷新覆盖失效结果），彻底消除 `"current"` 跨档案碰撞并在外部 CLI 登录/登出后即时失效；(4) **修复启动预热并将 `_channel_managed_env_keys()` 改为纯清单记忆化**——`_warm_platform_registry()` 在启动守护线程中依次预热 `refresh_platform_plugins()`、`platform_registry.plugin_entries()` 与 `providers.list_providers()`；缓存导入期捆绑平台清单，使 `_channel_managed_env_keys()` 仅读取清单并按 `(hermes_home_key(), platform_manifest_stamp(), bundled_root)` 记忆化，不导入任何重型适配器模块；(5) **堵住 `GET /api/model/options` 非阻塞路径的前台网络泄漏**——`non_blocking_catalogs=True` 时向 `fetch_models_dev()`、`list_agentic_models("ollama-cloud")`、`get_label()`、`is_aggregator()` 透传 `allow_network=False`，并为 `model_catalog.get_catalog()` / `get_curated_nous_model_ids()` 新增 `cache_only=True`（冷命中时直接返回捆绑/缓存数据并在后台 SWR 刷新）。 | 根治打开 `配置 → 模型` 出现 ~3 秒「正在加载模型配置…」转圈及多页面切页卡顿：消除 `/api/providers/oauth` 持有 `_SKILLS_PROFILE_LOCK` 跨 1.2–20s 同步 Qwen 刷新阻塞 `/api/config` 与 `/api/env`、首次 `GET /api/env` 承担 819–1,213 ms 冷插件发现与适配器导入、多档案 OAuth 缓存串扰及冷 `GET /api/model/options` 3.27s 前台网络拉取。 | 通用仪表盘延迟、读写锁分离与非阻塞目录修复，适合提给上游。 |
| P-195 | `session_rules/previews.py`（新增）、`tui_gateway/{methods_profiles,session_registry,agent_callbacks}.py`、`persistence/sqlite/_state/common.py`、`persistence/sqlite/conversation/{sessions,_store/sql_common}.py`、`agent/{chat_completion_wait_notice,status_output,chat_completion_helpers,chat_completion_stream_monitor}.py`、`gateway/{run_turn_runner,run}.py`、`tests/contracts/_reference/conversation/sessions_listing.py`、`tests/tui_gateway/test_profile_preview_workspace_strip.py`（新增）、`tests/agent/test_stream_provider_wait_and_ttft.py`（新增） | (1) **会话与档案摘要剥离 `[Hermes UI Workspace]` 系统注入块**：在 `session_rules/previews.py` 新增纯函数 `strip_ui_workspace_blocks()` 与 `format_message_preview()`，统一接入 `tui_gateway/methods_profiles.py:_latest_message_preview`、`tui_gateway/session_registry.py:_session_live_item`、`persistence/sqlite/conversation/sessions.py:_read_bot_sessions`、`persistence/sqlite/_state/common.py:_shape_preview`、`persistence/sqlite/conversation/_store/sql_common.py:_PREVIEW_RAW_SELECT` 及内存契约参考实现；在截断前先剥离 `[Hermes UI Workspace]...[/Hermes UI Workspace]`（含首尾空白、CRLF、多行与多块变体），剥离后为空时按契约安全回退空串或前一条可见消息；(2) **流式请求提前触发 `provider_wait` 等待心跳且不再借道 `thinking_callback`**：在 `StreamingWaitMonitor` 的 `first_chunk` 阶段提前从 20s 起周期节流发送 `status_callback("provider_wait", ...)`（复用 `HERMES_PROVIDER_WAIT_STATUS_INTERVAL_SECONDS`，`<=0` 关闭，与非流式通道对齐，收到首块后停止）；在 `agent/status_output.py` 统一 `ProviderStatusCallback` / `uses_provider_status_channel()` / `emit_provider_status()` 并标记 `tui_gateway` 与规范本地视图的 `status_callback`，确保 `_emit_wait_notice` / `_emit_diagnostic_wait` 在注册了实时 UI 状态通道时一律走 `status_callback("provider_wait", ...)`（保留 `DiagnosticText` 分类）、绝不借道 `thinking_callback`，同时保持无 `status_callback` 的纯 CLI 兼容与消息平台防刷屏隔离。 | (1) 桌面端发送消息时前置注入 `[Hermes UI Workspace]...[/Hermes UI Workspace]`，原先未剥离直接截断前 80 字符导致 Bot 侧栏与会话列表把真实发言完全挤出截断窗口；(2) 流式请求在本地慢推理/排队前 60 秒无阶段反馈，满 60 秒后又借道 `thinking_callback` 发送等待提示，导致桌面端将其误判为首条推理 token、TTFT 失真为 60s。 | 通用摘要清理与流式等待状态/TTFT 修复，适合提给上游。 |
| P-194 | `hermes_cli/auth_plugin_providers.py`、`hermes_cli/inventory.py`、`hermes_cli/auth.py`、`hermes_cli/model_switch_providers.py`、`tests/hermes_cli/test_google_ai_ultra_explicit_picker.py`（新增） | 在 `hermes_cli/auth_plugin_providers.py` 新增三态判定 `plugin_oauth_account_signed_in(provider_id)`，仅针对非内置、非环境借用且同时声明了 Hermes 主动应用内登录流程（`start_pkce_login` 或 `start_device_login` 三件套）与 `account_status()` 的 OAuth 插件（`oauth_external` / `oauth_device_code`），依据 `logged_in == True` 且 `expired != True`（异常时失败关闭）返回登录态；并将其统一接入 `inventory._filter_explicit_provider_rows`、`auth.is_provider_explicitly_configured`（同时在 `account_status()` 报告未登录或已过期时拒绝残留凭据池记录）、`get_plugin_oauth_auth_status` 以及 `model_switch_providers`（`_lap_canonical_rows`、`_overlay_has_creds`、`_collect_authed_provider_slugs`）。内置 OAuth 与外部 CLI 借用凭据（`qwen-oauth` 外部文件、`gh_cli`、外部无 Hermes 登录流插件等）行为保持不变。 | 修复用户主动通过 PKCE+DPoP 登录 `google-ai-ultra` 后，当 `config.yaml` 当前 `model.provider` 为其他服务商时桌面端 `model.options(explicit_only=True)` 静默过滤整行导致看不到 Gemini 4/3.5 模型的问题；确保 1 小时 `access_token` 过期但 7 天 `refresh_token` 授权仍有效时保持可见，未登录或授权过期时稳定隐藏。 | 通用插件 OAuth 显式过滤修复，适合提给上游。 |
| P-193 | `agent/process_bootstrap.py`、`agent/anthropic_credentials.py`、`hermes_cli/web_server_oauth.py`、`hermes_cli/model_switch_providers.py`、`tests/hermes_cli/test_p193_loopback_proxy_and_claude_probe.py`（新增） | (1) `_get_proxy_for_base_url()` 复用 `agent.proxy_bypass.is_loopback_host`，在未配置 `NO_PROXY` 时也对回环地址（`127.0.0.1`、`localhost`、`::1`）强制绕过 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`，与 `web_routers/config_env.py` 的端点探活逻辑对齐；(2) 新增零密文探针 `probe_claude_code_credentials_status()`（遵守 `auth.adopt_external_logins: false`，仅解析 `~/.claude/.credentials.json` 元数据不返回 token 本体，macOS 钥匙串检查不带 `-w`/`-g`），并将被动状态入口（`web_server_oauth._claude_code_only_status` 与 `model_switch_providers._overlay_has_creds`）切换至该探针。 | (1) 避免用户开启 Clash/系统代理且未设 `NO_PROXY` 时，接入本机网关（Magpie、CC Switch、Ollama、LM Studio）出现“探活通过、实际对话被代理截断失败”的分裂行为；(2) 避免桌面端打开引导页或 `/model` 时静默读取 Claude Code 凭据密文或触发 macOS 钥匙串 `-w` 授权弹窗。 | 通用回环代理与钥匙串隐私修复，适合提给上游。 |
| P-192 | `hermes_cli/web_server_gateway.py`、`tests/hermes_cli/test_dashboard_action_env_yolo_strip.py`（新增） | 在 `_profile_action_environment()` 中对所有网关类子进程命令（`gateway restart`、`-p default gateway ...`、`-p <profile> gateway ...`）显式剥离 `HERMES_YOLO_MODE`（大小写无关，与 `gateway_runtime_start.DAEMON_STRIPPED_ENV` 对齐），且不修改父进程环境。 | 防止父进程 dashboard 开启单档案 `--yolo` / `HERMES_YOLO_MODE=1` 时，把进程级免审批环境变量继承给服务全部档案的多路复用网关子进程，导致所有档案被静默免审批。 | 通用安全隔离修复，适合提给上游。 |
| P-191 | `hermes_cli/web_routers/ops.py`、`hermes_cli/web_server.py`、`hermes_cli/web_server_app.py`、`gateway/run_wake.py`（新增）、`gateway/control_socket.py`、`gateway/run_bootstrap.py`、`gateway/run_adapters.py`、`gateway/run_adapters_recovery.py`、`tests/hermes_cli/serve_handler_ledger.json`、`tests/hermes_cli/test_ops_shutdown_and_wake.py`（新增）、`tests/gateway/test_run_wake.py`（新增） | 为桌面端可靠性补齐两项受鉴权、向后兼容的核心后端生命周期接口：(1) **`POST /api/shutdown`**——强制 Dashboard session token 鉴权（未鉴权返回 `401`）与严格本机托管门禁（直连回环地址且无代理转发头、回环绑定、非公网 OAuth 门禁、非嵌入式网关进程且通过 `is_desktop_owned_backend()`，否则返回 `403`）；立即返回 `{"ok": true, "shutting_down": true}`，50ms 异步回调置 `app.state.uvicorn_server.should_exit = True`（幂等去重，兼容 `shutdown_event`），并在 `standalone_lifespan` 退出阶段执行有界内存会话落盘与 `persistence_assembly.close_all_stores()`（触发 SQLite `PRAGMA wal_checkpoint(PASSIVE)`）；(2) **`POST /api/gateway/wake`**——受鉴权且带 2s 幂等防抖（`{"ok": true, "debounced": true, "gateway_running": true}`，无网关时安全返回 `{"ok": true, "gateway_running": false}`）的系统唤醒/网络恢复接口，同进程直调 `GatewayRunner`、独立进程经现有跨平台 `GatewayControlServer`（新增 `wake` verb）通知后台网关，立即重置未暂停的主/副 profile 重连退避并广播唤醒沉睡中的重连 watcher（`gateway/run_wake.py`），同时对在线 IM 适配器执行有界活性检测与断链快恢，不扰动健康连接或不可重试 fatal 状态。 | 根治两项桌面端 P0 可靠性问题：(1) 桌面端退出调用 `POST /api/shutdown` 原先命中 `404`，导致 Windows 每次退出空等 3s 后被 `taskkill /F` 硬杀，跳过 SQLite 退出期 WAL checkpoint；(2) macOS 盒盖唤醒或切网后，飞书、微信、钉钉、企微、QQ 等 IM 长连接会因半开连接或指数退避静默失联长达 2–5 分钟。 | 桌面端专属生命周期与唤醒接口；通用控制套接字 `wake` verb 与优雅退出落盘值得提给上游。 |
| P-190 | `agent/checkpoints/manager.py`、`agent/checkpoints/turn_binding.py`（新增）、`agent/checkpoints/undo_hint.py`、`agent/tool_executor.py`、`agent/turn_context.py`、`agent/turn_tool_round.py`、`agent/runtime_session_lifecycle.py`、`persistence/conversation/messages.py`、`persistence/sqlite/conversation/_store/{api_content,timeline}.py`、`persistence/sqlite/conversation/messages.py`、`persistence/workers/sessions.py`、`persistence/sqlite/workers/{_lifecycle,executions}.py`、`hermes_cli/web_routers/sessions.py`、`tui_gateway/{checkpoints,methods_tools}.py`、`tui_gateway/contracts/tools_commands.py`、`gateway/session_tui_ops.py`、`apps/shared/src/gateway-contract.{generated.ts,openrpc.json}`、`tests/contracts/_reference/**`、`tests/agent/checkpoints/test_turn_checkpoint_binding.py`（新增）、`tests/tui_gateway/test_rollback_rewind_binding.py`（新增）、`tests/gateway/test_session_tui_ops_rewind_phase2.py`（新增）、`tests/contracts/conversation/test_merge_display_metadata_contract.py`（新增）、`tests/persistence_sqlite/workers/test_worker_verbs.py`、`tests/persistence_sqlite/workers/test_worker_receipts.py` | 在 `release/v1.0-stable` 上以零 SQLite 表结构变更、100% 向后兼容方式落地 Rewind Phase 2 三项内核增强：(1) **对齐 legacy `tui_gateway` 的 `rollback.list` 参数**——为 `tui_gateway/methods_tools.py` 补齐可选 `undo_since`（支持 Unix 秒或 ISO-8601 字符串）与 `undo_message_id`（解析保留前缀边界并在省略 `undo_since` 时解析目标行时间戳），并同步对齐 canonical `gateway/session_tui_ops.py` 与 `RollbackListParams`，返回 `undo_hint`（受影响文件列表与提示文案），不传参时行为 100% 不变；(2) **在 `display_metadata` 记录每轮 user 消息与 Shadow Git Checkpoint 绑定**——`CheckpointManager` 在新建快照或命中未变更已有快照时记录 `last_checkpoint_for(working_dir)`（`hash` / `cwd` / `taken_at`），每轮首次触发时经不破坏 prompt 缓存的 `merge_message_display_metadata`（及托管 worker 动词 `session.message_display_metadata`，不修改 `content` 与 `api_content`、保留既有 metadata 键；未开启/容器后端/无持久化 DB 时静默跳过）写入当轮 `user` 消息 `display_metadata.checkpoint`，并确保 `GET /api/sessions/{id}/messages` 与 `GET /api/sessions/{id}/timeline` 透传该对象（未绑定条目不增加冗余字段）；(3) **`rollback.restore` 新增可选 `skip_history_rewind: bool = False`**——在 `RollbackRestoreParams`、legacy `tui_gateway` 与 canonical `gateway/session_tui_ops.py` 支持仅恢复磁盘文件（兼容安全模式与 `all=True` 强制模式）并返回 `history_removed: 0`，把多轮对话回溯留给前端明确编排（先恢复文件再 `session.undo` / `session.edit`），避免双端重复裁切最新 1 轮导致轮次错位。 | 支撑桌面端图形化回溯确认弹窗与「对话 + 磁盘文件」一键联动回滚在 canonical 网关与独立 `hermes dashboard` 两种模式下均可用，同时保持 `state.db` 零 schema 变更与 prompt 缓存稳定。 | 通用回溯与检查点能力增强，适合提给上游。 |
| P-189 | `cn_plugin_mirror/patches/dingtalk/0003-dashboard-env-vars.patch`（新增）、`cn_plugin_mirror/NousResearch/hermes-labs-plugins/49f0c0fa124107ab6e672dfe187ddd669f648bd6/dingtalk/register.py`、`hermes_cli/config.py`、`hermes_cli/web_server_messaging.py`、`scripts/smoke_runtime_bundled_plugins.py`、`tests/cn_plugin_mirror/test_dingtalk_cn.py`、`tests/hermes_cli/test_messaging_catalog_plugin_metadata.py`、`tests/test_cn_bundle_plugins.py` | 根治桌面端侧栏「钉钉接入」消失的回归问题，从镜像补丁与内核捆绑清单两层同时修复：(1) 新增 `cn_plugin_mirror/patches/dingtalk/0003-dashboard-env-vars.patch`，在 `dingtalk/register.py` 的 `dashboard_env_vars` 显式补齐 `DINGTALK_DM_POLICY` 与 `DINGTALK_ALLOWED_USERS`，并显式声明 `dashboard_required_env=("DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET")`（对齐 `wecom` P-184 与 `qqbot` P-185）；(2) 修复 `hermes_cli/config.py::_platform_manifest_paths(source="bundled")` 改为优先读取 `HERMES_BUNDLED_PLUGINS`（与 `bundled_plugins_dir()` / `plugins_discovery` 一致），不再硬编码 `get_project_root() / "plugins" / "platforms"`；同步重构 `hermes_cli/web_server_messaging.py::_card_env_table()`，直接合并 `_manifest_env_info(_platform_plugin_manifests(source="bundled"))`（优先级：core 声明 > bundled 清单 > user 清单），不再依赖导入期 `OPTIONAL_ENV_VARS` 与进程级 `_core_env_keys` 缓存，使所有捆绑插件 `plugin.yaml` 的 `requires_env` / `optional_env`（含 `DINGTALK_DM_POLICY`、`DINGTALK_ALLOWED_USERS`，以及保留在 `_card_env_table()` 与 Keys 页、按 `SETUP_HIDDEN_ENV_SUFFIXES` 不入配置卡片的 `DINGTALK_ALLOW_ALL_USERS`）稳定生效。 | 桌面端依据 `GET /api/messaging/platforms` 返回的 `dingtalk.env_vars` 是否含 `DINGTALK_DM_POLICY` 决定侧栏是否露出「钉钉接入」；此前 `dingtalk/register.py` 漏配该键，且 `_platform_manifest_paths(source="bundled")` 忽略 `HERMES_BUNDLED_PLUGINS`、`_card_env_table()` 又过滤掉导入期不在 `OPTIONAL_ENV_VARS` 中的捆绑清单键，导致即便 `dingtalk/plugin.yaml` 已声明 `optional_env: DINGTALK_DM_POLICY`，接口仍只返回 `DINGTALK_CLIENT_ID` 与 `DINGTALK_CLIENT_SECRET`。 | `hermes_cli/config.py` 与 `hermes_cli/web_server_messaging.py` 修复通用且值得提给上游；`dingtalk` 镜像补丁同样值得提给 `NousResearch/hermes-labs-plugins`。 |
| P-188 | `hermes_cli/artifacts/{__init__,models,store,scanner}.py`、`hermes_cli/web_routers/report_export.py`、`tests/test_hermes_artifacts.py`、`tests/hermes_cli/test_artifacts_router.py`、`tests/hermes_cli/test_report_export.py` | 打磨产物资料库与报告导出链路：(1) **已发布 Markdown 产物支持直接导出 `.docx`/PDF 且保持版本目录不可变**——`ArtifactStore._manifest_to_detail()` 对 `source == "published"` 且 `manifest.file_path` 为空的产物经 `_ensure_within` 校验后动态解析并填充 `<HERMES_HOME>/artifacts/<slug>/versions/v<N>/<entry_file>`（不写回 `manifest.json`，保持跨机可移植性）；`report_export._delivery_folder()` 检测到源文件位于当前档案 `artifacts/<slug>/versions/v<N>/` 内时自动将导出目录落在 `artifacts/<slug>/exports/<stem>-v<N>-export`（冲突沿用 `-<uuid>` 后缀），确保不可变 `versions/v<N>/` 100% 不被污染，同时在锁定托管目录与 SSH 工作区场景下对合法产物版本/导出路径正确放行、不放宽 `.env`/`auth.json`/`config.yaml`/`state.db` 与符号链接 403 防线，且零改动 `files.py::fs_write_text`；(2) **无显式 `summary` 产物自动提取 1–2 行纯文本摘要（≤140 字）**——新增 `extract_auto_summary`，覆盖 `markdown`/`slides`（跳过 YAML frontmatter、`---` 分页线、代码块与 `Note:` 演讲备注并去除 Markdown 符号）、`files`（JSON 入口优先读 `note`/`description`/`summary`，否则生成简洁文件概览）、`svg`（优先 `<title>`/`<desc>`，兜底 `<text>`）及 `page`（复用 `extract_html_search_summary`）；`publish()` 未传或仅传空白 `summary` 时自动填充，`_manifest_to_detail()` / `list_artifacts()` 对已有旧 manifest 按需补全，`reindex()` 写入 FTS5 索引可检索，Track 1 扫描器同步复用。 | 解决桌面端两项体验缺陷：已发布 Markdown 产物因 `file_path` 为 `null` 无法直接导出 `.docx`/PDF，以及未手写 `summary` 的卡片在 `/artifacts` 网格中出现大片留白与高度参差。 | 紧随 P-186 的 fork 打磨补丁，后续可随产物资料库一并提给上游。 |
| P-187 | `hermes_cli/web_routers/memory_pending.py`（新增）、`hermes_cli/web_routers/ops.py`、`hermes_cli/web_server.py`、`hermes_cli/write_approval_commands.py`、`tools/memory_tool_store.py`、`approval/write_approval.py`、`approval/boundary.py`（新增）、`approval/allowlist_file.py`（新增）、`approval/expired_rules.py`（新增）、`approval/gate.py`、`approval/gateway_wait.py`、`approval/prompt.py`、`approval/provenance.py`、`approval/__init__.py`、`tools/builtin/files/{guards,tool}.py`、`tools/terminal_tool.py`、`tools/user_device/{routes,dispatch,transfer}.py`、`terminal_backends/{docker,credential_files}.py`、`agent/{managed_worker,terminal_approval_batch}.py`、`gateway/{session_managed_worker,session_pending_controls,session_controls,session_busy_controls,session_local,run_turn_runner,run_turn_runner_approval_text}.py`、`gateway/platforms/base_exec_approval.py`、`hermes_cli/{config,config_worker_save,cli_modal_mixin,gateway_agent,web_server_session_relay_prompts}.py`、`tui_gateway/{methods_prompt,server}.py`、`tui_gateway/contracts/{common,server_requests,canonical_sessions,prompt_voice}.py`、`locales/*.yaml`、`apps/shared/src/gateway-contract.{generated.ts,openrpc.json}`、`tests/hermes_cli/serve_handler_ledger.json`、`apps/docs/content/en/developer-guide/programmatic-integration.md` 及对应行为契约测试 | 从官方 `upstream/main` 精准向后移植两项 P0 后端能力到 `release/v1.0-stable`（零改动 `state.db` schema、完整保留 P-076 兼容）：(1) **P0-4 `/memory pending` 交互式记忆待审 API**：`GET /api/memory` 新增 `pending_count`、新增 `GET /api/memory/pending`、`POST /api/memory/pending/{pending_id}/approve`、`POST /api/memory/pending/{pending_id}/discard`（支持 `all` + 可选 `{"ids": [...]}` 限定已审列表、8 位十六进制 ID 防穿越校验、`MemoryStore.preview_pending_operations` 逐条预览及 `stale`/`unpinned` 判定）；(2) **P0-2 安全审批后端增强**：受保护文件及 `.bashrc`/`~/.ssh/config` 写入精确脱敏 Diff 预览（结构化 `file_diff` 载荷、逐 diff 行脱敏与多词引号口令掩码、大文件局部变更 Diff、按真实模糊匹配引擎预览、Shell/SSH 零上下文行防泄漏邻近密码、聊天平台含代码围栏文件仍可审批）；执行位置 `runs_on` 与沙箱边界元信息 `boundary`（`approval/boundary.py`，并推迟沙箱创建至审批通过之后）；过期审批保存为持久规则（`approval.save_rule` 同时支持规范 `AuthorityConnection` 与兼容 `tui_gateway`、`rule_proposal`、`why` 策略解释行及 17 语言包、`command_allowlist` 并发写锁与读回校验失败自动回滚）；单会话免重启 YOLO 状态记忆（规范 `config.set key=yolo` 写入即时广播 `session.info`、`gateway/session_local.py` 准确解析三态持久化与活态覆盖，不影响其他会话）。 | 为中文桌面端（H50）提供与官方 100% 对齐的 `/memory pending` 审阅 REST 接口及安全审批 Diff/沙箱边界/过期存规则/单会话免重启 YOLO 的 HTTP 与 WS 协议支撑。 | 移植自 `upstream/main`（`fd982e4d70c`、`ccb0b10e77f`、`f7c53f2aaa2`、`6451fbdd062`、`18585f05a94`、`48cd61810ca`、`2d24fb606b8`、`343ff12ef2e`、`f9a7fa48559`、`48a408bb671`、`c29a5c4d525`、`392aac9d195`、`0b5663e343e`、`7450dd95509`），并补齐规范网关 `approval.save_rule` 与单会话 YOLO 实时 `session.info` 广播。 |
| P-186 | `hermes_cli/artifacts/{__init__,models,index,store,scanner}.py`（新增）、`hermes_cli/web_routers/artifacts.py`（新增）、`hermes_cli/web_routers/report_export.py`（新增）、`hermes_cli/web_routers/status.py`、`hermes_cli/web_models.py`、`hermes_cli/web_server.py`、`hermes_cli/artifact_cmd.py`（新增）、`hermes_cli/subcommands/artifact.py`（新增）、`hermes_cli/subcommands/__init__.py`、`hermes_cli/main.py`、`skills/artifacts/SKILL.md`（新增）、`skills/productivity/microsoft-office/scripts/report_{md,export}.py`（移植自 `upstream/main` `27ee5cc19df`）、`tui_gateway/contracts/events.py`、生成物（契约/路由账本/技能文档/prompt 快照）、`tests/test_hermes_artifacts.py`（新增）、`tests/hermes_cli/test_artifacts_router.py`（新增）、`tests/hermes_cli/test_report_export.py`（新增） | 实现 P0-1 双轨 Artifact 产物资料库 MVP（含 Slides）并同步上游 Markdown/DOCX/PDF 报告导出：(1) 新增 `hermes_cli.artifacts` 包，以 `<HERMES_HOME>/artifacts/<slug>/manifest.json` + 不可变 `versions/v<N>/` 作为磁盘事实源，支持全部 9 类冻结产物（`page`/`markdown`/`slides`/`files`/`svg`/`code`/`image`/`pdf`/`link`）、自动提取 HTML `<meta name="hermes:search">` / `<meta name="claude:search">` 摘要、`base_version` 乐观锁（`409 {error: "version_conflict", current_version}`）、多文件 `patch`/`replace`/`remove`、Deko 风格 `edit_version`（每处 `old_text` 必须恰好匹配 1 次，否则 422 整体回滚）以及独立可一键重建的 SQLite WAL + FTS5 索引库 `index.db`（严禁修改 `state.db` 表结构）；(2) 新增 Track 1 中英双语增量扫描器（`hermes_cli/artifacts/scanner.py`），经 `connect_tracked(..., uri=True)` 只读带游标扫描 `state.db`，识别 `write_file`/`patch`/`image_generate`/`text_to_speech` 结构化工具调用、`MEDIA:` 标签、Markdown 图片/外链及中英文创建动词并过滤 `.whl`/`node_modules`/敏感缓存；(3) 挂载全部 10 条 `/api/artifacts` REST 路由（含 `Range` 字节流、原始路径 + 符号链接 + 敏感文件 403 防护、`source="auto"` 幂等去重与 `POST /api/artifacts/reindex`），通过网关 WS 总线广播 `artifact.created` / `artifact.updated` / `artifact.deleted`，并在 `/api/status` 暴露 `capabilities.artifacts`；(4) 移植 `upstream/main` (`27ee5cc19df`) 的 `report_export.py` 与 `microsoft-office/scripts/report_{md,export}.py`，缺依赖/缺脚本时返回清晰 JSON 降级并兼容冻结运行时 `__run-script`；(5) 遵循 Narrow Waist 新增 `hermes artifact publish|edit|list|read` CLI（支持 `--json`，不向核心 `tools[]` 新增工具）与内置技能 `skills/artifacts/SKILL.md`。 | 为 Hermes CN 桌面端与 CLI 提供统一、可版本化、可全文检索的产物资料库（交互网页、Markdown、Slides 演示文稿、SVG、代码、PDF 与资产包）与报告导出能力，同时保持 `state.db` 零改动与核心 `tools[]` 精简。 | `report_export.py` 移植自上游 `27ee5cc19df`；`hermes_cli.artifacts`、`/api/artifacts`、`hermes artifact` 与 `skills/artifacts` 为 fork 先行 MVP，后续可提给上游。 |
| P-185 | `cn_plugin_mirror/patches/qqbot/0002-env-policy-markdown-fallback-and-state.patch`（新增）、`cn_plugin_mirror/NousResearch/hermes-official-plugins/a2cd37a61a887b9f82125be046bb7e096e349610/qqbot/{plugin.yaml,gateway_env.py,register.py,send.py,adapter.py}`、`scripts/smoke_runtime_bundled_plugins.py`、`tests/cn_plugin_mirror/test_qqbot_cn.py`、`tests/test_cn_bundle_plugins.py` | 加固 `qqbot` 镜像插件以对接桌面端消息接入向导并修复运行态问题：(1) 在 `plugin.yaml`、`gateway_env.py`（`env_enablement` 与 `AUTHZ["own_policy_env"]`）、`register.py`（`dashboard_env_vars`）、`send.py` 与 `QQAdapter.__init__` 接通 `QQ_DM_POLICY`（默认 `"pairing"`，同时作为桌面端能力探测键）、`QQ_GROUP_POLICY`（支持 `"open"` / `"allowlist"` / `"pairing"` / `"disabled"`）与 `QQ_MARKDOWN_SUPPORT`，环境变量优先级高于 `config.yaml` 默认值；(2) 在 `QQAdapter._send_text_to` 新增 Markdown 自动降级：当 `msg_type=2` 发送收到 400/403 权限拒绝类错误（如 `not allowed to use markdown`）时，自动将该实例 `_markdown_support` 降级为 `False`、记录 `WARNING` 日志，并改用去 Markdown 纯文本（`msg_type=0`）重试一次；(3) `_open_gateway_ws()` 改为等待 `Hello (op 10)` → `Identify (op 2)` / `Resume (op 6)` → `READY` / `RESUMED` 握手完成（带超时）后才调 `_mark_connected()`，重连期间上报 `retrying`（`qq_ws_disconnected`），`4004`/鉴权失败上报不可重试 `fatal`（`qq_auth_failed`），`4014`/`4914`/`4915` 分别上报清晰的不可重试 `fatal` 错误码（`qq_intent_not_authorized`、`qq_bot_offline_or_sandbox`、`qq_bot_banned`）并通知网关；`aiohttp.ClientSession` 补齐 `certifi_bundle_path()` SSL context（对齐 `wecom`）。 | 原先 `qqbot` 未接通 `QQ_DM_POLICY`/`QQ_GROUP_POLICY`/`QQ_MARKDOWN_SUPPORT`，未获 Markdown 模板权限的个人机器人首句发送即因 400/403 失败；WS 建立即标 `connected` 导致 `4014`/`4914`/`4915` 假绿，重连期间未报 `retrying`，且 `4014`/`4914` 错误码含空格斜杠、`aiohttp` 缺少 `certifi_bundle_path()` 根证书上下文。 | `NousResearch/hermes-official-plugins`（`qqbot`）镜像补丁；值得提给上游。 |
| P-184 | `cn_plugin_mirror/patches/wecom/0001-dashboard-meta-and-connection-state.patch`（新增）、`cn_plugin_mirror/NousResearch/hermes-labs-plugins/49f0c0fa124107ab6e672dfe187ddd669f648bd6/wecom/{register.py,adapter.py}`、`scripts/smoke_runtime_bundled_plugins.py`、`tests/cn_plugin_mirror/test_wecom_cn.py`（新增）、`tests/test_cn_bundle_plugins.py` | 修复 `wecom` 企业微信智能机器人镜像插件的面板元数据与 WebSocket 连接状态机：(1) 修正 `wecom/register.py`：`dashboard_label` 改为 `"WeCom (AI Bot)"`，`dashboard_description` 改为双向 WebSocket 长连接智能机器人说明，`docs_url` 指向企业微信智能机器人长连接文档（`path/101463`），`dashboard_required_env` 补齐 `("WECOM_BOT_ID", "WECOM_SECRET")`（兼作桌面端能力探测标识），`dashboard_env_vars` 补齐 `WECOM_DM_POLICY`、`WECOM_GROUP_POLICY`、`WECOM_ALLOWED_USERS`；(2) 修正 `wecom/adapter.py`：`aibot_subscribe` 鉴权返回 `errcode != 0` 抛 `WeComAuthError` 并在首次连接与重连时标记不可重试 `fatal`（`wecom_auth_failed`）；`_listen_loop` 断线重连期间主动上报 `retrying`（`wecom_ws_disconnected`），重连成功后再 `_mark_connected()`；收到 `disconnected_event`（多实例互踢）时明确上报不可重试 `fatal`（`wecom_kicked`）、关闭 WS、清理待决请求并通知网关，杜绝前端永久假绿。 | 原先 `wecom` 面板元数据残留旧群机器人 webhook 文案并漏标 `WECOM_SECRET` 必填；鉴权失败被当成可重试连接错误死循环，断线重连期间不报 `retrying`，收到 `disconnected_event` 仅置 `_running=False` 导致前端永久停留在假绿 `connected`。 | `NousResearch/hermes-labs-plugins`（`wecom`）镜像补丁；值得提给上游。 |
| P-183 | `persistence/conversation/usage.py`、`persistence/sqlite/conversation/usage_analytics.py`、`hermes_cli/web_routers/analytics.py`、`tests/contracts/_reference/conversation/usage_analytics.py`、`tests/contracts/conversation/test_usage_analytics_contract.py`、`tests/hermes_cli/test_usage_analytics_contract.py`（新增） | 对齐 `GET /api/analytics/usage` 与桌面端数据分析契约（`Eynzof/Hermes-CN-Desktop#827`），且保持上游既有 `UsageAnalytics` 方法签名与返回体完全不变：在 `UsageAnalytics`、`SQLiteUsageAnalytics` 与 `InMemoryUsageAnalytics` 中新增 4 个只读查询方法（`usage_daily_breakdown`、`usage_by_model_provider`、上限 50 条的 `top_usage_sessions`、支持上界 `started_before` 的 `usage_window_totals`）；在 `/api/analytics/usage` 中补齐 `top_sessions`、`daily`/`by_model` 的 `cache_write_tokens`、`by_model` 的 `provider`/`cache_read_tokens`/`cache_write_tokens`/`reasoning_tokens`（按 `(model, provider)` 合并辅助调用用量且不重复增加 `sessions`），以及空窗口全量归零（无 `null`）且含派生字段 `total_tokens`、`total_cache_write`、`avg_tokens_per_session` 的 `totals` 与不相交上期窗口 `comparison.previous_totals`。 | 原先 `GET /api/analytics/usage` 缺失 `top_sessions`、`cache_write_tokens`、`by_model` 的 `provider`/缓存/推理字段以及 `totals`/`comparison.previous_totals` 的 `total_tokens`/`total_cache_write`/`avg_tokens_per_session`，且空窗口下 SQLite `SUM()` 返回 `NULL`，导致最新 1.0.x 内核下桌面端 `/analytics` 页面触发 Zod 校验失败并误报「内核版本过旧」。 | 桌面端数据分析契约专属扩展；未改动上游原有 `UsageAnalytics` 方法契约。 |
| P-182 | `terminal_backends/shell_detect.py`、`tests/tools/test_shell_detect.py`、`tests/tools/test_shell_detect_corner_cases.py`、`tests/tools/test_terminal_auto_shell.py` | 修复 `detect_command_shell` 在 Windows 盘符路径下的路由回归：将 `pwsh:windows-path` 从 `STRONG` 降级为 `WEAK`（盘符路径为所有 Windows 工具共用，且 Git Bash 已由 P-052 `bash_fix` 在执行前规范化），新增 `STRONG` 级 `bash:posix-command-flags` 规则识别命令位紧跟小写 POSIX 短参数的经典 POSIX 工具（`rm`、`ls`、`cp`、`mv`、`mkdir`、`cat`、`tar`、`grep`、`sed`、`awk`、`head`、`tail`、`wc`、`ln`、`touch`、`diff`、`sort`、`uniq`、`cut`、`tr`、`xargs` 等，严格区分大小写并排除 PowerShell 参数名，绝不误伤 `-Recurse`/`-Force`/`-Path`），并补充 `STRONG` 级 `pwsh:call-operator` 保持前导 `& <target>` 调用判定为 PowerShell。 | 原先 `pwsh:windows-path` 权重为 `STRONG (4)`，导致 Windows 上任何携带未加引号盘符路径的 POSIX 或跨 shell 命令（如 `rm -rf C:\...`、`ls -la C:\...`、`mkdir -p C:\...`、`git -C C:\repo status`）都被强行劫持至 PowerShell，触发 `ParameterBindingException` 或命令不存在错误。 | 上游未合；与 P-175 一并值得提给上游。 |
| P-181 | `.github/workflows/release-runtime.yml`、`scripts/smoke_runtime_windows_pywin32.py`（新增）、`scripts/smoke_runtime_no_respawn.py`、`hermes_cli/windows_ssh_runtime.py`、`gateway/host_rendezvous.py`、`tests/test_runtime_release_workflow.py`、`tests/gateway/test_host_rendezvous.py`、`tests/hermes_cli/test_windows_ssh_runtime_private_file.py`（新增）、`tests/hermes_cli/test_windows_ssh_runtime_windows.py`（新增） | 修复 Windows 冻结运行时漏打 `win32timezone` 等隐式/动态导入 pywin32 模块与 `host_rendezvous` 吞错：(1) 在 `release-runtime.yml` 的构建环境校验与 PyInstaller 打包中仅针对 `win32` 显式校验并打入 11 个 pywin32 模块（`ntsecuritycon`、`pywintypes`、`win32api`、`win32con`、`win32event`、`win32file`、`win32gui`、`win32job`、`win32security`、`win32timezone`、`winerror`），不影响 macOS/Linux 产物；(2) 新增 `win32` 冻结 `.exe` 门禁 `scripts/smoke_runtime_windows_pywin32.py`（打包前实跑 `win32file.GetFileInformationByHandle`、`write_private_file`、`upload_token`/`read_token`、`hermes_dir_acl._grant_with_pywin32`、`host_supervisor.append_log_record` 与 `host_rendezvous.publish_record`），并让 `smoke_runtime_no_respawn.py` 校验独立 `dashboard` 在隔离锁目录下写入非空 `host-serve.token` 与一致的 `host-serve.json`；(3) 修复 `windows_ssh_runtime._open()` / `_write_new()` / `write_lock()` 在 `CREATE_NEW` 建档后校验或写入失败时先关句柄再删除新建的 0 字节/临时文件，绝不误删 `OPEN_EXISTING` 或碰撞的既有文件；(4) 修复 `host_rendezvous.publish_record()` 将异常捕获扩展至非 `OSError`（保留 `_validated_role` 在 `try` 前抛 `ValueError`），以 `WARNING` + traceback 显式记录并返回 `None`，避免被 `_best_effort` 静默降级为 DEBUG 或落盘无 token 的 `host-*.json`。 | Windows 打包态下 `win32file.GetFileInformationByHandle` 构造 `PyTime` 会由 C 扩展动态导入 `win32timezone`，缺失时导致 `windows_ssh_runtime._open()` 抛 `ModuleNotFoundError`、残留 0 字节 `host-serve.token` 且缺失 `host-serve.json`，同时让 `hermes_dir_acl._grant_with_pywin32()` 误判缺少 pywin32 退化为 `icacls`；`publish_record()` 仅捕获 `OSError` 又将该异常静默降级为 DEBUG 日志，导致桌面端连接本机外部 dashboard 失败。 | PyInstaller 打包与 smoke 门禁仅本 fork 需要；`windows_ssh_runtime` 失败清理 0 字节文件与 `publish_record` 捕获非 `OSError` 值得提给上游。 |
| P-180 | `agent/coordinator_mode.py`（新增）、`gateway/run_notifications_batch.py`（新增）、`gateway/run_notifications.py`、`tui_gateway/session_notifications.py`、`agent/subagents/config.py`、`agent/subagents/results.py`、`hermes_cli/config_defaults.py`、`apps/docs/content/en/user-guide/configuration.mdx`、`tests/gateway/test_report_batching.py`（新增）、`tests/agent/subagents/test_delegate_report_cap.py`（新增） | 移植自 `dev-fix`（PR #286 P-079 部分）：新增可选协调者模式（`agent.role: coordinator`、`agent.coordinator_mode: true` 或启用 `coordinator` 工具集；默认普通会话行为不变）与回合边界完成报告批量聚合（`gateway/run_notifications_batch.py`）。`gateway/run_notifications.py`（`order_pairs`）与 `tui_gateway/session_notifications.py`（`_notif_dispatch_delegation_batch` + `render_state_block`）将多条异步委派完成报告按 `delegation_id` 去重（最新状态优先）并按 `awaiting_human` / `failed` / `review_failed` → `completed` → `running` 排序，沿用现有持久 claim/complete 水位线合并投递；协调者父会话的子代理摘要受 `delegation.coordinator_max_summary_tokens`（默认 `4000`，约 16,000 字符，`0` 关闭）约束，按 `delegation.report_head_tail_ratio`（默认 `0.5`，50/50 头尾裁剪）裁剪并在 footer 附带 `child_session_id` 与 spill 指针，普通会话保持原静态上限与 75/25 裁剪不变。 | 多子代理异步完成报告此前按到达顺序分条投递，且协调者模式需要更均衡的头尾摘要裁剪与子会话回溯指针，同时不改变默认单会话体验。 | 报告排序与 50/50 头尾裁剪值得提给上游；协调者模式保持 fork 可选开关。 |
| P-179 | `tools/session_search_tool.py`、`agent/inline_tool_executors.py`、`agent/context_compressor_sections.py`、`tests/tools/test_session_search_include_tools.py`（新增） | 移植自 `dev-fix`（PR #286 P-078 部分）：`session_search` 新增 `include_tools` 参数（默认 `false`，开启时向 `role_filter` 追加 `"tool"` 以通过现有子串/LIKE 路由检索已归档工具行）与一跳子会话指针下钻（`_append_child_session_hits` 解析查询或命中文本中显式 `<task-report session_id="...">` / `session_id=...` / 时间戳会话 ID 指针，最多跟随一跳且受 `limit` 上限约束）；压缩恢复尾注补充 `session_search(include_tools=true)` 提示。 | 让模型在上下文压缩后能够直接检索工具输出与委派子会话细节，同时避免无界递归检索。 | 值得提给上游。 |
| P-178 | `agent/constraint_ledger.py`（新增）、`agent/context_compressor_sections.py`（新增）、`persistence/sqlite/_schema_ddl.py`、`agent/context_compressor.py`、`agent/agent_init.py`、`agent/turn_context.py`、`agent/turn_finalizer.py`、`agent/prepared_compaction.py`、`agent/subagents/spawn.py`、`agent/subagents/child_run.py`、`hermes_cli/config_defaults.py`、`apps/docs/content/en/user-guide/configuration.mdx`、`tests/agent/test_constraint_ledger.py`（新增） | 移植自 `dev-fix`（PR #286 P-078 部分）：在 `state.db` 中幂等新增 `constraint_ledger` 表与索引（`SCHEMA_SQL` 增量建表，兼容既有老库无缝升级且不破坏原表数据，只读路径对缺表老库安全降级），提供 `add_entry` / `active_entries` / `close_entry` / `expire_due` / `render_ledger_block` / `extract_from_user_message` / `maybe_extract_from_turn`；所有条目强制经 `tools.memory_tool_store._scan_memory_content` 威胁扫描（失败关闭），回合尾仅对已认证 `role="user"` 消息做确定性约束抽取（拒收工具/助手文本及超长粘贴块，单条最多 3 条且幂等）；活跃约束以 `<constraint_ledger>` 注入压缩摘要（保持 1.0 原有压缩阈值与提前压缩机制，不引入 92% 强制线）与委派子代理 brief，并在 `prepared_compaction.maybe_prepare` 的回合线程执行过期清理；支持 `compression.ledger_extraction`（默认 `true`）与 `compression.ledger_max_tokens`（默认 `500`）。 | 让用户的硬约束与纠偏脱离压缩摘要的转述漂移，并在压缩恢复与子代理委派时完整保留。 | 值得提给上游。 |
| P-177 | `tools/computer_use/ax_diff.py`（新增）、`tools/computer_use/batch_zoom.py`（新增）、`tools/computer_use/schema.py`、`tools/computer_use/tool.py`、`hermes_cli/config_defaults.py`、`apps/docs/content/en/user-guide/features/computer-use.md`、`tests/tools/test_ax_diff.py`（新增）、`tests/tools/test_computer_use_batch.py`（新增）、`tests/tools/test_computer_use_zoom.py`（新增） | 面向 v1.0 净室移植三项 `computer_use` 增强：(1) `action="batch"`（默认上限 `computer_use.batch_max_steps: 15`），前置 fail-closed 安全校验与逐项权限审批（所有步骤在启动后端前一次性核验，遇任一不安全步骤或审批拒绝立即中止，执行期逐项校验目标窗口与租约围栏，遇首个失败或未验证步骤即停）；(2) 语义 AX Diff（`ax_diff.py`），维护有界 LRU 缓存 `_LAST_AX_MAP` / `_LAST_FULL_FRAME`，在变更类动作与批处理后补充 `~/+/-` 差异摘要并跳过 `wait`/`list_*`/`capture`/`zoom`/`focus_app` 等只读或非变更动作，由 `computer_use.semantic_diff`（默认 `true`）与 `computer_use.ax_diff_max_lines`（默认 `50`）控制；(3) `action="zoom"`，基于会话最近一次全分辨率截帧按区域裁剪放大并返回 `origin_x`/`origin_y`/`scale_x`/`scale_y` 窗口坐标映射（无前置截帧报错）。 | 降低桌面多步操作的往返轮次与整屏截图 token 消耗，同时不放松任何安全校验与权限审批边界。 | 通用增强，值得提给上游。 |
| P-176 | `tools/browser_use_compact.py`（新增）、`tools/browser_use_shot.py`、`tools/browser_use_cli.py`、`tests/fixtures/prompt_surface/tools/browser_exec.json`、`tests/fixtures/prompt_surface/surfaces.json`、`tests/tools/test_browser_use_compact.py`（新增） | 为 `browser_exec` 新增精简感知助手 `inspect_compact()`（单行可交互元素 `e1..eN`、属性标注、`scope_selector` 范围过滤、截断计数与 `query_element(ref)` 详情查询）以及带 auto-wait 的实时 AX/DOM 定位器 `by_role` / `by_label` / `by_text`（支持 `click`/`fill`/`input_value`/`wait_for`/`count`）。经 `tools/browser_use_shot.py::install` 直接注入 `browser_harness.helpers`（不污染 stdin 脚本行号，且不覆盖用户 `agent_helpers.py` 自定义同名函数），并同步更新 `_HELPERS_DIGEST`。 | 压缩浏览器 AX 树输出体积，并消除页面跳转后旧快照引用失效导致的误点。 | 通用增强，值得提给上游。 |
| P-175 | `terminal_backends/shell_detect.py`（新增）、`terminal_backends/shell_modes.py`、`tools/terminal_tool_shell_mode.py`、`tools/terminal_tool.py`、`tests/tools/test_shell_detect.py`（新增）、`tests/tools/test_shell_detect_corner_cases.py`（新增）、`tests/tools/test_terminal_auto_shell.py`（新增） | 移植自 dev-fix（P-075）：`terminal` 的 `shell` 默认值改为 `"auto"`，新增两阶段遮罩+规则计分语法识别器（`detect_command_shell`），仅在宿主同时具备 bash 与 PowerShell 且未通过 `terminal.shell` 固定时按每条命令的语法自动选择执行 shell。单 shell 宿主不触发识别也不输出多余字段；双 shell 宿主下 `auto` 调用在非报错结果中附带 `{"shell": "<shell_type>", "shell_mode": "auto"}`，中性命令沿用宿主默认（POSIX 默认 bash，保持 1.0 持久 shell 行为不变）。 | 同时装有 Git Bash 与 PowerShell 的 Windows 机器上，模型经常混写 POSIX 命令与 PowerShell cmdlet，按命令自动识别可避免跑错 shell 空耗回合，且不影响单 shell 宿主与显式指定。 | 上游未合；值得提给上游。 |
| P-174 | `terminal_backends/shell_modes.py`（新增）、`terminal_backends/local_shell_mode.py`（新增）、`terminal_backends/process_registry_shell.py`（新增）、`tools/terminal_tool_shell_mode.py`（新增）、`terminal_backends/local.py`、`terminal_backends/process_registry.py`、`tools/terminal_tool.py`、`tools/terminal_tool_background.py`、`tools/code_execution_tool.py`、`tests/tools/test_shell_modes.py`（新增）、`tests/tools/test_terminal_shell_mode.py`（新增）、`tests/tools/test_terminal_dynamic_description.py` | 移植自 dev-fix（P-073）：为 `terminal` 工具新增每次调用可选的 `shell` 参数（`auto`/`bash`/`pwsh` 及常见别名归一化），以 `ShellProbes` 值对象作为宿主探测单一事实源；通过 ContextVar 与按模式缓存的二进制路径让 `LocalEnvironment.execute` 在同一会话内按调用切换 shell，后台 worker（`windows_spawn_argv` / `posix_pwsh_spawn_argv`）同步遵守模式与 Git Bash 路径/MSYSTEM 改写及 PS 5.1 降级；工具 schema 按宿主能力收窄 `shell` 枚举。不可用模式在审批前直接报错并列出可用模式，彻底杜绝静默降级且不放松任何安全审批。 | 原先整个会话锁死单一 shell，且目标 shell 不可用时会静默降级到另一种 shell，把 POSIX 语法丢进 PowerShell 执行（或反之）。 | 上游未合；值得提给上游。 |
| P-173 | `plugins/model-providers/volcengine/plugin.yaml`（新增）、`plugins/model-providers/volcengine/__init__.py`（新增）、`tests/hermes_cli/test_volcengine_provider.py`（新增） | 移植自 `dev-fix`（#176）：通过标准 `plugins/model-providers/` 发现机制新增火山方舟（Volcengine Ark）模型提供方插件（`volcengine`，别名 `ark` / `volcengine-ark`，环境变量 `ARK_API_KEY`，默认端点 `https://ark.cn-beijing.volces.com/api/v3`，默认辅助模型 `doubao-seed-2.0-mini`）。 | 让 `hermes auth`、`hermes model`、`hermes doctor` 与运行时提供方解析原生识别火山方舟及 `ark` 别名。 | 标准模型提供方插件，适合提给上游。 |
| P-172 | `tools/deferral.py`、`tools/calls.py`、`tools/connectors/managed.py`、`tests/tools/test_connector_local_batches.py`、`tests/fixtures/prompt_surface/`（重新生成） | 合入 `fix/tool-call-one-entry`（`3858b09e`）：将 `tool_call` 工具说明与 `calls` 字段描述改成与执行规则一致（每次只放一条，仅 `connectors__` 可合批）；在 `"Connectors are not available in this session."` 报错补充禁止通过终端、CLI 或修改配置绕路代办的提示。 | 原说明诱导模型将本地延迟工具合批导致反复被拒，连接器不可用时模型也容易绕道终端或改配置。 | 值得提给上游。 |
| P-171 | `tools/deferral.py`、`tools/schemas.py`、`tools/calls.py`、`agent/tool_search_activation.py`（新增）、`agent/agent_init.py`、`agent/tool_snapshot.py`、`agent/system_prompt.py`、`agent/turn_iteration_prep.py`、`agent/codex_runtime.py`、`agent/review_signals.py`、`hermes_cli/config_defaults.py`、`apps/docs/content/en/user-guide/features/tool-search.md`、`tests/tools/test_tool_surface_control.py`（新增） | 移植自 `dev-fix`（P-076/P-081）：新增整面工具预算（`tools.tool_search.surface_budget_tokens`、`surface_context_ratio`）、按工具/来源粒度的暴露覆盖（`exposure: direct\|deferred\|codemode\|hidden`、`always_load`、`hidden`）、隐藏工具直调拒绝门 `direct_call_gate`，以及 `agent/tool_search_activation.py::reachable_tool_names` 使能力门（技能索引、工具指引、看板完成、技能复盘提醒）改按“会话可达”而非仅看当前可见 `tools[]` 判定。默认策略严格保留 1.0 桌面高频核心工具（`web_search`、`memory`、`skill_view`、`terminal`、文件工具）直出以防小模型退化，且绝不放宽 `execute_code` 审批边界。 | 在不破坏小模型核心工具直出可靠性的前提下，提供细粒度工具面治理能力并修复延迟工具（`session_search`、`todo_list`、`computer_use`）的能力门误判。 | 底层能力通用；默认暴露策略为 fork 调优。 |
| P-170 | `agent/skills_index_budget.py`（新增）、`agent/prompt_builder.py`、`agent/skills_index_delta.py`、`tools/skill_usage.py`、`hermes_cli/prompt_size.py`、`agent/context_inventory.py`、`hermes_cli/config_defaults.py`、`apps/docs/content/en/user-guide/configuration.mdx`、`tests/agent/test_skills_index_budget.py`（新增） | 移植自 `dev-fix`（P-077）：为 `<available_skills>` 引入 Token 预算（`skills.catalog_budget_pct` 2.0、`catalog_max_tokens` 5000、`catalog_desc_max_chars` 1024；设 0 恢复旧版字母顺序）与 30 天半衰期衰减排序（`tools/skill_usage.py::decayed_usage_weights`，量化为确定性 log2 档位防前缀抖动）；固定技能（`hermes-agent` 与 `skills.auto_load`）始终保留完整描述，超预算技能通过 `[names only]` 行保留全部名字并兼容 `skills_index_delta`、`prompt_size` 与 `context_inventory` 统计；技能增量提示新增描述变更检测（`Descriptions updated`），并完整兼容 1.0 `index_desc_limit` 与内置技能开关（`bundled_skills_switch`）。 | 防止大量技能撑爆冻结的系统提示词，同时保持高频技能描述完整，并让会话中途的技能描述编辑在不击穿前缀缓存的情况下送达模型。 | 通用缓存优化；预算设 0 即恢复旧版字节。 |
| P-169 | `agent/mcp_tools_delta.py`（新增）、`tools/tool_search_catalog.py`、`agent/tool_snapshot.py`、`agent/turn_context.py`、`agent/turn_response_check.py`、`agent/system_prompt.py`、`agent/turn_tool_validation.py`、`agent/turn_tool_round.py`、`hermes_cli/config_defaults.py`、`apps/docs/content/en/user-guide/features/tool-search.md`、`tests/agent/test_mcp_tools_delta.py`（新增） | 移植自 `dev-fix`（P-077）：每个压缩窗口首次收到有效回复后冻结已组装的 `tools[]`（`tools.freeze_per_compaction_window`，默认 `true`）；窗口内 MCP/注册表增删或 schema 变更不再改动前缀里的 `tools[]`，改为通过单条累积尾部 user-message note（`consume_mcp_tools_note`，按 bridge / eager 模式自适应渲染）送达；调用窗口内已移除工具返回非惩罚性“当前不可用”错误（不计入非法工具重试次数）；压缩、显式 `/reload-mcp` 与切换模型（`invalidate_system_prompt`）时解冻窗口。 | 会话中途 MCP 重连或 schema 变化原本会改写请求头的 `tools[]`，直接击穿整段提示前缀缓存。 | 通用前缀缓存优化；配置 `false` 可关闭。 |
| P-168 | `agent/compression_config.py`（新增）、`agent/agent_init.py`、`agent/context_compressor.py`、`agent/context_compressor_prune.py`、`agent/prepared_compaction.py`、`hermes_cli/observability/shared_metrics_prepared_compaction.py`、`hermes_cli/config_defaults.py`、`tests/agent/test_prune_rearm_and_prepare_ahead_auto.py`（新增） | 从 `dev-fix`（P-082/P-107）平滑移植到 1.0 压缩架构：新增 `compression.proactive_prune_rearm_tokens`（默认 `0` = 使用触发阈值，保护交互式前缀缓存）以支持自定义裁剪重武装跑道，并将 `compression.prepare_ahead` 升级为三态（`"auto"` / `true` / `false`），附带 `min_prepare_turns`（默认 `2`）、`min_prepare_growth_ratio`（默认 `0.15`）及 `PreparedCompaction` 本地观测计数；保留 1.0 原有 50% 阈值与 `PREPARE_BAND_RATIO`，不引入 92% 强压线、不改动数据库表结构。 | 允许长任务按需缩短确定性裁剪的重武装间隔，同时让后台预压缩只在有实际轮次推进与上下文增长后启动，减少无谓摘要开销。 | 值得提给上游。 |
| P-167 | `hermes_state_usage.py`（新增）、`hermes_state.py`、`agent/session_token_ledger.py`（新增）、`agent/insights.py`、`tests/agent/test_session_token_ledger.py`（新增） | 从 `dev-fix`（P-084）移植：新增血缘用量查询（基于 `sessions.parent_session_id` 递归 CTE 的 `session_lineage_ids`、`session_usage_breakdown`、`session_lineage_usage`）、`agent/session_token_ledger.py`（关联主循环/辅助任务/子代理原始及加权 Token 与 `verification_evidence.db` 客观验证结果）以及 `hermes insights` 的 `Verified Token Ledger` 区块，零改动 `state.db` 表结构。 | 在不引入远端遥测的前提下，客观核算父子会话全血缘的每次验证通过所消耗 Token。 | 值得提给上游。 |
| P-166 | `agent/subagents/config.py`、`agent/subagents/spawn.py`、`agent/subagents/child_run.py`、`agent/subagents/batch.py`、`agent/subagents/background.py`、`agent/turn_iteration_prep.py`、`agent/turn_finalizer.py`、`agent/tool_executor.py`、`hermes_cli/config_defaults.py`、`tests/tools/test_delegation_child_budget_and_queue.py`（新增） | 从 `dev-fix`（P-079/P-083）融入 1.0 `agent/subagents/` 架构：新增子代理软/硬请求预算 `delegation.child_soft_request_budget`（默认 60）、`child_hard_request_budget`（默认 120，`0`=关闭）、`child_token_budget`（默认 0）与 `child_budget_notice`（默认 `true`，以缓存安全方式追加到最新工具结果）以及保留部分成果的 `budget_exhausted` 退出语义；同时支持有界 FIFO 准入队列（`max_queued_children`: 20）与等待人工输入时释放并发槽位（`release_slot_on_human_wait`: `true`、`max_pending_human_escalations`: 5）。 | 防止失控子代理耗尽请求或 Token 预算，同时保留阶段性结论，并避免超并发或人工等待阻塞后续后台子任务。 | 值得提给上游。 |
| P-165 | `agent/exploration_budget.py`（新增）、`agent/tool_executor_gates.py`（新增）、`agent/tool_executor.py`、`agent/agent_init.py`、`tools/builtin/files/tool.py`、`hermes_cli/config_defaults.py`、`hermes_cli/config_defaults_optional_env.py`（新增）、`tests/agent/test_exploration_budget.py`（新增） | 从 `dev-fix`（P-093/P-102/P-105/P-109）移植并按 E1 实测微调文案：会话级探索预算（`soft_calls`: 5、`hard_calls`: 10、重复阈值 2/2/6、`hard_gate`: `false`）、兼容纯调研/只读问答的软提示、记录已读 `path:line` 指针、失败 patch 不重置预算，以及 `read_file_tool` 宽读（`>8000` 字符）附带 `offset=/limit=120` 提示。 | 抑制过度读/搜循环且不误伤只读问答或中途阻断任务。 | 默认关闭硬拦为 fork 策略；宽读提示值得提给上游。 |
| P-164 | `agent/convergence_gate.py`（新增）、`agent/tool_executor_gates.py`、`agent/agent_init.py`、`agent/turn_context.py`、`hermes_cli/config_defaults.py`、`tests/agent/test_convergence_gate.py`（新增） | 从 `dev-fix`（P-100/P-104/P-109）移植并修复 E5 抓出的 2 个边界问题：在已落盘编辑后通过验证命令时追加缓存安全的 `[converged]` 提示（默认 `hard_gate: false`、终端探测共享预算、验证失败重开）；新增每轮用户新消息重置收敛态（`_reset_per_turn_agent_state`），并收紧 `is_verification_command` 排除 `mvn -v`/`pytest --version`/`pytest -h` 等版本帮助命令与 `pytest \|\| true`/`npm test \|\| true`/`pytest ; true` 等掩盖退出码的复合命令。 | 显著削减改完代码通过测试后的无效探测尾耗，同时避免污染下一轮只读问答或将掩盖失败的命令误判为验证通过。 | 默认关闭硬拦为 fork 策略；严格验证命令识别值得提给上游。 |
| P-163 | `agent/coding_context.py`、`agent/environment_probe.py`、`tools/env_probe.py`（新增）、`tests/tools/test_maven_cwd_env_probe.py`（新增） | 移植自 `dev-fix`（P-088/P-089/P-091 子集）：`_detect_profile` 识别含源码文件的无 git、无清单独立代码目录（继续排除 `$HOME`、临时目录根、文件系统根与纯文档目录）；`agent/environment_probe.py`（配套 `tools/env_probe.py` 门面）通过 `agent.session_client_env.toolchain_environ` 按会话 `(effective_path, VIRTUAL_ENV)` 缓存 Python 工具链探测结果（LRU 上限 16、上下文绑定后台线程），避免多会话网关复用错误的 PATH 探测结论。保持 1.0 持久 shell 默认开启、默认简体中文 SOUL 与现有 `client_env` 白名单红线不动。 | 让非 git 代码目录也能自动启用编程姿态，并确保不同客户端 PATH/venv 的会话获得准确的局部工具链提示。 | 通用改进，值得提给上游。 |
| P-162 | `tools/maven_output.py`（新增）、`tools/terminal_tool_result.py`、`tools/terminal_tool.py`、`tests/tools/test_maven_cwd_env_probe.py`（新增） | 移植自 `dev-fix`（P-094 / P-088 目录漂移子集）：`tools/maven_output.py` 将冗长 Maven `[INFO]` 脚手架与 `usage: mvn` 帮助输出压缩为要点摘要（保留构建结果、`Tests run:`、`[ERROR]`/`[FATAL]` 与模块头），同时将完整原日志落盘 spillover 并对未限定范围的 reactor 命令给出 `-Dtest=` / `-pl` 提示；`finalize_foreground_result` 在命令切换目录时输出 `cwd_changed`、`previous_cwd`，并在离开 `workspace_root` 时附带 `cwd_warning`。 | 避免多轮重复回放海量 Maven 脚手架日志，并及时暴露意外的 cwd 逃逸。 | 通用改进，值得提给上游。 |
| P-161 | `tools/builtin/files/models.py`、`tools/builtin/files/patch_compact.py`（新增）、`tools/builtin/files/tool.py`、`tools/builtin/files/operations.py`、`tools/builtin/files/v4a.py`、`agent/tool_executor.py`、`agent/turn_summary.py`、`hermes_cli/config_defaults_budget.py`（新增）、`hermes_cli/config_defaults.py`、`tests/tools/test_file_io_efficiency.py`（新增） | 移植自 `dev-fix`（P-092 / P-097）：将 `search_files` 的 `context` 硬上限收紧为 5 行（`MAX_SEARCH_CONTEXT`）并附 `_note` 引导改用 `read_file`；将 `read_file` 运行时默认上限校准为 `DEFAULT_READ_LIMIT = 800` 行、`_DEFAULT_MAX_READ_CHARS = 48_000` 字符（`file_read_max_chars: 48000`，保持 schema `maximum=2000` 且不改动 prompt-surface 快照）；新增 `file_tools.patch_diff_mode`（默认 `compact` / `full` / `range`），模型侧 JSON 返回紧凑 `changed_lines`（如 `L42-L58 (+4/-2)`），并通过单次调用 ContextVar 侧信道（`patch_display_capture_scope` + `enrich_patch_display_result`）在 `tool_result_metadata_callback` / `tool_complete_callback` / `tool.completed` 保留完整 unified diff 与增删行数，确保桌面端 `inline_diff`（含 V4A 多文件与远程后端）及 `TurnSummaryCollector`（另含 `changed_lines` 兜底解析）零回退。 | 显著降低文件工具上下文开销，同时保持桌面端行内 diff 与回合 `+N -M` 统计完整无损。 | 值得提给上游。 |
| P-160 | `tools/budget_config.py`（新增）、`agent/token_budget.py`（新增）、`tools/tool_output_bound.py`（新增）、`tools/spill_safety.py`（新增）、`utils/spill_safety.py`、`tools/results.py`、`tools/code_execution_tool.py`、`terminal_backends/environment_output.py`、`agent/tool_executor.py`、`hermes_cli/config_defaults_budget.py`（新增）、`hermes_cli/config_defaults.py`、`cli-config.yaml.example`、`apps/docs/content/en/user-guide/configuration.mdx`、`tests/tools/test_token_budget_and_bound.py`（新增） | 移植自 `dev-fix`（P-080）：建立统一按 Token 计量的工具产出预算体系（`token_budget:` > 旧键 `tool_output.max_bytes`/`tool_budget.mcp_result_size_chars` > 窗口比例默认）与统一 `<persisted-output>` 头尾预览信封（`executor_bounds_scope()` 由执行器统一托管、终端输出 30%/70% 头尾重加权、落盘失败保留信封标 `spill_status=unavailable` 且不抛异常）。桌面默认值校准为 `result_tokens: 12000` / `turn_tokens: 48000` / `mcp_result_tokens: 8000` / `per_tool.skill_view: 24000`，避免内置技能被截断触发反复重读，同时支持通过 `token_budget:` 任意收紧。将 `tools/results.py::_head_tail_preview` 扩展到全部超限文本结果，并在 `_write_to_spillover` 上叠加 `spill_safety`（`0o700` 私有目录、`0o600` 排他无 symlink 写入、Windows `newline=""` 与悬空链接防护）且完整保留 1.0 写后 `os.stat` + 逐字节回读校验。 | 统一工具输出 Token 预算与安全无损落盘机制，并在桌面交互场景下避免技能截断带来的额外 Token 消耗。 | 值得提给上游。 |
| P-114 | persistence/sqlite/_state/darwinfds.py（v1.0 之前在 dbfile.py） | macOS 上的「已删除 WAL 持有者」扫描（每次打开 state.db 写连接前由 `refuse_deleted_wal_generation` 调用）只看本用户、进程名以 `python` / `hermes` 开头的进程（用 `proc_name` 判断），非 vnode 的 fd 不再调 `proc_pidfdinfo`（v1.0 把扫描移到 `darwinfds`，改成全进程共用一次扫描、超时后退避，取代了 cn.3 里「超时通知线程退出」那部分）。拿不到 `proc_name` 时退回扫本用户全部进程。 | 官方 v0.23.6 每次打开都遍历本机所有进程的所有 fd：宿主 Mac 上 1200–1600 个进程、约 24 万个 fd，一次 7–19 秒，5 秒上限必然超时（等于什么都没查），每次超时还漏出一个占满 CPU 的线程直到进程退出；全量测试因此一批批卡到 900 秒超时。修复后一次 2–12 毫秒，真实删除 `-wal` 后仍能找到本进程和子进程这两个持有者。 | 官方同样有此问题（v0.23.6 和 main）。 |
| P-125 | `hermes_cli/catalog_platform_listing.py`、`hermes_cli/web_routers/messaging.py`、`tests/hermes_cli/test_cn_bundled_only.py`、`scripts/smoke_runtime_bundled_plugins.py` | 冻结运行时里，“还可以安装的平台”（`GET /api/messaging/platforms` 的 `available` 和配置向导）直接返回空列表，不下载插件目录。源码安装不变。 | 以前这个接口要先下载约 6 MB 的 `plugin-catalog.json`，没有总时限，升级后第一次读平台列表超过 30 秒。列表里的插件反正装不了（P-122）。 | 只有本仓库需要（跟随 P-122）。 |
| P-159 | `hermes_cli/web_server_session_relay.py`、`hermes_cli/web_server_session_relay_prompts.py`、`gateway/session_config.py`、`tests/hermes_cli/test_session_relay_cn_compat.py`（新增） | 在不放宽上游规范契约的前提下，补齐独立 `SessionRelay` → 规范网关路径对 CN-fork `/api/ws` 字段的兼容：`fix_up_old_shape` 剥离 `prompt.submit` 的 `client_message_id`（缺少 `submission_id`/`input_id` 时将非空 `client_message_id` 映射为 `submission_id` 以保持重试幂等），并剥离 `session.resume` 的 P-100 重连回放字段（`since_seq`、`since_session_id`、`epoch`）；`OldPromptWire` 按会话跟踪网关下发的 `execution_generation`，为省略该字段的旧式 `session.interrupt` / `session.redirect` / `session.steer` 自动补齐；规范网关 `gateway/session_config.py::model_options` 支持契约已声明的 `slug_filter` 并与 `tui_gateway/methods_complete.py` 保持一致过滤逻辑。 | CXV-07：CN 桌面端接入外部 `hermes dashboard`（经 `SessionRelay` 转发到规范网关）时，带 `client_message_id` 的 `prompt.submit`、重连带 `since_seq`/`since_session_id`/`epoch` 的 `session.resume`、带 `slug_filter` 的 `model.options` 及省略 `execution_generation` 的 `session.interrupt`/`session.redirect` 均会被 `4001 invalid_params` / `stale_generation` 拒收。 | CN 专属字段适配（`client_message_id`、`since_seq`、`slug_filter`）仅本 fork 需要；`OldPromptWire` 补齐 `execution_generation` 值得提给上游。 |
| P-158 | `agent/turn_truncation.py`、`agent/turn_tool_round.py`、`agent/turn_final_response.py`、`tests/agent/test_truncated_continuation_tool_round.py`（新增） | 在 `run_tool_round` 中消费 `truncated_response_parts` 并重置 `length_continue_retries`（同时清除 `messages` 上已恢复片段/提示的 `_length_continuation_*` 标记）：向 UI 发出的 `message.interim` 携带当步拼接后的完整正文，同时保持落库工具调用行的 `content` 为当步自身续写片段，兼顾 prompt cache 前缀复用与刷新历史零重复；将 `absorb_continuation_fragments` / `clear_continuation_flags` 提取到 `agent/turn_truncation.py` 供工具轮与最终回复共用。 | TLN-04：流式/长度截断续写若伴随 `tool_calls` 进入 `turn_tool_round`，此前从未消费 `truncated_response_parts`，导致实时 `message.interim` 用后半截覆盖当步前半段，且前半段跨多个工具轮泄漏到最终回复的 `message.complete` 造成时间线乱序。 | 上游代码相同，值得提给上游。 |
| P-157 | `tools/terminal_hints.py`、`tools/terminal_tool_guards.py`、`tools/terminal_tool.py`、`tests/tools/test_terminal_hints.py` | 合并自 dev-fix（P-087/P-095/P-106）：补充常见构建/测试报错提示（Maven classworlds/MSYS、`-llr`、pytest 导入提示修正措辞、jest 未选中用例、Node 模块解析、exit 137），并在 `_pre_exec_block` 末尾增加确定性命令预检 `precheck_command`（拦下未引号的 `PYTHONPATH=a;b` 拼接与 Maven 已移除的 `-llr` / 拆开的 `-Dkey value`，按 shell 分段处理以免误杀复合命令或重定向）。只拒绝并提示改法，不改写命令、不绕过审批。 | 减少模型在确定会失败的命令行参数和构建报错上空耗多轮。 | 上游未合；上游实现同类功能后可删除。 |
| P-156 | `tools/tool_search_catalog.py`、`tests/tools/test_tool_search.py` | 合并自 dev-fix（P-076 部分）：`_tokenize` 增加中日韩连续字符两字切词（单字保留）和英文驼峰拆分。 | 1.0 原正则只认 `[A-Za-z0-9]+`，中文工具搜索切出来为空、全部 0 命中。 | 上游未支持 CJK 切词，可提给上游。 |
| P-155 | `terminal_backends/output_decode.py`（新增）、`terminal_backends/environment_output.py`、`terminal_backends/process_registry.py`、`tests/terminal_backends/test_output_decode.py`（新增） | 合并自 dev-fix（P-086）：Windows 子进程前台/后台/PTY 流式输出改为按行先严格 UTF-8、失败回落系统编码（`mbcs`/GBK）、最后 replace；保留跨 4096 字节切块和 EOF 截断 UTF-8 契约。POSIX 仍直连增量 UTF-8 解码器，行为字节级不变。 | 中文 Windows 下 `cmd.exe`/`java.exe` 等原生输出为 CP936/GBK，硬解 UTF-8 全成 `U+FFFD` 乱码，模型看不到真实报错。 | 上游代码相同，可提给上游。 |
| P-154 | `terminal_backends/local_secret_handoff.py`、`tests/terminal_backends/test_secret_restore_pipe.py`（新增） | 把会话里的密钥变量交给下一条前台命令的那根管道，一律由写线程写入；没有内容时直接关闭。以前不超过 4096 字节的内容在当前线程写，这时读取它的 shell 还没启动。 | macOS 管道内存紧张时，新管道只有 512 字节，这次写入会阻塞，终端命令永久卡住（启动阶段没有超时）。用真实内核跑长任务时发现。 | 上游代码相同，可以提给上游；上游不再在当前线程写入后删除 |
| P-153 | `hermes_state_turns.py`、`tui_gateway/session_history.py`、`tui_gateway/methods_session.py`、`hermes_cli/web_routers/sessions.py`、`tests/test_open_turn_identity_p153.py`（新增） | 读历史（`GET /api/sessions/{id}/messages` 和 `session.history`）时，正在跑的回合写下的行也带 `turn_id`、`message_id`、`client_message_id`，另加 `turn_open: true`。编号和回合结束时写进库的完全一样（同一个函数算）。只在读取时补，不写库、不改表；没有回合在跑时返回内容不变。排在这一回合后面、已先落库的消息不再标成这一回合。 | P-100 要等回合结束才给行打标签。回合中途刷新历史拿到的半截没有编号，桌面端只能按文字、工具名和时间去猜它是哪条实时回复，猜错就把同一条回复画两遍或排错位置。 | 只有本仓库需要（跟随 P-100）。 |
| P-152 | `hermes_cli/config_defaults.py`、`tools/deferral.py`、`agent/tool_executor.py`、`tests/tools/test_manage_connections_deferred.py`（新增）、`tests/fixtures/prompt_surface/`（重新生成） | `manage_connections` 重新放进 `tools.tool_search.defer` 默认名单（Enzo，2026-12-23）。`agent_tool_drops` 从某个 Agent 拿走的工具（旁支 Agent 和 `manage_connections`）经 `tool_call` 调用时同样拒绝，因为延迟的工具本来就不在被剔除的 `agent.tools` 里。 | 多数对话用不到它，却要在每次请求里多占约 0.9K token。 | 上游在 853ee49d6f5 延迟过它，又在 322b7d71e58 改回一开始就加载，好让第一次装 MCP 不用先搜索。现在目录里那一行写明了能装 MCP。用户自己写了 `defer` 名单的，仍以用户的为准。 |
| P-151 | `agent/context_inventory.py`（新增）、`agent/context_breakdown.py`、`agent/context_compressor.py`、`agent/conversation_compression.py`、`tui_gateway/methods_session.py`、`tui_gateway/session_compression.py`、`tui_gateway/contracts/sessions.py`、`tui_gateway/ws.py`、`gateway/session_tui_reads.py`、`gateway/session_tui_ops.py`、`gateway/session_mutation_compress.py`、`hermes_cli/web_routers/config_env.py`、`hermes_cli/web_server_profiles.py`、`tests/agent/test_context_inventory.py`（新增）、`tests/agent/test_compaction_refusal_counters.py`（新增）、`tests/hermes_cli/test_compression_threshold_live_sync.py`（新增）、`tests/gateway/test_tui_context_breakdown_scope.py` | 新增只读接口 `session.context_inventory`：列出上下文里的每个技能、工具集、MCP 服务、记忆和项目说明文件及估算大小，旁边列出用到才加载的工具和自动压缩的触发点；带 `item` 时返回这一项实际放入的原文，凭据已遮住。内容从会话真正发送的提示词里切出来，发第一条消息之前就能用（Agent 还在构建时返回 `building`），没有 Agent 持有的会话也能读。`session.context_breakdown` 和 `/context all` 重新能找到技能目录：它挪到易变层以后一直被算进系统提示词。后续修复：`PUT /api/config` 与 `session.context_inventory` 会按所属 profile 隔离地将最新 `compression.threshold` 同步到空闲存活 agent，不破坏 prompt cache（CXV-08）；反膨胀护栏等未提交拒收/回滚路径会同步回滚 `compression_count` 与 `last_compacted_at`，确保上下文明细与 `prompt_cache_clock` 只反映真正提交的压缩（CXV-03）。 | 桌面端原来只能显示一个总数，用户看不到是什么占了上下文，也没法关掉。 | 占用统计、阈值热同步与压缩计数回滚的修复值得提给上游；新接口可以一并提供。 |
| P-150 | `hermes_cli/bundled_skills_switch.py`（新增）、`hermes_cli/web_routers/skills.py`、`hermes_cli/web_models.py`、`hermes_cli/config_defaults.py`、`tools/skills_sync.py`、`tests/hermes_cli/test_bundled_skills_switch.py`（新增） | `GET/PUT /api/skills/bundled` 写一次配置就能开关全部内置技能（或某个分类里的那些），并能恢复之前的选择。读取方仍然只看 `skills.disabled`；`skills.bundled_off_restore` 记着总开关已关，之后同步新增的内置技能也会默认关闭。必需的技能和用户自己的技能不受影响。 | 桌面端原来要一个技能发一次请求，升级带来的内置技能又会自己打开。 | 值得提给上游。 |
| P-149 | `hermes_cli/plugin_catalog.py`、`hermes_cli/plugins_cmd_catalog.py`、`hermes_cli/web_server_dashboard.py`、`hermes_cli/plugins_cmd_install.py`、`hermes_cli/plugins_cmd_inspect.py`、`hermes_cli/desktop_plugin_install.py`、`tools/connectors/catalog.py`、`tui_gateway/methods_tools.py`、`tui_gateway/methods_plugin_catalog.py`、`tests/hermes_cli/test_plugin_catalog.py` | 在线插件目录改在单独线程里下载，同一份缓存同一时间只下载一次，总时长最多 180 秒；调用方从下载开始算起最多等 10 秒，之后先用旧缓存或内置目录，下载继续在后台完成。插件列表类页面（插件中心、已安装列表、引导推荐）用 `browse_catalog()`，完全不等网络。安装和更新会等到下载有结果：没下完（超过总时长或中途断开）就拒绝并说明，不当成“不在目录”或“没下架”；网站连不上时仍按已有缓存和内置目录处理。下载失败不覆盖已有缓存。 | 原来只有单次读取的 5 秒超时，慢网一直有零星数据就不会超时，首次打开插件列表实测等了 127 秒。 | 建议上游。 |
| P-148 | `hermes_cli/kanban_host_stop.py`（新增）、`hermes_cli/kanban_db_dispatch.py`、`hermes_cli/kanban_worker_client.py`、`gateway/run_shutdown.py`、`gateway/run_bootstrap.py`、`tests/hermes_cli/test_kanban_host_stop.py`（新增） | 网关正常关停时，给它接手的在途运行写一条 `host_stopped` 事件；执行进程收到 SIGTERM 时也写。清理死掉的执行进程时看到本次运行有这条事件，就把卡放回队列（运行结果记 `reclaimed`），不计失败，也不参与“三张同时崩溃”的判定。运行自己已写下结果时以结果为准；只有一种例外：在这条事件之后写下的“被打断”（退出码 130）就是这次停止造成的，同样不计失败。同一张卡连续被停 10 次就阻塞并写明原因；运行以别的方式结束、桌面端退出前重新入队、手动解除阻塞或改派都会重新计数。崩溃、内存不足、SIGKILL、`taskkill /F` 写不出事件，照常计失败。 | 退出桌面端两次就会阻塞同一张卡；一次退出时有三张卡在跑，会全部阻塞，都要手动解除。 | 建议上游。 |
| P-147 | `hermes_cli/kanban_worker_client.py`、`hermes_cli/gateway_client.py`、`hermes_cli/kanban_worker_env.py`、`gateway/run_idle_exit.py`、`tests/hermes_cli/test_kanban_worker_socket_recovery.py`、`tests/hermes_cli/test_kanban_worker_env.py`、`tests/gateway/test_unmanaged_idle_exit_restart_pending.py` | 看板执行进程交过任务后，重连只找正在运行的网关（`connect_gateway(start=False)`），不再自己启动；180 秒内没有网关就退出。派给命名档案的执行进程保留 `HERMES_DESKTOP_MANAGED`。带这个标记、又是用 `--idle-exit` 启动的网关也会空闲退出。 | 桌面端退出并停掉网关后，留下的执行进程会在一两秒后又拉起一个完整网关，IM 机器人和定时任务随之在后台继续跑；没有标记时桌面端也认不出它。 | 标记部分是 fork 专有；重连部分建议上游。 |
| P-146 | `hermes_cli/kanban_db_boards.py`、`hermes_cli/kanban_db.py`、`hermes_cli/kanban_boards.py`、`plugins/kanban/dashboard/plugin_api.py`、`tests/hermes_cli/test_kanban_remove_board_in_use.py`（新增）、`tests/plugins/test_kanban_dashboard_remove_board.py`（新增） | 归档或删除看板时，文件夹被占用就重试约 2 秒；仍失败抛 `BoardBusyError`，接口回 409 并说明原因，看板和“当前看板”指针都不变。彻底删除改为先改名移走再删文件。删除期间，这个看板的事件流先放开自己的数据库连接。已归档看板的事件流握手直接拒绝。 | Windows 上文件夹里有文件开着就不能改名；页面正开着要删的看板，它的事件流一直连着数据库，所以每次都失败，接口只回 500，“当前看板”却已改掉。原来的彻底删除还会删到一半才失败。 | 建议上游。 |
| P-145 | `persistence/sqlite/gateway/hosted_rooms.py`、`tui_gateway/hosted_room_driver.py`、`tests/gateway/test_hosted_room_authority_history.py` | WA-19 导入绝不自动重跑独立后端已经开始的回合：复制过来的 `running`、`indeterminate` 任务在认领的同一个事务里改成搁置（`reason` 为 `handoff_interrupted`，可重试），群里马上显示“结果不确定”，后面的消息照常回答，只有用户点“重试”才再跑；`stopping` 的改成已取消；`queued` 的（还没交给成员）照常跑。独立后端的驱动续租时发现群已归别的权威，就中断自己正在跑的成员回合。 | 网关看不到独立进程的运行，会把群挡到恢复期限（约 60 秒）再搁置。自动重跑会把工具的副作用（发消息、改文件）再做一遍：封住源头只挡住旧回复写回，没有中断旧回合。 | 仅本 fork（WA-19 导入是 fork 专有）。 |
| P-144 | `tui_gateway/hosted_room_service.py`、`tests/gateway/test_hosted_room_authority_history.py` | `prepare_room` 遇到确定性的 `DiscussionValidationError` 时，只把这条讨论结束掉（`room.activity` settled，`reason_code` 为 `history_unreadable`），下一次快照接着排后面的讨论；群本身或成员名单出错仍然按准备失败处理（卡片）。 | 一条排不出回合的讨论会把整个群后面的消息都挡住。 | 值得报上游。 |
| P-143 | `tui_gateway/hosted_room_driver.py`、`tests/tui_gateway/test_hosted_room_driver_runtime_draining.py` | 还没提交、因为 `runtime_draining` 被拒的回合（网关刚起来，成员的 profile 还在热启动）放回队列，按路由退避重试（`requeue_not_admitted_task` 加 `_defer_unavailable_route`），和已证明没被接收的提交一样；从第一次被拒算起最多等 `PROFILE_START_WAIT_SECONDS`（120 秒），到了按 `runtime_draining` 失败。提交前的其他拒绝仍然算失败。 | 网关起来后几秒内发给成员的第一条消息会直接失败，报 `runtime_draining`。 | 值得报上游。 |
| P-142 | `gateway/hosted_room_discussion.py`、`persistence/sqlite/gateway/hosted_room_policy.py`、`tests/gateway/test_hosted_room_authority_history.py` | 策略重放遇到群以前的权威写下的事件，按写它的权威校验，不再整条拒绝：`_writing_authority` 接受 `authority_epoch` 比群现在旧的事件，按那个 epoch 和策略加载时从群的权威移交记录里查到的网关校验（`_with_historical_authority`，用 `read_history_locked`；查不到移交记录时用现在的网关）。比群现在新的 epoch 仍然拒绝；新写的事件仍用现在的 epoch。 | WA-19 导入（独立后端交给网关）或 RoomLink 交接会把群的 epoch 加大，但不改写日志。接管前开始的话题，之后再发的每条消息都报 `message.member authority epoch does not match the room`；策略快照只取最早一条没结束的讨论，所以整个群都不再回答，直到用户手动停止（Desktop 1.0.4-qa.1，Windows）。 | 值得报上游（upstream/main 有同样的检查）。 |
| P-141 | `locales/zh.yaml`（`gateway.pairing.code_reply`） | 中文配对提示改为请陌生人把配对码发给机器人的主人，由主人在 Hermes 桌面端允许；终端命令留作后备。对所有渠道生效。 | 桌面用户不用终端。必须和带批准入口的 Desktop 一起发布。 | 仅 CN |
| P-140 | `cn_plugin_mirror/patches/dingtalk/0002-access-connection-state-and-errors.patch`（新增，带新文件 `stream.py`）、镜像里的钉钉文件、`tests/cn_plugin_mirror/test_dingtalk_cn.py`（新增） | 授权：`DINGTALK_ALLOWED_USERS` 里填 staffId，网关也认（`allowlist_user_id_alias`）；有白名单时用 `DINGTALK_DM_POLICY=pairing` 仍允许其他人申请；扫码接入自动放行扫码的人；陌生人看不到“思考中”，其附件也不下载。连接：插件自己管理 Stream 连接，`connect()` 等到真正连上才返回；凭证被拒是带原因的致命错误（首次连接时立即停，之后连续被拒 5 次才停）；连稳 60 秒才清零重连等待；断线显示 `retrying`；钉钉例行回收连接后立即重连；系统只有 SOCKS 代理时也能连上（冻结运行时没有 `python-socks`）。发送：临时回复地址返回 HTTP 200 加 `errcode` 算失败，并改走机器人接口；被限流的收件人不算送达；附件下载失败的日志不带签名地址；每张没发出去的图片都会告诉用户；代理失效时换新的 HTTP 客户端重试一次（思路来自 taoxu0903 的 hermes-labs-plugins#166）。接收：引用的内容写入回复字段，视频不再丢失。`DINGTALK_REACTIONS=false` 可关闭表情反馈。 | 以前只填扫码人的 staffId 时，机器人显示“思考中”后不回复；凭证错误或启动后 10–18 秒的空窗里仍显示“已连接”。 | 可分块提给上游；与 #166 有重叠。 |
| P-139 | `cn_plugin_mirror/patches/dingtalk/0001-media-and-proactive-push.patch`（新增）、镜像里的钉钉文件 | 收入 youngDoo 的 hermes-labs-plugins#153（固定提交 `c5c9cb80fdd6bd11086e83a537c1cf4fb5f96451`，测试不进镜像，README 里的示例员工号换成占位符）：图片、文件、MP4 以钉钉原生消息发出；没有有效的临时回复地址时，文字、附件和定时任务也能通过机器人接口发到私聊或群。 | 固定版本里图片会静默丢失、文件发不了；临时回复地址过期或网关重启后什么都发不出去。 | 上游 PR 未合并；插件目录的固定提交包含它之后删除本补丁。 |
| P-138 | `persistence/sqlite/admin/_reconcile.py`、`tests/hermes_cli/test_browse_schema_drift.py` | 浏览时补表的时间预算（`_Budget`，3 秒）改为在写入持久性设置（durability barriers）之前就开始计时，这一步和 `BEGIN IMMEDIATE` 都放进受保护的代码块，慢盘在这里耗掉的时间也算进预算，超时就回滚并按“太慢”处理。带 `interrupted` 的 `OperationalError` 即使预算标记还没置上也算超时；`reconcile_drift_for_browse` 遇到漏出来的 `interrupted` / `locked` / `busy` 一律回“太慢、什么都没改、请运行 `hermes sessions repair`”；ROLLBACK 之前先清掉进度回调。移植自 dev-fix `34b3c92c800`（#262，dev-fix 未编号），连同 `d0cc94523ed` 里 `_apply_additive_schema` 的那一段：1.0 线没有这段，没有它预算管不到前面的设置步骤。 | #262：慢盘上设置步骤不受预算约束，`BEGIN IMMEDIATE` 在受保护代码块外被打断，浏览持有 `gateway.lock` 超过网关启动的 5 秒等待，并返回笼统的“schema 不可用或已损坏” 503。1.0 线每次 macOS CI 都挂 `test_slow_browse_reconcile_gives_up_inside_its_budget_and_boot_waits_it_out[ddl]`（cn.3、cn.4 都豁免过）。 | 建议上游（v1.0.7 仍是旧顺序）。 |
| P-137 | `tui_gateway/contracts/liveness.py`、`tui_gateway/connection_capabilities.py`、`tui_gateway/ws.py`、`tui_gateway/session_transports.py`、`tui_gateway/agent_callbacks.py`、`tools/connectors/run.py`、`tools/connectors/managed.py`、`apps/shared/src/gateway-contract.*` （重新生成）、`tests/tui_gateway/test_cn_connection_cards.py` （新增） | `client.capabilities` 新增可选键 `connection_cards`（应答里同名字段表示后端认这个键）。TUI 网关的 `connection_callback` 带 `renderable()`：挂着 WebSocket 客户端但都没声明 `connection_cards`，或会话的 WebSocket 客户端已断开时为假。`open_and_drive` 在打开 op、执行准备阶段之前检查，`run_managed_action` 在建任何 Portal 客户端之前检查，所以普通 MCP 的 install/enable/disable/remove/authorize、托管连接器的 connect/reconnect/display（登录了 Nous Portal 的用户也算）和 `manage_catalog install` 都立即返回中文错误，写明没有做任何改动、这是有意的限制、不要改用终端、`hermes` 命令或 `config.yaml` 代办，并请用户去设置里自己操作：不开 op、不建访客身份、不启动 OAuth、不改配置。status、rename、search 不变。stdio TUI、计算主机中继和会话权威路径（CLI、`gateway/local_desktop_ui.py`，回调是不带 `renderable` 的普通函数）照旧画卡片。 | QA F-18（及 F-16）：Hermes CN 桌面端从不渲染 `connection.request`，用户停用某个 MCP 服务后再让 agent 调它，`manage_connections(enable)` 会把回合卡到 op 的 600 秒截止（qa.3 / qa.2 上分别 267 秒、390 秒，都是重启 App 才断）；#273 的看门狗不为它暂停，但也不会提前截断。 | 仅 fork；桌面端实现卡片后声明 `connection_cards` 即可。 |
| P-136 | `hermes_cli/model_switch_providers.py`、`hermes_cli/models_catalog_static.py`、`plugins/model-providers/zai/__init__.py`、`agent/models_dev_snapshot.json`、`tests/hermes_cli/test_glm_catalog_merge_and_offline_fallback.py`（新增） | 端点行（`providers:` 条目，或带显式 `models:` 的 `custom_providers` 条目）改为：先列 `/models` 探测到的模型，再补上声明了但探测结果里没有的；探测成功后写回配置的也是这个并集。`zai` 的 `fallback_models` 和静态 `zai` 行对齐（首位 glm-5.4，P-086），去掉已退役的 `glm-4-9b`；静态行和内置 models.dev 快照补上 dev-fix 加的 GLM 型号（glm-5.3-flashx 等；快照条目照抄，已有条目不动）。移植自 dev-fix `2bc898d8174`（#193；dev-fix P-067 第一义）。 | #193：Desktop 的 GLM Coding Plan 预设一探测成功，端点没列出的声明模型就全部消失；离线兜底列表还停在 glm-5.2。 | 并集规则建议上游；型号列表属于数据。 |
| P-135 | `cn_plugin_mirror/patches/weixin/0001-upload-url-context-token.patch`（新增）、镜像里的微信 `adapter.py`、`tests/cn_plugin_mirror/test_weixin_cn.py` | 微信 `getUploadUrl` 请求带上会话的 `context_token`，和 `sendMessage` 一样（取 token 挪到上传之前）。移植自 dev-fix `34b3c92c800`（#130，dev-fix 未编号）。 | 不带的话 iLink 可能对 `getUploadUrl` 回 `ret -2`，Agent 发的图片或文件发不出去。#130 关闭时没有修；镜像钉的 weixin 2.0.2 也没有。 | 属于插件仓库（`hermes-official-plugins` 的 weixin）。 |
| P-134 | `gateway/adapter_cancel.py`（新增）、`gateway/run_adapters.py`、`cn_plugin_mirror/patches/feishu/0003-release-in-finally-on-disconnect.patch`（新增）、镜像里的飞书 `adapter.py`、`tests/gateway/test_bounded_adapter_teardown_cancelled.py`（新增）、`tests/cn_plugin_mirror/test_feishu_cn.py` | 适配器的 `cancel_background_tasks()` 或 `disconnect()` 自己抛出的 `CancelledError` 在 `_bounded_adapter_teardown` 里截住（记一条警告，后面的步骤照常执行）；停止任务本身被取消时照旧往外抛。飞书 `disconnect()` 在 `finally` 里释放 SDK 线程池、应用锁并保存已见消息 ID。移植自 dev-fix `34b3c92c800`（#266，dev-fix 未编号）。 | cn.2 上复现（macOS 2/2）：飞书凭据错误时，这个异常逃出了清理流程，停止或重启网关要等 60 秒看门狗。适配器为什么抛 `CancelledError` 还没查清，这里先兜住。 | 网关部分建议上游（v1.0.7 同样没有）；飞书部分属于插件仓库。 |
| P-133 | `tools/computer_use/cua_backend_daemon.py`、`tests/computer_use/test_cua_daemon_hide_console.py`（新增） | 内嵌的 cua-driver 守护进程启动时带 `creationflags=windows_hide_flags()`，和同目录其他启动点一致。移植自 dev-fix `34b3c92c800`（#254，dev-fix 未编号）。 | Windows 上每次用 computer use 都会留下一个黑色控制台窗口。 | 建议上游（v1.0.7 仍没有）。 |
| P-132 | `agent/agent_runtime_helpers_dead_connections.py`、`tests/agent/test_dead_connection_cleanup.py` | 死连接探测用 `MSG_PEEK`，平台有 `MSG_DONTWAIT` 时才加上；探测时 socket 本来就设成了非阻塞。移植自 dev-fix `598966c768e`（dev-fix 未编号）。 | Windows 没有 `socket.MSG_DONTWAIT`：探测抛 `AttributeError`，被调用方吞掉，Windows 上连接池里断掉的连接从来清不掉，下一次请求可能拿到它。 | 建议上游（上游代码，v1.0.3 同一行）。 |
| P-131 | `terminal_backends/process_registry.py`、`terminal_backends/process_registry_windows_shell.py`（新增；`_windows_powershell_bg_argv` 也移到这里）、`tests/terminal_backends/test_process_registry_git_bash_bg.py`（新增）、`tests/terminal_backends/test_process_registry_windows_live.py` | Windows 上后台 shell 是 Git Bash 时，`ProcessRegistry.spawn_local` 对命令做和前台 `LocalEnvironment._wrap_command`（P-052）一样的改写：先 `bash_fix`，再清空 `MSYSTEM`。顺序和前台一致，排在复合后台命令改写之后。PowerShell 后台命令不变。移植自 dev-fix `468dee0f4a1`（dev-fix 未编号）。 | 后台命令自己拼 `bash -lic`，没走这道改写：`background=true` 跑 `echo x > C:\Users\me\out`，会写出一个名叫 `C:Usersmeout` 的文件，还报告成功。 | 只有本仓库需要（`bash_fix` 是本仓库代码，P-052）。 |
| P-130 | `tools/skill_lock.py`、`tests/tools/test_skill_lock.py` | Windows 上「锁定技能」的检查先统一大小写（`os.path.normcase`）再比较路径；给 shell 命令分词、匹配 `python -c` 内容之前，先把盘符绝对路径和 UNC 路径里的反斜杠换成 `/`。POSIX 不变。移植自 dev-fix `468dee0f4a1`（dev-fix 未编号）。 | 盘符大小写两种都会出现（shell 里是 `c:\...`，`realpath` 给的是 `C:\...`），POSIX 的 `shlex` 又会吃掉反斜杠，所以在 Windows 上换个写法就能改被锁的技能。 | 建议上游（upstream/main 同样有这个缺口）。 |
| P-129 | `agent/prompt_builder.py`、`tests/agent/test_cn_prompt_builder_windows_shell.py` | Windows 上 `terminal.shell: auto`（Desktop 不写这个配置，所以 Desktop 用户全是这种情况）时，系统提示里的 shell 提示改用 `terminal_backends.local._usable_git_bash()` 探测 Git Bash，和 `_resolve_shell()` 给终端选 shell 用的是同一个函数，提示和实际运行的 shell 一致。测试把桩打在真实探测函数下面的 `pm.shell.bash`，并按 Git Bash / pwsh / PowerShell 5.1 三种情况和 `_resolve_shell()` 对照。 | 原来调的是 `_find_bash(raise_if_missing=False)`，但 v0.23.6（12-07 合入）起 `_find_bash()` 不收参数；抛出的 TypeError 被吞掉，于是终端实际跑 Git Bash，提示却让模型用 PowerShell。旧测试用 `lambda **kw` 打桩 `_find_bash`，掩盖了签名不一致。0.9.7（cn.27）是对的，所以 1.0.3 对装了 Git for Windows 的用户是回退。 | 仅 CN（shell 提示链是 P-016/P-058）。 |
| P-128 | `hermes_cli/config_defaults.py`、`hermes_cli/anon_auth.py`、`tests/conftest.py`、`tests/hermes_cli/test_cn_nous_guest_default.py`（新增）、上游免费层测试（整文件 `pytestmark`，或单个测试带 fixture） | `nous.guest` 默认改成 `false`；`guest_allowed()` 只在配置里明写 `nous.guest: true` 时为真（没写、`nous` 段不是字典、配置读不出来，都算关）。关掉后不会再建 Nous 访客身份：没有托管连接器的访客、没有欢迎试用（`nous/welcome`）、没有免费层提示，模型列表里也没有“Nous · free tier”；已有的访客身份会被忽略。登录 Nous Portal 的用户不受影响，`tools.connectors.enabled` 也没动。`manage_connections` 仍在工具列表里，因为它还管普通 MCP；托管部分直接回答“不可用”。上游的免费层测试用 `cn_nous_guest_on` fixture 重新打开。 | QA F-16：没有 Nous 身份的用户让 agent 打开网页，`tool_search` 叫模型去调 `manage_connections`，内核于是在 Nous Portal 上建访客身份，再等一张 CN Desktop 不处理的连接卡片，最长 600 秒，回合一直挂着。CN 用户没有 Nous 账号，CN Desktop 也没有免费层的界面。 | 仅 CN；上游保持免费层开启。 |
| P-127 | `hermes_cli/cn_bundled_only.py`、`pm/client.py`、`pm/install.py`、`pm/cli.py`、`browser/launcher.py`、`hermes_cli/browser_runtime.py`、`tests/hermes_cli/test_cn_frozen_chromium.py`（新增） | 冻结包自己在进程内安装 Chromium，走 PM worker 用的同一套安装代码（锁定的 sha256、P-126 的镜像顺序）。名单（`FROZEN_INSTALLABLE`）里只有 `chromium`，其他 PM 包仍按 P-122 拒绝。冻结包里 `HERMES_DISABLE_LAZY_INSTALLS`（Desktop 给 dashboard 设的）不再挡这次首次使用时的下载；`security.allow_lazy_installs: false` 仍然能关掉，配置读不出来时拒绝。`hermes pm install chromium` 在进程内执行，其他 `hermes pm` 命令直接给 P-122 的中文拒绝（rc 1），不再转到 PM 运行时重跑。缺 Chromium 时的提示改成中文。源码安装不变。 | P-122 拒绝了 worker，所有 Desktop 版本里浏览器工具都装不上 Chromium，P-126 的镜像也用不上。提示里让用户运行的 `hermes pm install chromium` 会先装一个 uv + Python 运行时，再因为冻结包里没有 `pm/launch.py` 而失败。Desktop 设的那个变量是用来挡 pip 式依赖安装的，冻结包本来就不做这类安装。 | 仅本仓库（承接 P-122、P-126）。 |
| P-126 | `pm/artifact_mirror.py`、`pm/downloader.py`、`tests/pm/test_cn_chromium_mirror.py` | Chromium 首次下载（lockfile 锁定在 `cdn.playwright.dev/builds/cft/` 的 Chrome for Testing 压缩包）先走 `cdn.npmmirror.com/binaries/chrome-for-testing/`，失败再用 lockfile 原地址，最后用按内容寻址的副本。每个来源都按同一个锁定的 sha256 校验；镜像返回的内容不对时回落到下一个来源，不直接失败（其他来源校验不符仍然失败）。`HERMES_CHROMIUM_MIRROR` 可指定别的 https 镜像根，设为 `off` 关闭。 | cdn.playwright.dev 在国内慢或连不上，浏览器工具首次使用就失败（Enzo，2026-12-13）。宿主机实测：pm worker 从 npmmirror 下载，哈希一致，浏览器能启动。 | fork 专有。 |
| P-124 | `hermes_cli/gateway_supervised_restart.py`、`tests/hermes_cli/test_gateway_launch_supervisor.py` | 重启由 Desktop 拉起的网关时，和手动启动的一样处理：停掉旧的，由重启命令自己运行新的。网关命令行带 `--external-supervisor` 时仍算外部管理器。空闲退出、数据清理和升级清单照旧读取 `desktop`。 | 以前除 `manual` 外都当成会自动拉起网关的管理器。CN Desktop 设置了 `HERMES_DESKTOP_MANAGED`，但不会拉起网关，所以网关运行中再重启必定失败：macOS 上旧网关退出后没有新的，Windows 没有 SIGUSR1，旧网关一直在跑。 | 官方保留旧规则并有测试，但官方代码里没有任何地方设置 `HERMES_DESKTOP_MANAGED`，遇不到这个问题。 |
| P-123 | `hermes_cli/web_server.py`、`tests/hermes_cli/test_spawn_gateway_restart_cooldown.py` | 上一次重启网关失败退出后，10 秒内再点会真正重试，不再合并到上一次。 | 以前 10 秒内第二次点击直接返回上一次的失败和旧提示，什么都没启动（Windows 真机测到）。成功的和还在进行的重启照旧合并。 | 官方 v0.23.6 也有。 |
| P-122 | `hermes_cli/cn_bundled_only.py`、`tests/hermes_cli/test_cn_bundled_only.py`（新增）、`hermes_cli/{plugins_cmd_install,plugins_cmd_update,plugins_cmd_update_all,plugins_cmd_inspect,plugin_packs,desktop_plugin_install,catalog_platform_listing}.py`、`pm/client.py`、`scripts/smoke_runtime_bundled_plugins.py` | 冻结运行时里，所有安装和更新插件的入口（命令行、插件包、Dashboard、TUI、渠道页、安装对话框）立刻用中文回答：当前版本只支持预装插件，或这个插件已经预装。启用、停用插件改为在本进程写 config.yaml（`plugins_admission.py`），需要额外依赖的插件会被拒绝；其他需要 PM 工作进程的请求直接用中文拒绝，不再启动进程。源码安装不变。 | PM 靠一个需要解释器的工作进程发布插件。以前会先下载插件、装一遍依赖、留下约 110 MB，最后报 `pm: worker exited without a result`；连启用、停用预装插件也一样失败。冻结运行时能装插件后去掉。 | 仅 fork 需要（冻结运行时）。 |
| P-121 | `hermes_cli/plugins_loader.py`、`hermes_cli/config_defaults.py`、`hermes_cli/web_server_config.py`、`hermes_cli/web_routers/messaging.py`、`cn_plugin_mirror/patches/feishu/0002-import-qrcode-when-drawing.patch`（新增）、镜像里飞书的 `adapter.py`、`scripts/smoke_runtime_bundled_plugins.py` | `plugins.load_timeout_seconds` 保持默认值 10 时，内置插件的加载上限是 60 秒；用户改过的值仍对所有插件生效。飞书画二维码时才导入 `qrcode`（和 PIL）。`GET /api/messaging/platforms` 先加载各平台，再拿进程级的 profile 锁；放锁之后才下载插件目录。 | 安装后第一次启动，macOS 或 Windows Defender 会逐个检查刚加载的原生库，公共库的耗时都算在第一个用到的平台上：macOS 上飞书要 10–15 秒，Windows 上钉钉最长 18 秒，超时后被放弃，到下次启动才出现；`/api/config` 也排在平台列表后面等 20 多秒。 | 提前导入 `qrcode` 的问题在 NousResearch/hermes-official-plugins；其余仅 fork 需要。 |
| P-120 | `gateway/status.py`、`tests/gateway/test_gateway_conflict.py` | 没有状态文件时，`set_gateway_conflict(None)` 什么都不写。 | 以前会新建一份带 `hermes gateway restart` 进程自己 PID 的记录，随后同一进程启动网关，又因为“已有网关在运行”（其实是自己）而拒绝启动。CN Desktop 在全新目录上第一次重启网关必定失败。 | 仅 fork 需要（冲突标记是我们加的）。 |
| P-119 | `hermes_cli/_frozen_main.py`、`hermes_cli/_frozen_entry.py`、`hermes_cli/_frozen_snippet.py`、`scripts/smoke_runtime_no_respawn.py`、`tests/hermes_cli/test_cn_frozen_entry.py`（新增）、`hermes_cli/{main,_launchers,default_plugins,doctor_platform,git_commit_graph,local_runtime/devices}.py`、`hermes_constants_scratch_detach.py`、`bots/{dm_delivery,dm_coordination,relay}.py`、`agent/shell_hooks.py`、`tools/{file_operations,browser_use_cli}.py`、`.github/workflows/release-runtime.yml` | PyInstaller 冻结的入口由 `main.py` 换成 `_frozen_main.py`，在任何启动步骤之前先看参数：名单内的 Hermes 工作模块和两个 TUI 辅助脚本照常运行，其他 `-I` / `-c` / `-m` / 脚本形式的命令行一律报错，退出码 2。原来用 `-c` 或脚本路径启动的辅助进程，在冻结包里改成 `-m <模块>`；默认插件安装、commit-graph 刷新和 dashboard 导入探测直接跳过。TUI 的 Python 辅助脚本随包放在 `tui/dist/scripts`。冻结冒烟在各命令和 dashboard 都退出后的第 20 到 80 秒内，只要还看到本运行时的进程就失败。 | 冻结运行时里 `sys.executable` 就是 CLI 自己。v0.23 每次启动都用 `[sys.executable, "-I", "-c", ...]` 装默认插件，子进程于是又按 CLI 启动，先拉起下一个子进程，再在 argparse 里报错退出，没完没了（0.23.6-cn.1 第一份草稿，未发布）。上游新增辅助模块时，要加进 `WORKER_MODULES` 或测试里的拒绝名单。 | CN 打包 |
| P-118 | `persistence/sqlite/__init__.py`、`persistence/sqlite/{authority,gateway,housekeeping,workers}/__init__.py`（新增）、`scripts/smoke_runtime_core.py`（新增）、`.github/workflows/release-runtime.yml` | SQLite 后端改用 `pkgutil` 查找仓库模块，不再列磁盘上的 `.py`；四个没有 `__init__.py` 的目录各补一个。冻结冒烟检查所有自有模块都在包里，让一个会话走完写入、重开、搜索，并确认随包的 `locales/` 能取到译文。 | PyInstaller 会跳过没有 `__init__.py` 的目录，包里也没有源文件可列，冻结的 v0.23 运行时因此一个仓库都没注册，会话存不下来。上游两处都具备后可去掉后端改动。 |
| P-117 | `scripts/cn_bundle_plugins.py`、`scripts/cn_stage_ripgrep.py`、`scripts/smoke_runtime_bundled_plugins.py`（新增）、`hermes_cli/left_core_migration/{homes,migrate}.py`、`tools/file_operations_search.py`、`pyproject.toml`、`.github/workflows/release-runtime.yml` | 发布构建在 PyInstaller 之前，把 `cn_plugin_mirror/MIRROR.yaml` 里的插件全部拷进内置的 `plugins/platforms`、`plugins/memory`，并在拷贝里关掉平台插件的 `core_ships_*()` 自检（拷贝不提交进仓库）；同时把 PM 锁定的 ripgrep 放到 `_internal/ripgrep`。left-core 迁移把内置平台视为已有，但不记为已安装。冻结冒烟逐个加载 14 个插件（v1.0 加入 Google 之前是 13 个），出现任何 PM 请求即失败。 | v0.23 的 PM 通过 worker 安装插件，需要磁盘上的 `pm/worker.py` 和独立环境，冻结运行时两样都没有，装不了任何插件。Enzo 2026-12-09 选定预装方案，不带 ffmpeg。目录里的其他插件在冻结运行时里仍然装不了。Hindsight 随包但继续隐藏（D-0061）。 | CN 打包 |
| P-110 | `cn_plugin_mirror/`（新增）、`cn_plugin_mirror/MIRROR.yaml`、`hermes_cli/cn_plugin_mirror.py`、`hermes_cli/plugins_cmd_git.py`、`scripts/cn_vendor_plugins.py`、`.github/workflows/release-runtime.yml` | 官方 v0.23.6 把 IM 平台（飞书、钉钉、企业微信、微信、QQ 机器人、元宝、BlueBubbles、WhatsApp Cloud）移出内核，改成单独安装的插件。CN 版从固定版本的官方插件仓库把它们收进 `cn_plugin_mirror/`，并打进冻结运行时（`--collect-submodules bots/browser/providers`、`plugin-catalog` 数据）。`scripts/cn_vendor_plugins.py --check` 校验镜像与 `MIRROR.yaml` 一致。镜像里带着 P-015、P-038、P-040、P-055、P-075 的 CN 修复。 | 桌面用户没有 pip，中文社区依赖这些 IM 后端。Enzo 2026-12-06 定为随包内置。 | CN 打包 |
| P-084 | `hermes_cli/banner.py`、`hermes_cli/_startup_fast.py` | 打包版命令行引导用户到桌面「软件更新」或 CN-Core 发布页。 | 桌面 #583：源码检出的提交数缓存无法判断社区内核修订号。 | 社区内核 |
| ACP（#188） | `pyproject.toml`、`uv.lock`、`.github/workflows/release-runtime.yml` | 桌面内核随包提供锁定版本的 ACP SDK，并验证打包后的 ACP 入口。 |
| ACP（#188） | `pyproject.toml`、`uv.lock`、`.github/workflows/release-runtime.yml` | 桌面内核随包提供锁定版本的 ACP SDK，并验证打包后的 ACP 入口。Windows 已找到可用 Bash 时跳过 Git 探测，其余探测使用有超时清理的进程调用。浏览器工具在会话初始化时仅定位 npx，在使用时验证它。 |
| ~~P-066~~（v0.23.6 删除：官方已等价，`gateway/config.py` `current_secret_scope`） | `gateway/config.py`、`hermes_cli/web_server.py`、运行时发布/安装工作流与相关回归测试 | Dashboard 用请求内的凭据作用域读取刚保存的磁盘凭据，中文 IM 渠道尊重显式禁用；冻结包补齐认证/图像插件源码并在真实可执行文件内验证注册；安装测试从 CN 仓选择 Runtime 标签；手工候选构建可在签名前固定产物标签。 | 引导后状态滞后、凭据误启用已关闭渠道，以及仅检查包元数据遗漏按目录加载的插件代码。 | IM 修复可上游化；冻结打包和 CN 标签选择为 fork 专属。 |
| **P-060** | `scripts/sign_macos_runtime_payload.sh`、`scripts/macos-runtime.entitlements.plist`、runtime 发版回归测试 | 仅给 macOS PyInstaller 主程序签入最小的 `com.apple.security.cs.allow-unsigned-executable-memory` hardened-runtime 例外，并在签名后校验 entitlement 确实嵌入；内置 dylib/framework 会被签名，但不附加可执行内存权限。 | Python 3.14 的 `_ctypes`/系统 libffi 在 macOS 13 上分配闭包跳板时，若 hardened 主程序没有可执行内存权限会无限循环。因此 `runtime-v0.19.0-cn.7` 在 Desktop 安装阶段执行 `dashboard --help` 时超过 60 秒，而较新的 macOS CI runner 没有复现。 | 仅 CN runtime 发版打包链路；上游不发布这套签名 PyInstaller 产物。 |
| **P-059** | `hermes_cli/web_server.py`、`tests/hermes_cli/test_web_server.py` | 将已认证 `GET /api/media` 的 data URL 响应从图片扩展到常见视频（MP4、WebM、MOV、MKV、AVI、M4V、MPEG、OGV），视频使用独立 25 MiB 回退上限；新增支持单段 Range、最大 4 GiB 的 `GET /api/media/file` 流式接口。档案媒体根内路径继续直接信任；只有 Desktop-managed 后端收到本机请求时才可转发根外路径，且仍必须通过共享的网关媒体投递 denylist/strict-mode 策略。远程与 OAuth dashboard 仍严格限制在媒体根内。 | Desktop 回复可以引用用户桌面上的图片或视频 `MEDIA:<path>`，但 Core 过去拒绝所有视频扩展名和 Hermes 媒体根外路径；大视频若继续走 JSON/base64 + Tauri 字符串 IPC 还会放大内存且无法拖动进度，因此需要受控直流式传输。 | 通用远程媒体能力，适合上游化。 |
| **P-061** | `tools/terminal_tool.py`、`tools/process_registry.py`、`tools/environments/base.py`、`model_tools.py`、`tests/tools/test_terminal_process_llm_ergonomics.py`（新增）、`tests/tools/test_vercel_sandbox_environment.py`、`FORK_NOTES.md`、`FORK_NOTES.zh-CN.md` | **terminal + process 工具的 LLM 易用性改造**：(1) `process(action='wait')` 新增 `pattern=`（阻塞式正则等待，`status='matched'`、`wait_matched`）、`inactivity_timeout=`（输出静默后提前返回，pattern 设置时默认 120s）、`since_chars` 游标（只返回新输出）；(2) `read_log`/`wait`/`poll` 新增 `output_path=` 全量日志导出与 `output_total_chars`/`output_truncated` 元数据（后台 spill，对齐前台 spill 文件）；(3) `poll(offset=N)` 变为按行游标读取新输出；(4) **前台超时不再杀进程**：`terminal(promote_on_timeout=true)` 把存活进程收养进后台注册表（registry 新增 `prepare_adopt_local`/`adopt_local`，`BaseEnvironment._wait_for_process` 新增 `promote_callback`），不再 exit 124；(5) `terminal(wait_for_pattern=...)` 命中即返回、进程转为后台会话继续跑；(6) **交互模式 + 会话续接**：`terminal(mode='interactive')`/`interactive=true` 启动持久 shell/REPL（本地、PTY），`terminal(command=..., process_id=<session_id>)` 向该进程 stdin 发送命令并等待其*新*输出（会话续接）；(7) `mode=` 归一化（run/execute/foreground/background/interactive）+ process 工具按工具覆盖别名 `wait`→`block`；(8) 统一结果元数据——`elapsed_seconds`、`exit_code_meaning`、`hint`、`wait_matched`、`output_truncated`、`original_path`。 | terminal + process 工具本身存在对 LLM 后端不利的差距：没有阻塞式 pattern 等待（只有限速的推送式 `watch_patterns`）、`process wait` 没有静默提前返回（活着但不出声的进程会把 agent 阻塞满整个窗口）、前台超时直接杀掉长任务（exit 124）而不是交回 session_id、没有持久交互 shell/会话续接、没有统一结果元数据。这些都会让模型多花轮次重跑命令、盲轮询或丢失工作。 | 全部通用、与后端无关（promotion 先做本地后端），可上游；命名（mode/process_id）只是既有参数之上的糖。关联：P-049（rtk/后处理管线）、P-013（参数键修复）。 |
| **P-058** | `tools/environments/local.py`、`tools/terminal_tool.py`、`tools/process_registry.py`、`agent/prompt_builder.py`、`website/docs/user-guide/windows-native.md`、`website/docs/reference/environment-variables.md`、`website/i18n/zh-Hans/docusaurus-plugin-content-docs/current/user-guide/windows-native.md`、`website/i18n/zh-Hans/docusaurus-plugin-content-docs/current/reference/environment-variables.md`、README 系列、`tests/tools/test_shell_resolution.py`、`tests/tools/test_terminal_dynamic_description.py`、`tests/tools/test_process_registry.py`、`tests/tools/test_find_bash_optional_probe.py`（新增）、`tests/agent/test_prompt_builder.py`、`FORK_NOTES.md`、`FORK_NOTES.zh-CN.md` | **Windows 默认 shell 偏好：git-bash → PowerShell 7 → Windows PowerShell 5.1。** 当 `terminal.shell` 未设置（`auto`）时，`_resolve_shell()` 现在优先选用 **git-bash**（经既有 `_find_bash` 发现链——env 覆盖 → 托管便携 Git → 标准安装位置 → PATH——加 `_bash_starts()` 冒烟测试，确为可用安装），再回退 `pwsh` 7.x，最后 `powershell.exe` 5.1。显式 `shell: bash` / `shell: pwsh` / `shell: powershell` 照旧尊重。`_find_bash` 新增非抛错探测（`raise_if_missing=False` → `None`）；`_detect_shell_for_description` 镜像同一顺序（bash→pwsh→powershell；显式 bash 现在返回 `"bash"`，未知值按 auto 处理）；`process_registry` 的后台/PTY 拉起变为 shell 感知，新增 `_build_bash_background_script`（bash 用 `-lc`，PowerShell 保留 `-NoProfile`）；prompt_builder 的 auto shell 提示优先 git-bash 提示。 | P-050 把 Git Bash 恢复为 Windows 上*可选显式* shell，但默认仍是 PowerShell。装了 Git for Windows 的用户（很常见——装 git 就带 bash）即使机器上摆着一个完整可用的 POSIX shell，默认也拿到 PowerShell 语法提示和 PowerShell 后台包装脚本。有 git-bash 时默认启用，让 agent 零配置获得 POSIX 语法（`pwd -P`、`sed/awk/grep` 管道），而 PowerShell 7 / 5.1 仍是每台 Windows 10/11 的保底回退。 | Windows 默认是刻意分叉（上游 shell 故事见 P-016/P-019/P-050）；非抛错 `_find_bash` 探测与 shell 感知的后台拉起是通用改进，可上游。Desktop 预检（`apps/desktop/electron/main.ts`）留作后续，本次不做。 |
| **P-057** | `plugins/memory/__init__.py`、`agent/system_prompt.py`、`.github/workflows/release-runtime.yml`、聚焦测试 | 让内置记忆 provider 发现逻辑兼容 PyInstaller 的代码/数据分离布局：manifest 仍在磁盘，provider 代码则由冻结模块加载器提供。runtime 现在收集全部 `plugins.memory` 子模块，并用实际冻结二进制冒烟 OpenViking 与 Hindsight。Managed Desktop 的系统提示会钉住当前精确 `HERMES_HOME`，修正命名档案路径说明，并要求通过 managed CLI/API 验证记忆配置，而不是只探测外部服务。 | `runtime-v0.19.0-cn.6` 虽然带了 OpenViking/Hindsight manifest，却没有物理 `__init__.py`；原来的纯目录发现因此让 `/api/memory` 完全看不到 provider。受影响的 Desktop 会话随后检查了全局 `~/.hermes`，并把 OpenViking 服务健康误判成 managed 档案已经配置成功。 | 可导入模块发现与活动档案路径修正是通用修复；冻结打包闸门和 Managed Desktop 指引属于 CN 发版链路。 |
| ~~P-056~~（v0.23.6 删除：官方已等价，`web_routers/files.py:_decode_chat_image_upload` magic-byte check） | `hermes_cli/web_server.py`、`tui_gateway/server.py`、网关/API 聚焦测试 | 加固 Desktop 请求边界：会话记录分页参数不再接受负数，`prompt.submit` 拒绝非字符串文本，即使文件名伪装成图片也必须通过魔数校验，cron 工具返回的校验失败会转换为 JSON-RPC 错误。 | 畸形或伪造的 Desktop 请求过去可能绕过会话记录上限、以错误类型进入回合处理、把任意字节落盘成图片，或把失败的 cron 变更误报为成功。 | 通用网关/API 正确性修复，适合上游化。 |
| **P-055** | `agent/memory_provider.py`、`hermes_cli/web_server.py`、`tools/memory_tool.py`、`plugins/memory/openviking/__init__.py`、`plugins/memory/hindsight/__init__.py`、聚焦测试 | 新增可选只读运行状态 hook 与 `GET /api/memory/providers/{name}/status`；OpenViking/Hindsight 分别聚合健康、就绪、组件、模型、队列、记忆或 bank/runtime 指标，且不返回秘密。Provider 配置保存支持 `activate:false`，省略时仍保持原有“保存并启用”兼容行为。直接写入档案 `memory.openviking` 的 endpoint 也会参与连接解析与可用性判断。内置 `MEMORY.md` 配置继续默认 2200 字符，并统一发布和执行 1–8000 字符范围。 | Desktop managed runtime 使用隔离的 `HERMES_HOME`；旧记忆页只会激活、不会保存连接字段，导致 OpenViking 一直是 `needs_config`，两个后端也都无法在 Hermes 内监控；内置记忆编辑器也需要与 Core 共享同一套容量边界。 | 通用 provider 可观测与配置接口，待 UI 评审后适合上游。 |
| **P-054** | `model_tools.py`、`tools/environments/base.py`、`tools/environments/local.py`、`tools/environments/modal_utils.py`、`tools/terminal_tool.py`、`tui_gateway/cli_delegation.py`、`tui_gateway/server.py`、Claude Code/Codex 技能及聚焦测试 | 在 P-047 上补齐前台 terminal 委派：agent 调度层把 `tool_call_id` 透传到工具注册表，pipe 型环境再按该 id 提供失败开放的实时输出回调；gateway 将前后台 chunk 都以 ≤2 Hz 合并为 `delegation.cli.output`。普通文本输出归一化为脱敏 `raw` 进度事件；终态从 Claude/Codex JSON 汇总 model/session/workdir 与 Token，并兼容解析 Codex 人类可读头部和 `tokens used` 尾部。terminal 结果补充 shell 执行后的真实 cwd，动态 shell 表达式不再被错误展示为字面量 `$`，内置技能在前台也优先请求 stream-json/`--json`。 | 前台 Claude Code/Codex 过去只有 started/completed，Desktop 会静默转圈数分钟；completed 事件一旦丢失就永久显示运行中，而且旧 Codex 技能未加 `--json` 时目录与 Token 始终为空。 | 通用 terminal/gateway 可观测性可上游；事件名与分类器仍由 CN Desktop 驱动。关联 P-047。 |
| **P-053** | `scripts/update_thirdparty.py`、`tests/scripts/test_update_thirdparty.py` | 新增维护脚本，检查 **ripgrep** 与 **rtk** 的 GitHub 最新 release，自动同步 `scripts/install.sh`、`scripts/install.ps1`、`tools/rtk_provision.py`、`.github/workflows/tests.yml` 中**每一处**版本钉子（tests.yml 里 `test` 与 `e2e` 两个 job 各钉一次 ripgrep），并重新计算 ripgrep 在 CI 工作流里的 SHA256；支持 `--china-mirror` / `--mirror` / `HERMES_THIRDPARTY_MIRROR` 显式开启的国内镜像回退。 | Hermes-CN 把这些外部二进制版本钉在多种文件格式（Bash、PowerShell、Python、YAML）中，且国内访问 GitHub 经常慢或不通；统一 updater 可保持多文件版本一致，并提供镜像回退。 | CN 专属维护工具；待上游引入 `_ripgrep_common.py` / `_rtk_common.py` 后可考虑 upstream |
| **P-025** | `hermes_cli/web_server.py` | `/api/providers/oauth` 现在：(1) 命中 20s 的按 profile 进程内 TTL 缓存；(2) 用 `asyncio.to_thread` 并发跑各 provider 的状态检查（移出 FastAPI 事件循环），不再串行内联；(3) 在每次连接/断开时失效缓存（断开的两条清理路径、PKCE submit、设备码/loopback 轮询到 `approved`）。另加 `refresh=true` 逃生阀。 | 桌面端模型页每次打开、以及每次窗口重新聚焦都会串行枚举所有 OAuth provider 的状态；部分检查会联网/起子进程，而该 handler 是 `async`，于是阻塞了同时服务聊天网关 WebSocket 的事件循环——模型页要等好几秒，还会拖累实时会话。 | 建议上游（通用响应性修复） |
| **P-001** | `tui_gateway/server.py` | provider 配置 dict/list 不一致修复 | 早期 fork 需要兼容用户配置形态 | 已由上游修复，本 fork 不再携带 |
| **P-002** | `hermes_cli/web_server.py` | 增加 `POST /api/upload` 附件上传接口 | desktop / web composer 拖拽上传依赖它 | 未进入上游 |
| ~~P-003~~（v0.23.6 删除：官方已等价，`web_server` `_DASHBOARD_EMBEDDED_CHAT_ENABLED = True`） | `hermes_cli/web_server.py` | 去掉 `/api/ws` 的 `_DASHBOARD_EMBEDDED_CHAT_ENABLED` 门禁 | desktop 以 headless dashboard 方式运行，不带 `--tui` 时仍需要 gateway WS | **基本被上游解决** —— v0.16.0(#38591)默认把该标志设为 `True` 并移除了 `--tui`；fork 仍保留 `/api/ws` 上的显式去门禁作为纵深防御 |
| **P-004** | `hermes_cli/web_server.py` | 增加 `GET /api/fs/list` 文件夹浏览接口 | web 工作区选择器需要列目录，避免让用户手输路径 | **已与上游收敛** —— 上游后来自己也提供了 `/api/fs/list`（camelCase、无 home 限制）；fork 的旧助手已作为死代码删除 |
| **P-005** | `hermes_cli/web_server.py` | 增加 `GET /api/mcp-servers` 只读 MCP 列表 | desktop 健康检查需要 MCP 数量，但不能泄露 command/args/env | 可考虑上游 |
| **P-006** | `hermes_cli/config.py` | 为 CN provider 注册 `OPTIONAL_ENV_VARS` | 模型设置页需要展示 ARK、QIANFAN、HUNYUAN、SiliconFlow 等密钥项 | CN 专属，通常不向上游提交 |
| ~~**P-007**~~ | `tui_gateway/ws.py` | ~~捕获并记录 gateway dispatch 异常，返回 JSON-RPC error~~ | 否则前端只看到 WebSocket closed，缺少诊断信息 | **已被上游取代** —— 2026-06-04 同步中已删除 |
| **P-008** | `hermes_cli/web_server.py`、`hermes_cli/main.py`、档案相关定向测试 | 保留 `GET/PUT /api/profiles/active` 兼容层，并让 Desktop 托管启动信任显式 `HERMES_HOME`，避免命名档案切回默认档案时被旧 sticky 档案重新劫持 | desktop 切换器需要兼容读写 sticky active profile；实时切回默认档案时，旧 `active_profile` 会保留到替换进程就绪，Core 不能把新进程重新导向旧档案 | 上游已提供 GET/POST；其余为 Desktop 兼容与重启语义 |
| **P-009** | `hermes_cli/web_server.py`, `tui_gateway/sse.py` | 增加 `/api/v2/events` SSE 和 `/api/v2/rpc` POST transport | ~~desktop 默认使用 EventSource + POST~~ → desktop ≥ 0.4 已改用原生 `/api/ws` WebSocket（与官方桌面端一致），此 transport 只服务旧版外壳 | **已弃用** —— 为 ≤ 0.3.x 旧外壳保留（外壳无自更新而 runtime 热更新），旧外壳 EOL 后移除。不上游。 |
| **P-010** | `hermes_cli/config.py` | 注册 `LONGCAT_API_KEY` | CN 模型设置需要 LongCat 密钥入口 | CN 专属，除非上游支持 LongCat |
| **P-011** | `tui_gateway/server.py` | 给 `model.options` 增加 `slug_filter`，并增加 `provider.probe` RPC | desktop 需要过滤模型选择器，并轻量探测 provider 状态 | 可考虑上游 |
| **P-012** | `hermes_cli/main.py` | `_model_flow_anthropic()` 支持保留或自定义 `base_url`，不再无条件删除 | 使用 Anthropic 兼容代理或私有端点的用户需要在模型设置流程中保留自定义 `base_url` | 建议上游 |
| **P-013** | `model_tools.py`, `tests/run_agent/test_repair_tool_arg_keys.py` | 在 `handle_function_call` 中增加自动参数键修复：全局别名表、工具级覆盖、模糊匹配、嵌套对象/数组递归修复，以及可选回调通知 | LLM 经常把参数名写错（如 `file`→`path`、`cmd`→`command`），此前会直接报 "unknown parameter"；该补丁在不放宽 JSON Schema 的前提下提高工具调用的容错率 | 建议上游 |
| **P-014** | `.github/workflows/release-runtime.yml`, `tools/mcp_tool.py`, `hermes_cli/config.py`, `docs/RUNTIME_RELEASES.md`, `tests/tools/test_mcp_tool.py` | 把原生 MCP 客户端 SDK 打进冻结 runtime（安装入口后并入 `cn-desktop` extra，见 P-015；外加 `--collect-submodules/--copy-metadata mcp` + CI 断言 `mcp-*.dist-info` 存在）；并让 `discover_mcp_tools()` 在已配置 `mcp_servers` 但 SDK 缺失时输出一次 WARNING，而不是在 debug 级别静默跳过 | issue #16：desktop runtime 打包时缺少 `mcp` extra，导致 `_MCP_AVAILABLE=False`，已配置的 `mcp_servers` 不注册任何工具且 INFO 日志无任何提示。打包改动是 CN 特有，诊断日志与已知根键则是通用改进 | 打包改动 CN 特有；`mcp_tool.py` 告警与 `mcp_servers` 根键建议上游 |
| **P-015** | `pyproject.toml`, `.github/workflows/release-runtime.yml`, `docs/RUNTIME_RELEASES.md`, `uv.lock` | 新增 `cn-desktop` 聚合 extra，把冻结 runtime 暴露的所有后端预打包（`web`、`anthropic`、`mcp`、`feishu`、`dingtalk`、`wecom`，以及微信用的 `aiohttp`/`qrcode`/`cryptography`）。发布流程改为安装 `.[cn-desktop]`，收集各 IM SDK 子模块与元数据，新增"构建环境 import 冒烟"，并断言每个后端的 `dist-info` 出现在冻结产物中 | 桌面反馈：飞书/钉钉/企微/微信适配器因 SDK（`lark-oapi`、`dingtalk-stream` 等）从未被打包、且冻结环境无法懒安装而静默降级为"不可用"。根因同 P-014，推广到所有桌面后端 | 打包 CN 特有；不上游（上游不构建这些产物） |
| **P-016 / P-019 / P-XXX** | `tools/environments/local.py`、`tools/environments/process_pwsh.py`、`tools/environments/windows_env.py`、`tools/terminal_tool.py`、`agent/prompt_builder.py`、`model_tools.py`、`cli.py`、`apps/desktop/electron/main.cjs`、`scripts/install.ps1`、`hermes_cli/uninstall.py`、`cron/scheduler.py`、`tools/environments/base.py`、`tools/file_operations.py`、`tools/browser_tool.py`、`hermes_bootstrap.py`、`scripts/check-windows-footguns.py`、`scripts/verify_windows_utf8.py`、相关测试、网站文档、`FORK_NOTES*.md` | **Windows shell 演进史——Git Bash → PowerShell。** P-016（已被取代）加入 PowerShell 原生执行：Windows 上 `pwsh.exe`（PS7）为主、`powershell.exe`（PS5.1）回退，完整生命周期（`_run_pwsh`、`_wrap_command_pwsh`、`init_session`、cwd 跟踪），运行时自适应的 terminal 工具描述（把 Linux/bash 命令引用替换为 PowerShell cmdlet），工具定义缓存键加 shell 指纹，`pwsh_transform` 警告传递，并删除 Git Bash 自动安装。P-019 完成迁移：移除全部 Git Bash 发现逻辑（7 策略 `_find_bash`、WSL 启动器过滤、`HERMES_GIT_BASH_PATH`）；Windows 上**仅使用 Windows PowerShell 5.1**（`powershell.exe`，每套 Windows 10/11 自带）——无 `pwsh.exe` 探测、无下载、无安装；`HERMES_SHELL_TYPE=bash` 在 Windows 上抛 RuntimeError；重命名 `_find_pwsh_simple`→`_find_powershell`、`_run_pwsh`→`_run_powershell`、`_wrap_command_pwsh`→`_wrap_command_powershell`、`_normalize_git_bash_path`→`_normalize_msys_path`；`pwsh_transform` 始终开启；桌面端 `findGitBash()`→`findPowerShell()`；移除 `Install-Git`/`Set-GitBashEnvVar`/`Stage-Git`；cron 在 Windows 拒绝 `.sh`/`.bash`；PowerShell UTF-8 编码加固（`ps_with_utf8()`、控制台 CP_UTF8 引导、仅 PowerShell 子进程保留 `encoding='utf-8'`）。P-XXX（未编号后续）恢复 **pwsh 优先检测**：`_find_pwsh()` 多步检测（PATH、ProgramFiles、注册表、LocalAppData）；`_resolve_shell()` 优先 pwsh；原生 pwsh 时跳过 `pwsh_transform`；所有分发点同时接受 `"powershell"` 与 `"pwsh"`；pwsh 感知的动态终端描述与 `_WINDOWS_PWSH_SHELL_HINT`。 | Windows 上 agent 原本硬编码为 Git Bash；PowerShell 启动更快、路径处理更原生、免 POSIX 翻译，且随每套 Windows 10/11 自带（零安装零下载）。P-019 删除约 400 行死代码，让 agent 在 Windows 上拥有唯一、可预测、始终可用的 shell——P-016 的 `pwsh.exe` 探测是不必要的复杂度（5.1 全覆盖）；P-XXX 则让装了 pwsh 的用户完全跳过 PS7→PS5.1 降级转换。 | 应上游化（P-019 取代 P-016；P-XXX 是其后续） |
| **P-019（Windows 定时任务）** | `cron/scheduler.py` | Windows 的 .sh 和 .bash 定时脚本复用终端的 Bash 可用性检查。 | 系统搜索路径可能先命中 WSL 启动器，使已安装 Git Bash 的机器执行失败。 | 社区内核运行时适配 |
| **P-017** | `agent/tool_dedup.py`, `agent/agent_init.py`, `agent/conversation_loop.py`, `agent/tool_executor.py` | 增加 `ToolDedupTracker`，在跨 API 迭代间检测重复的相同工具调用，并在重复次数达到 3、5、8 次时注入逐级升级的 `<system-reminder>` 提示以打破无限循环 | Agent 在处理复杂任务时可能陷入无限循环，反复调用相同工具和参数——现有同轮去重 `_deduplicate_tool_calls` 无法检测跨迭代模式 | 内部机制——解决行为健壮性缺口；机制通用，但集成点与 fork 架构耦合 |
| **P-018** | `agent/agent_init.py`, `tests/run_agent/test_init_fallback_on_exhausted_pool.py` | 增加 `_api_key_required` 辅助函数，并在 OpenAI / Anthropic SDK 客户端构造前加入空 key 保护；当 api_key 为空且 provider 需要密钥时，抛出 `RuntimeError: no API key (param empty, env vars unset)` | 此前空 key（参数为空且环境变量未设置）会触发底层 SDK 认证异常，在 TUI/gateway 后台线程中表现为 panic 且无堆栈信息 | 建议上游 |
| **P-020** | `tools/environments/windows_env.py`（新建）, `tools/environments/local.py`, `hermes_cli/claw.py`, `hermes_cli/managed_uv.py`, `hermes_cli/gateway.py`, `hermes_cli/dep_ensure.py`, `hermes_cli/clipboard.py`, `skills/creative/comfyui/scripts/hardware_check.py` | 新增 `refresh_env_from_registry()` 函数，从 Windows 注册表（HKLM + HKCU）刷新 `os.environ["PATH"]` 和 `os.environ["PATHEXT"]`，在每次 PowerShell 子进程调用前执行，使进程启动后安装的工具（如 WinGet、MSI）可被发现。参考 `kimi-cli/src/kimi_cli/utils/environment.py` 的实现。非 Windows 平台无操作。 | 如果不刷新，agent 无法发现进程启动后安装的二进制文件（例如通过 WinGet 安装的工具）— `shutil.which` 和 `subprocess.Popen` 只能看到进程创建时捕获的 PATH。当 agent 在会话中安装自己的依赖（node、uv 等）时尤其痛苦。 | 建议上游 |
| **P-021** | `gateway/run.py`、`cron/scheduler.py`、`cron/jobs.py`、`hermes_time.py` | 四项 cron "静默停摆" 根因修复：(1) `_start_cron_ticker` 初始化包在 try/except 中，防止 daemon 线程静默死亡；(2) 僵尸 `.tick.lock` 自动清理——锁文件 mtime 超过 `lock_stale_seconds`（默认 120s）则删除；(3) `_validate_cron_startup()` 启动前校验 `jobs.json` 可解析性；(4) `_ensure_aware` 按配置时区解释无时区时间戳；修复 `hermes_time.py` 缺失的 `def now()`；每次 tick 调用 `reset_cache()` 使时区配置热生效。 | `jobs.json` 损坏 → ticker 线程崩溃 → daemon 静默死亡。僵尸 `.tick.lock` → 所有后续 tick 永久阻塞。ticker 初始化 `ImportError` → 线程零日志死亡。服务器时区 ≠ 配置时区 → 调度时间静默偏移。 | 建议上游 |
| **P-022** | `agent/chat_completion_helpers.py`、`agent/anthropic_adapter.py`、`agent/httpx_clients.py`、`run_agent.py`、`tests/run_agent/test_streaming_stale_timeout.py` | 修复流式 stale-stream 检测器，让静默断掉的服务商连接不可能永久卡死一个回合：(1) 检测器现在中止**活的** transport——`anthropic_messages` 模式下跨线程 `shutdown(SHUT_RDWR)` Anthropic 客户端的 socket（#29507 安全）并重建，而不是只碰 OpenAI 请求客户端（Anthropic 流因此一直挂着）；(2) 有界升级：间隔 `HERMES_STREAM_STALE_KILL_GRACE` 的 `HERMES_STREAM_STALE_MAX_KILLS` 次中止后，合成 `TimeoutError` 放弃 daemon worker，而不是重置自己的计时器空转；(3) 卡住期间用**实时** `_emit_status` 上报，不再走回合结束才 flush 的缓冲通道；(4) 给 Anthropic httpx 客户端补 TCP keepalive（与 OpenAI 主客户端对齐），共享 `keepalive_socket_options()`。 | 桌面/网关长会话永久卡死（"计时器一直走，任务已经死了"）：Anthropic 流静默（半开 socket）后从未被中止，worker 线程阻塞在 `recv()`，检测器重置自己的 `last_chunk_time` 空转，缓冲状态也从不 flush——后端和桌面端都看不到任何错误。 | 建议上游（通用可靠性修复）；2026-07 同步：上游自行演化出 close()+重置计时器 的变体，fork 保留 FD-safe socket 击杀 + 有界升级（刻意不重置 last-chunk 时间戳）；2026-07-10 v0.18.2 同步：并入上游跨回合 stale 熔断（#58962），熔断计数在 FD-safe 击杀前累加；上游 httpx 连接池主动回收（keepalive_expiry=20s）尚未移植进 `agent/httpx_clients`，待跟进 |
| **P-024** | `agent/agent_runtime_helpers.py`、`tests/run_agent/test_agent_guardrails.py`、`tests/run_agent/test_session_meta_filtering.py` | 在 `sanitize_api_messages` 中增加空内容过滤：丢弃 `content` 为 `""` 且无有效载荷的 `assistant`/`user`/`function` 消息；保留仍携带 `tool_calls`、`codex_reasoning_items`、`codex_message_items` 或 `reasoning_content` 的 `assistant` 消息。 | MiMo v2.5 及严格的 OpenAI 兼容网关会拒收空 `content` 消息（HTTP 400 / "text is not set"）。长会话（如飞书 3-13h）在上下文压缩/截断后可能留下这类消息。 | 建议上游；2026-07-10 v0.18.2 同步：上游给清洗管线新增三项防御（#58168 损坏参数修复用规范 `call_id||id` 优先级、#58755 空 `tool_calls` 数组规整、#58327 `tool_call_id` 去重），已全部移植进 fork 的单趟融合版 `sanitize_api_messages`（经 `agent.message_utils`，保持不导入 `run_agent` 的性能特性） |
| ~~P-027~~（v0.23.6 删除：官方已等价，`save_config_value` writes only `HERMES_HOME/config.yaml`） | `cli.py`、`tests/cli/test_cli_save_config_value.py` | `save_config_value()` 只在项目级 `cli-config.yaml` **已存在**时才写入它；否则写入（并创建）**用户**配置——绝不在已安装包/源码树里创建配置文件。 | 旧的 `else project_config_path` 分支在 `HERMES_HOME` 没有 `config.yaml` 时（如测试隔离 home）会创建 `<repo>/cli-config.yaml`；并行测试跑批下该文件泄漏给 8 个 worker，污染走项目配置的读取路径（`HERMES_IGNORE_USER_CONFIG` 下的 `load_cli_config`），使 `test_ignore_user_config_flags` 变 flaky。生产环境往包目录写配置同样是错的。 | 建议上游 |
| ~~P-023~~（v0.23.6 删除：官方已等价，`prompt_turn._run_post_turn_followups` / `_drain_leftover_steer`） | `tui_gateway/server.py` | 网关回合执行器现在会把"漏接"的 `/steer` 作为下一轮用户输入投递。`run_conversation()` 只能把 steer 注入到*后续*的工具结果里；落在最后一个工具批次之后（或纯文本回合）的 steer 会以 `result["pending_steer"]` 返回。`cli.py` 会重新投递它，但网关此前直接丢弃——导致桌面端（运行时输入行为默认 "引导/steer"）发出的 steer 静默丢失。仿照已有的 `goal_followup` 链路：在 `finally` 释放 `session["running"]` 后，用 steer 文本发起一次嵌套 `_run_prompt_submit`（受 `running` 保护，真实用户输入优先；优先级高于 goal 续跑）。 | 桌面端反馈（#193）："引导功能不好用……等到任务执行完，我引导的东西也没插入进去"——晚到的 steer 被 `agent.steer()` 接受却从未生效，因为网关忽略了 `pending_steer`。 | 建议上游（通用可靠性修复） |
| **P-026** | `hermes_constants.py`、`hermes_bootstrap.py`、`tests/test_managed_runtime_caches.py` | 桌面以托管运行时方式启动时（`HERMES_DESKTOP_MANAGED=1`），`configure_managed_runtime_caches()` 用 `setdefault` 把第三方缓存/临时目录环境变量指向 `<HERMES_HOME>/cache` 的子目录：`HF_HOME`、`HUGGINGFACE_HUB_CACHE`、`TORCH_HOME`、`TIKTOKEN_CACHE_DIR`、`MPLCONFIGDIR`、`NLTK_DATA`、`PLAYWRIGHT_BROWSERS_PATH`，以及（仅当三者都未设置时）`TMPDIR/TEMP/TMP`。从 `hermes_bootstrap`（每个入口的第一个 import）调用，确保早于 transformers/tiktoken/playwright 加载。 | Windows 桌面占盘：即使桌面端已把自身运行时树锚定到所选安装盘，这些库仍默认把缓存写进 `~/.cache`（C 盘），导致用户选了 D 盘安装、C 盘照样被撑满。`setdefault` + `HERMES_DESKTOP_MANAGED` 门控让独立 CLI 安装与用户显式覆盖不受影响。 | CN 桌面收敛；环境变量钩子通用，可考虑上游 |
| **P-028** | `agent/models_dev.py`、`agent/models_dev_snapshot.json`（新增）、`agent/model_metadata.py`、`hermes_cli/model_cost_guard.py`、`hermes_cli/web_server.py`、`tui_gateway/server.py`、`gateway/slash_commands.py`、`cli.py`、`hermes_cli/auth.py`、`scripts/refresh_models_dev_snapshot.py`（新增）、`pyproject.toml`、`MANIFEST.in`、`.github/workflows/release-runtime.yml` | 让 models.dev 元数据离线优先，使模型保存/切换不再阻塞在网络上。(1) 随包预置 `models_dev_snapshot.json`，并在 `fetch_models_dev` 补上真正的 Stage 0/4 兜底，缓存永不为空。(2) 新增 `allow_network=False` 非阻塞读模式，贯穿 `get_model_capabilities`/`get_model_info`/`lookup_models_dev_context`/`get_model_context_length`/`expensive_model_warning`；所有模型保存/切换热路径（网关 `config.set`、REST `/api/model/set`、`/api/model/info`、`/model` 斜杠命令、CLI 切换、模型保存告警）都走该模式——只读缓存/快照、fail-open。(3) `MODELS_DEV_URL` 与超时可用环境变量覆盖（`HERMES_MODELS_DEV_URL` 国内镜像、`HERMES_MODELS_DEV_TIMEOUT`，默认 15s→3s）；`prewarm_models_dev_async` 在 web 启动时后台预热缓存（`HERMES_DISABLE_MODELS_DEV_PREWARM` 可关）。 | 国内访问 `https://models.dev/api.json` 慢/被墙；同步的 15s 超时拉取就卡在 `/models` 页"设为当前模型"/"保存"的关键路径上，而缓存只有请求成功才会写入——于是每次操作都重吃满 15s（桌面端反馈：模型操作要"十几秒"）。 | 离线优先快照 + 非阻塞读模式建议上游；国内镜像开关与打包属 CN 专有 |
| **P-029** | `hermes_cli/main.py`、`cron/jobs.py`、`.github/workflows/release-runtime.yml` | 在 `cmd_dashboard()`（同步主流程）里、`start_server()` 之前**额外**启动一遍 desktop cron tick 线程——不再只依赖 FastAPI lifespan handler，于是 lifespan 静默失败也不会让 cron 死掉；新路径失败时用 `logger.exception()` 显式记录。lifespan 里的原 ticker 保留作双保险；`cron/.tick.lock` 的 flock 让两者互斥（同一进程内、不同 fd 也会拒绝第二把锁），任务不会重复触发。另把 `cron/jobs.json` 的读取改为 `utf-8-sig`（容忍 BOM）。并修复发布工作流的 `Sign manifest` 门控：把 `RUNTIME_SIGN_PRIVATE_KEY_PEM` 提到 **job 级** `env:`，用 `if: env.RUNTIME_SIGN_PRIVATE_KEY_PEM != ''` 门控——step 级 env 变量对该 step 自己的 `if:` 不可见,这样真实发布会签名、无 secret 的运行会干净跳过。 | CN Desktop 跑的是 `hermes dashboard` 后端(没有 gateway),只能自己跑 cron。v0.17.0-cn.1:微信 iLink 断网导致 gateway 崩溃 + 桌面重启后,dashboard 恢复了,但 lifespan 没走到 cron 启动代码——scheduler 未初始化、`.tick.lock` 不存在、两个 cron 任务停摆约 14 小时且**毫无错误日志**。移植自 #46(@ytukids),并重做其 workflow 改动:原改动把 step 级 env 变量用在该 step 自己的 `if:` 里,会**静默关掉每次运行时构建的发布签名**。 | `cmd_dashboard` 启动 cron + `utf-8-sig` 读取属通用可靠性(可上游);workflow 签名门控属 CN 专有(仅 fork 发布运行时)。相关:P-021(cron 静默失效系列)、P-028。 |
| **P-030** | `tools/file_operations.py`、`tests/tools/test_search_python_fallback.py` | `search_files` 在**本地后端**且无 ripgrep 时改为进程内纯 Python 搜索（文件名用 os.walk + fnmatch，内容用逐行 regex），不再直接报错。本地后端不再 shell 出 POSIX `command -v` 探测与 `find`/`grep` 管线（它们在 Windows PowerShell 下根本跑不了），`test -e` 路径存在性检查改走本地 Python，并给 ripgrepy 的 subprocess 调用钉上 `encoding="utf-8"`（修 cp936 乱码）。回退会剪掉 vendored/缓存与隐藏目录并限制扫描文件数；对含 `\n` 的正则沿用 rg/grep 的逐行语义。远程后端 shell 路径保持不变。 | GitHub #334：Windows 上 `_has_command` 的 `command -v rg` 探测在 PowerShell 下无法执行，于是 rg/grep/find 即便装了也被判为缺失；都没装时搜索直接返回"requires ripgrep"——而 terminal 工具又禁止模型直接用 grep/rg/find，等于没有可用搜索。 | 建议上游（通用可移植性修复；P-019 把 PowerShell 设为 Windows 唯一 shell 后更必要） |
| **P-031** | `agent/agent_init.py`、`tests/agent/test_model_extra_body.py`、`website/docs/user-guide/configuring-models.md`（含 zh-Hans） | `init_agent` 通过新增的 `_merge_model_extra_body`（仿 `_merge_custom_provider_extra_body`）把主 `model.extra_body` 配置块并入 `request_overrides['extra_body']`，于是内建 provider（DeepSeek 等）也会应用用户设置的 OpenAI 兼容采样参数（`frequency_penalty`/`presence_penalty`/`top_p`）。优先级 `caller > custom_providers > model.extra_body`；走 transport 既有的 `request_overrides` 最后合并，因此也会盖过 provider profile 自带的同名键（如 DeepSeek 的 `thinking`）。 | GitHub #336：顶层 `model.extra_body` 对所有一等 provider 被静默丢弃——只有 `custom_providers` 能携带 `extra_body`，用户只能改 provider 源码（升级即丢）。 | 建议上游（通用配置缺口） |
| **P-032** | `.github/workflows/release-runtime.yml`、`hermes_cli/main.py`、`hermes_cli/colors.py`、`tests/hermes_cli/test_colors_force_color.py`（新增） | 冻结桌面 runtime 载荷内置 Node.js LTS（完整发行版含 npm/npx）与预构建 Ink TUI（`tui/dist/entry.js`）：`release-runtime.yml` 先构建 `ui-tui`，把 node 下载并 stage 进 `dist/$NAME/node` 再做 macOS normalize/签名（node 的 Mach-O 由 `sign_macos_runtime_payload.sh` 签名，Ed25519 manifest 签整个 zip 自然覆盖）；桌面端经 `HERMES_NODE`/`HERMES_TUI_DIR` 指向内置产物；`colors.py` 支持 `FORCE_COLOR` 保持冻结环境彩色输出。 | 桌面用户机器上没有 Node 时，`hermes --tui` 及一切依赖 Node 的路径不可用；现场安装 Node 慢且易失败。 | CN 桌面发布链路专属，不上游。相关：P-014/P-015、P-028/P-029。 |
| **P-033** | `tools/file_operations.py`、`tests/tools/test_file_ops_windows_inprocess.py`（新增） | `ShellFileOperations` 在**本地 Windows** 后端把磁盘 I/O 改为**进程内** Python stdlib，不再 shell-out POSIX `wc`/`sed`/`head`/`mktemp`/`cat`/`ls`：新增 `_prim_stat_size`/`_prim_read_sample`/`_prim_read_all`/`_prim_read_page`/`_prim_count_lines`/`_prim_list_dir`/`_prim_mkdirs` 磁盘原语与 `_local_atomic_write`（临时文件 + `os.replace`），由 `_use_inproc_io()`（`_IS_WINDOWS and _is_local_env()`）门控；非 Windows 本地与所有远程后端走完全不变的 shell 路径。 | P-016/P-019 之后 Windows 唯一 shell 是 PowerShell 5.1，这些 POSIX 工具不存在，文件工具在 Windows 本地后端大面积失效。 | 建议上游（Windows 正确性）。相关：P-030、P-033b、P-037。 |
| **P-034** | `gateway/status.py`、`tests/gateway/test_gateway_command_line_matcher.py` | 网关进程识别器 `_gateway_command_subcommand` 把 argv[0] basename 以 `hermes-agent-cn-runtime` 开头的命令行（冻结桌面 PyInstaller 二进制，如 `hermes-agent-cn-runtime-win32-x64.exe`）识别为 hermes CLI 入口；只加进 `has_gateway_entry`（保留真实 `gateway` 子命令解析），不进 dedicated-entrypoint 扫描（后者无条件返回 `run`，会误读冻结版的 `gateway status`/`stop`/`restart`）。 | 桌面端以 `<bin> gateway run --replace` 运行冻结 runtime，旧识别器只认 `hermes_cli.main`/`hermes`/`hermes-gateway`——`get_running_pid()` 把活网关当"非网关"，删其 `gateway.pid`/`gateway.lock`，`--replace`、防重实例锁、微信 token 锁的过期判定全部失效，多网关竞争同一 iLink 会话（#42 周期性 Session expired/未连接）。Rust 侧本就按 `"gateway run"` 子串识别，Core/Desktop 对"什么是网关"曾判断不一致。 | 以通用"冻结二进制识别"形式可上游。相关：P-014/P-015、P-016/P-019。 |
| **P-034（网关重启）** | `hermes_cli/web_server.py`、`tests/hermes_cli/test_spawn_gateway_restart_cooldown.py` | 重启子进程已成为正在服务的网关时，允许冷却期过后再次重启。 | Windows 桌面重复重启会复用旧进程。 | 桌面内核适配 |
| **P-035b** | `.github/workflows/release-runtime.yml`、`tests/test_runtime_release_workflow.py` | 运行时发布构建环境门（"Verify platform backends importable"）改从插件迁移后的位置导入飞书/钉钉/企微适配器（`plugins.platforms.feishu.adapter`、`plugins.platforms.dingtalk.adapter`、`plugins.platforms.wecom.adapter` + `callback_adapter`）；weixin（微信个人号，CN 专属）仍从 `gateway.platforms.weixin` 导入。新增 pytest 回归测试在每次 CI 从 `plugins/platforms/` 加载各迁移后适配器，并断言门里不再引用被删模块。 | 上游同步（PR #57，`560010547`）把 IM 适配器从 `gateway/platforms/*.py` 迁到 bundled 插件后，CN 发布门仍 `import gateway.platforms.feishu`，所有平台的 `release-runtime.yml` 在 PyInstaller 之前就 ModuleNotFoundError——`runtime-v0.17.0-cn.3` 因此挂掉；该门只在 `runtime-v*` tag 上运行，常规 CI 从不触达，新测试把检查搬进每次 CI。 | CN 发布工具专属，不上游。相关：P-014/P-015、P-028/P-029/P-032。 |
| **P-036** | `tui_gateway/server.py`、`tests/gateway/test_provider_models_rpc.py`（新增） | 新增 `provider.models` RPC：返回服务商**完整** `/models` id 列表（probe 只采样 5 个）且**容忍空 api_key**（本地自建服务不需要密钥）；与 `provider.probe` 共用的 URL 候选抓取重构为 `_fetch_provider_model_ids`，probe 的响应逐字节不变。 Core #193 在智谱 Coding Plan 已保存的 HTTPS 地址下请求 `/models`。设置页刷新和连接测试按该地址读取密钥，对话沿用原有的服务商解析逻辑。 | 桌面端反馈：局域网自建 Ollama（`http://192.168.31.11:11434/v1`）"测试连接"通过（走后端 probe），但模型选择器"刷新"失败——桌面直连走 SSRF 防护的 `external_request` 代理，拦非环回私网 IP 的 http。改由后端列模型（与 probe 同路径）让 LAN/自建服务商可刷新，也绕开 web 壳的浏览器 CORS。 | 可上游（P-011 `provider.probe` 的姊妹) |
| **P-037** | `tools/environments/local.py`、`tools/file_operations.py`、`tests/tools/test_local_pwsh_warnings.py`、`tests/tools/test_file_ops_p037.py`（新增） | 对 P-016/P-019/P-030/P-033 的三个 Windows 进程内 I/O 正确性收尾。**(1)** 把 `pwsh_transform`（PS7→PS5.1 降级）的调用从 `_run_powershell`（拿到的是**拼装后**的 wrapper）移到 `_wrap_command_powershell`，在用户命令被嵌入单引号 `Invoke-Expression '<cmd>'` 字面量**之前**对**原始**命令做降级。**(2)** 把 `patch_replace` 的读取、写后校验重读、以及 `_check_lint` 的磁盘读改走 `_prim_read_all`，不再直接 `cat … 2>/dev/null` shell-out。**(3)** 新增 `_decode_file_bytes` + 模块级 `_INPROC_FALLBACK_ENCODINGS`（Windows 上 = `("mbcs",)`），用于进程内整文件读取（`_prim_read_all`、`_prim_read_page`）：先试 UTF-8，再试系统 ANSI 代码页，最后才有损替换。 | **(1)** `pwsh_transform` 的 region mask 会跳过单引号字符串内容，所以对 wrapper 做降级根本碰不到用户命令——这条 PS7→PS5.1 关键兼容桥在真实执行路径上是**静默 no-op**，PS5.1 的 `Invoke-Expression` 遇到 `&&`/`||`/`??`/三元会直接 ParserError；单元测试因直接调 `pwsh_transform` 才误以为通过。**(2)** 在 PowerShell 5.1（P-016/P-019：Windows 唯一 shell）下没有 POSIX `cat`、`2>/dev/null` 会被当作写入字面文件 `\dev\null`，所以 `patch_replace` 很可能在 P-030/P-033 主打的平台上直接坏掉。**(3)** 被替换的 shell 读取按系统代码页解码；硬编码 UTF-8 会把 GBK/cp936 文件（中文 Windows 常态，本 fork 受众）的每个非 ASCII 字节变成 U+FFFD，而一次 读→patch→写 回环会把这种损坏**持久化**（静默数据丢失）。 | 三条都是通用跨平台正确性修复，应上游；紧迫性是 CN-fork 专有（P-016/P-019 让 PowerShell 5.1 成为 Windows 唯一 shell）。相关：P-016/P-019（PowerShell-only）、P-030/P-033（进程内 I/O）。 |
| **P-037（文件编辑）** | `tools/fuzzy_match.py`、`tests/tools/test_fuzzy_match.py` | 编辑 CRLF 或制表符缩进文件时保留 Windows 路径中的反斜杠。 | Core #183，移植 main 上 Maxwell Geng 的路径修复 `bdbe1b23f2a` 和 Elisa Martinez Abad 的逐区间换行检查 `1760ac442c4`。 | Windows 文件读写 |
| ~~P-033b~~（v0.23.6 删除：官方已等价，`file_operations._verify_written_hash` (sha256)） | `tools/file_operations.py`、`tests/tools/test_file_ops_windows_inprocess.py`、`tests/tools/test_file_tools_live.py`、`tests/tools/test_file_operations.py` | 给 `write_file` 加后端无关的写后验证：`_atomic_write` 报成功后用 `_prim_read_all` 重读并与目标内容比对（剥 BOM、归一化行尾）；`_local_atomic_write` 返回前也验证文件存在且字节一致。堵住"写入器 exit 0 但字节未落盘"的静默成功窗口。 | P-033 修了 PowerShell/POSIX 不匹配，但 `write_file` 仍只信写入器退出码；剩余边缘情况（后端 FS 怪癖、竞态、管道截断）仍可能文件缺失/未变却报成功。 | 建议与 P-033 一起上游。 |
| **P-038** | `agent/lsp/client.py`、`agent/lsp/install.py`、`gateway/run.py`、`gateway/platforms/qqbot/adapter.py`、`gateway/platforms/whatsapp_cloud.py`、`hermes_cli/claw.py`、`hermes_cli/clipboard.py`、`plugins/platforms/telegram/adapter.py`、`plugins/teams_pipeline/pipeline.py`、`tools/file_operations.py`、相关 tests | 把既有 `hermes_cli/_subprocess_compat` 的 Windows creation flags 铺到剩余辅助子进程 spawn 点：LSP 服务器用 `windows_detach_flags_without_breakaway()`；ffmpeg/ffprobe 转换（QQ 机器人、WhatsApp Cloud、Teams 管线、网关音频时长探测）、网关看板 `exec_cmd`、`claw` 进程扫描、剪贴板 PowerShell、LSP 的 `npm install`（改走 `resolve_node_command`）用 `windows_hide_flags()`。另在 Windows 下把 `ShellFileOperations._exec` 的 POSIX `/dev/null` 重定向翻译为 PowerShell `*>$null`/`2>$null`/`>$null`；三个 POSIX-only 测试标记 win32 跳过。 | Windows 上这些 spawn 点要么闪控制台窗口、要么挂进父进程 console/job（父进程收场时连带被杀）——此前 `creationflags` 只在终端工具主路径生效。`/dev/null` 重定向在 PowerShell 5.1 下会生成字面 `\dev\null` 文件（或直接失败），与 P-037 的 `cat` shell-out 同类。 | 与上游本窗口的 Windows 控制台闪窗加固（如 #52340）有重叠；下次同步按"上游优先、fork 补缺"归并。相关：P-016/P-019、P-033/P-037。 |
| **P-039** | `agent/auxiliary_client.py`、`hermes_cli/config.py`（auxiliary 文案）、`hermes_cli/main.py`、`tests/agent/test_auxiliary_client.py`、`tests/agent/test_auxiliary_main_first.py` | 辅助模型 "auto" 解析**从不隐式探测** OpenRouter 与 Nous Portal。文本链：主 provider → 本地/自定义端点 → 直连 API-key 服务商 → None（`_get_provider_chain` 去掉 openrouter/nous 两级）。视觉 auto 只回退原生 Anthropic（`_VISION_AUTO_PROVIDER_ORDER = ("anthropic",)`），`_VISION_EXPLICIT_PROVIDER_ORDER` 负责显式请求与主 provider 严格后端。用户主 provider 是 OpenRouter/Nous、或显式 `auxiliary.<task>.provider` 指定时仍正常可用。 | 国内用户通常连不上 openrouter.ai / Nous Portal；隐式回退探测给每次压缩/标题生成/视觉调用平添死等超时，辅助任务"慢慢失败"而不是快速回退到可达服务商。 | CN 专属默认，不上游。2026-06-07（`bc40674ac`）落地时未编号；v0.18.0 同步中险些被合并丢弃后补登记。 |
| **P-040** | `hermes_cli/web_server.py`、`tests/hermes_cli/test_web_server_platforms_offload.py`（新增） | `/api/messaging/platforms` 的目录构建改走 `run_in_executor`（且移出 profile scope，scope 内保持无 await）；lifespan 启动时把 `_warm_platform_registry` 发进工作线程预热（与 `_warm_gateway_module` 同款）。 | `_messaging_platform_catalog()` 会触发平台插件发现，首次调用同步 import 所有内置 IM 适配器——仅 discord.py 冷启动就 10s+——而且是在 async handler 里**内联**执行。桌面端首屏就调这个端点，事件循环被卡死、所有启动期 API 排队：每次 runtime 更新后（新进程）用户会看到 15s+ 的白屏/"连接中"；Playwright E2E 对全新 v0.18.0 后端也因 15s 断言窗口而失败。 | 建议上游（官方桌面/dashboard 同样中招；与上游自己的冷启动 offload 惯例 #54448/#54523 同款）。 |
| **P-041** | `agent/agent_init.py`、`agent/conversation_loop.py`、`tui_gateway/server.py`、`apps/desktop/src/app/session/hooks/use-message-stream/gateway-event.ts`、`apps/desktop/src/lib/chat-messages.ts`、`hermes_cli/config.py`、`tests/run_agent/test_tool_call_streaming_convergence.py`（新增）、`tests/tui_gateway/test_tool_call_committed_event.py`（新增）、`apps/desktop/src/lib/chat-messages.test.ts`、`tui_gateway/turn_watchdog.py`（新增，1.0 线）、`tui_gateway/prompt_turn.py`、`tests/tui_gateway/test_turn_watchdog.py`（新增） | 修复 Windows 桌面端"工具调用后卡死"：当 `write_file` 工具调用前无正文、随后紧跟 `terminal` 工具调用时，UI 可能卡在"正在运行终端命令"无法恢复。新增显式的 `assistant.tool_calls_committed` 事件、会话级事件追踪、回合不活动看门狗、强化相邻工具调用匹配，并吞掉多余的 `None` 流式增量。 **1.0 线：** 合 v0.23.6 时看门狗丢了；cn.4 以 `tui_gateway/turn_watchdog.py` 补回，按 agent 自己的活动计时，有服务端请求在等人回答时暂停（见详情）。 | 桌面端流状态机从 `message.start` 启动，期望收到文本增量或最终的 `message.complete`。纯工具调用的助手消息两者都不提供，导致连续工具调用时 UI 在 `tool.start` 边界上失去清晰状态切换。 | 建议上游 |
| **P-042** | `tools/environments/windows_env.py`、`tools/environments/powershell_session.py`（新增）、`tools/environments/local.py`、`hermes_cli/config.py`、`tests/tools/test_windows_env.py`、`tests/tools/test_powershell_session.py`（新增）、`tests/tools/test_local_pwsh_session.py`（新增）、`tools/file_operations.py`、`tests/tools/test_windows_perf_optimizations.py`（新增）、`tests/performance/test_windows_perf.py` | **子进程 spawn + 写路径开销（性能热点 #6）。** Windows 终端 spawn + 进程内写路径优化。**(1) 注册表刷新缓存：** `refresh_env_from_registry()`（P-020）此前在**每次** PowerShell spawn 前都重读 HKLM+HKCU 的 `Path`/`PATHEXT`，现在按两个 Environment 键的最后写入时间签名（`QueryInfoKey`）缓存——签名未变时跳过读取+`%展开%`+合并，一旦安装工具改动键的 mtime 立刻重读，因此对新装工具**没有陈旧窗口**（不像固定 TTL）。新增 `force=` 与 `_reset_registry_env_cache()`。**(2) 复用 PowerShell 会话（可选开启）：** 新增 `PowerShellSession`，通过 stdin 向同一个常驻 `powershell/pwsh -Command -` 喂多条命令（base64 包裹 + marker 终止，`try/catch` 保证 marker 必然发出），暖命令 ~1-5ms，而非一次 spawn 的 ~80-100ms。`LocalEnvironment.execute()` 在 `terminal.powershell_session_reuse`（由内部 `HERMES_PWSH_SESSION_REUSE` 环境变量桥接）开启时走会话，逐命令重置 `$LASTEXITCODE` 以与 spawn 完全一致的退出码、逐命令刷新 `$env:PATH` 以保持 P-020 语义；需要 stdin 的命令及任何失败都回退到不变的 spawn 路径。默认**关闭**（会话会在命令间保留 shell 状态）。**(3) cmd.exe 快路径（可选开启，`terminal.cmd_fast_path`）：** 一小撮无元字符的平凡内建（`dir`/`echo`/`type`/`copy`/`move`/`del`/`mkdir`/`rmdir`/`whoami`/`ver`…）改走一次性 `cmd.exe /c`（~10-20ms）而非 `powershell.exe`（~80-100ms）。`is_simple_command()` 粗分类，`_cmd_fast_path_eligible()` 严格执行门（额外拒绝任何 shell 元字符与改 cwd/env 的内建），保证路由后与 PowerShell 逐字节一致；输出按 UTF-8→系统 ANSI 代码页解码（兼容中文），退出码直取进程。默认**关闭**且只在会话路径未接手时才考虑——会话复用更快（暖 ~1-5ms）且保留 PowerShell 语义，cmd.exe 只是无状态 spawn 选项；不合格命令一律回退不变的 spawn 路径。**(4) CRC-32 写后校验：** `_local_atomic_write`（P-033）在原子 `os.replace` 前重读刚写的临时文件，用流式 CRC-32 + 字节长度与预期比对，不一致则中止且原文件不动——抓得到"大小相同但内容损坏"（同长度位翻转，调用方仅 stat 大小的 P-033b 看不到）。廉价（临时文件在页缓存，比两个 4 字节摘要而非再规范化整份内容做 `==`）。由 `_WRITE_VERIFY_CRC`（`HERMES_WRITE_VERIFY_CRC`，默认开）门控；承重的调用方 `_prim_stat_size` 校验保留，是加强而非替换。**(5) FILE_ATTRIBUTE_TEMPORARY 提示（可选开启）：** `set_file_temporary()`/`mark_as_temporary()`（windows_env.py）给临时文件打 temporary 属性；由 `_MARK_TEMP_FILES`（`HERMES_MARK_TEMP_FILES`，默认关）接入 `_local_atomic_write`：创建后打标、**改名前清标**，落地的永久文件绝不残留 temporary。非 Windows 无操作。 | 每次 Windows PowerShell spawn 在终端热路径上要付 ~31-100ms+ 的进程创建 + DLL 加载 + 解释器初始化（root-cause-analysis.md 热点 #6）；P-020 的注册表刷新又给每次调用加了 ~5-15ms 且无缓存。缓存刷新 + 复用解释器可在暖路径上去掉这两项。 | 注册表刷新缓存是通用 Windows 修复，应上游；会话复用是 Windows-shell 专有（建立在 P-016/P-019 的 PowerShell-only 之上），但模式可推广。相关：P-016/P-019（Windows 唯一 shell；含 pwsh 检测）、P-020（注册表 PATH 刷新）。 |
| **P-043** | `model_tools.py`、`tools/registry.py`、`run_agent.py`、`cli.py`、`tests/performance/test_tool_dispatch.py`、`tests/tools/test_registry_schema_json.py`（新增） | **首次分发延迟（性能热点 #8/#9）。** 把 ~4,486ms 的冷启动首次分发开销挪出用户可见热路径。新增 `warm_dispatch_path()`——一个幂等、线程安全、发射即忘的预热原语：完成延迟发现、为某个工具集选择构建并缓存 schema 目录、并预序列化每个工具的 schema。接入 `AIAgent.warmup()`/`awarmup()` 以及 CLI 横幅空闲期预热（现统一走该原语）。新增 `registry.get_schema_json()`——按条目惰性计算的 JSON 缓存（无导入期成本，重新注册即失效）。 | 首次工具分发/首次 API 请求会同步触发完整工具发现（模块导入 + `check_fn` 探测 + schema 组装）——冷 ~4,486ms vs 暖 ~2ms，导致第一次工具调用像卡死（root-cause-analysis.md 热点 #8/#9）。 | 预热原语 + 惰性 schema-JSON 缓存是通用的，应上游；冷启动量级为 Windows/py3.14 专有。相关：P-040（冷启动卸载）、P-042（子进程 spawn 开销）。 |
| ~~P-044~~（v0.23.6 删除：官方已等价，`agent/ssl_verify.py` shared SSLContext; `sys.getwindowsversion()`） | `platform_utils.py`（新增）、`hermes_cli/config.py`、`hermes_cli/dep_ensure.py`、`tools/code_execution_tool.py`、`tools/environments/powershell_session.py`、`tools/environments/local.py`、`tools/process_registry.py`、`plugins/platforms/whatsapp/adapter.py`、`agent/prompt_builder.py`、`agent/ssl_guard.py`、`tools/environments/windows_env.py`、`hermes_cli/doctor.py`、`scripts/precompile.py`（新增）、`pyproject.toml`、`tests/tools/test_wmi_ssl_windows_overhead.py`（新增）、`tests/agent/test_ssl_ca_guard.py` | **agent 初始化期的 WMI + SSL + import 开销（.plans/15，热点 `_wmi.exec_query` 2.91% / `_ssl.set_default_verify_paths` 8.19%）。** **(1) WMI：** Python 3.12+ 上 `platform.system()`/`platform.release()` 会构造 `platform.uname()`，后者在 Windows 上发起 `_wmi.exec_query`（`win32_ver` + `_get_machine_win32`，~45ms）。多个模块在**模块作用域**执行 `_IS_WINDOWS = platform.system() == "Windows"`，导入级联里 WMI 探测被付了两次，`prompt_builder` 的 `platform.release()` 每次初始化构建 system prompt 时又付一次。新的无 WMI `platform_utils`（`is_windows()` 走 `sys.platform` 常量、`windows_release()` 走 `sys.getwindowsversion()`）替换模块级标志与主机行；导入级联与 prompt 构建现在 **0** 次 WMI 查询（已验证）。**(2) SSL：** `verify_ca_bundle()`（每次 `AIAgent` 构造都跑，agent_init.py）每次重建一次性 `ssl.create_default_context()`（Windows 上 ~225ms）；现在按 CA 环境变量 + certifi bundle（path/size/mtime）的廉价指纹缓存成功结论，未变时每个进程只校验一次（重复 ~0.05ms），任何变更都会重新校验并重新抛出。**(3) import：** `scripts/precompile.py`（`compileall`）把 `.pyc` 预热移出热路径（源码运行/CI/更新后），首次 import 不再付 `builtins.compile` + `_io.open_code` + Defender 扫描新写的 `.pyc`。**(4) Defender 提示：** `suggest_defender_exclusion()` 经 `hermes doctor` 给出 HERMES_HOME 排除建议（仅提示，不改任何设置）。 | Windows/Python 3.12+ 上无害的 `platform.system()`/`release()` 惯用法会悄悄访问 WMI 服务（每次冷调 ~40-90ms），而 SSL guard 每次构造 agent 都重载 CA 存储——网关批量起 agent/subagent 时两者都被重复支付。计划的字面 `import wmi` / `pywin32` 前提不成立（本树没有 `wmi` 包）；真正的 WMI 来源是 stdlib `platform` 模块，因此修复是移除 WMI 触发点而非懒加载不存在的依赖。 | `platform_utils` 与 ssl_guard 记忆化是 provider/OS 通用改进，应上游（处处正确；WMI *成本*是 py3.12+ Windows 专属）。相关：P-042（Windows 子进程 spawn 开销）、P-043（首次分发延迟）。 |
| **P-045** | `import_accelerator.py`（新增）、`hermes_bootstrap.py`、`run_agent.py`、`scripts/precompile.py`、`pyproject.toml`、`agent/message_utils.py`、`agent/agent_runtime_helpers.py`、`tools/registry.py`、`tests/test_import_accelerator.py`（新增）、`tests/test_precompile.py`（新增）、`tests/agent/test_message_utils.py` | **Flame-graph import 系统优化（.plans/16，import 系统约占冷启动 agent-init 的 71%）。** **(1) 一方 import 加速器：** `sys.meta_path` finder（`import_accelerator`）用一次 dict 查找解析 Hermes 自身*精选*的顶层模块/包（集合镜像 pyproject `py-modules` + `packages.find`），跳过逐条 `sys.path` 目录扫描（`nt.stat` / `nt._path_exists`）。包优先于模块（仓库根 `agent.py` harness 永不遮蔽真正的 `agent/` 包）、`.pyc` 保留的 `spec_from_file_location`、其他名字 O(1) 透传、`HERMES_DISABLE_IMPORT_ACCELERATOR` 可关。从 `hermes_bootstrap`（每个入口的第一个 import）安装，并从 `run_agent` 幂等安装。映射构建期校验一次，不做逐 resolve 的 re-stat，因此绝不拖慢暖树（实测中性到更快）。**(2) precompile 幂等：** `scripts/precompile.py` 新增 `precompile_if_needed`（按源码+解释器指纹盖章）、`precompile_in_background`（daemon 线程）、`[tool.hermes.precompile]` 目标读取与 `--if-needed`/`--force`；可选的 `HERMES_PRECOMPILE_ON_START` 后台预热（默认关，pytest/冻结下 no-op）把 `builtins.compile`（冷启动 ~10.82%）移出源码运行布局的热路径。**(3) 每请求微优化：** `sanitize_api_messages`（每次 LLM 调用前都跑）把每个 tool_call 的两次类型分发合并为一次 `get_tool_call_function_and_id`；`registry.get_definitions` 只在短暂锁内快照*请求的*条目，不再每次物化整个 ~250 工具注册表。 | import 系统约占冷启动 agent-init 的 71%。计划字面的 `type()` 换 `isinstance` 被基准否定（成本相同；组合形式更慢），其"34.4 万次 isinstance 调用"是第三方**import 期**类构造（pydantic/SDK），对策是**不急切导入**（懒代理 + 懒工具索引 + 本加速器），而非改写我们自己的 isinstance 调用。因此修复打在真正的杠杆上：跳过冗余路径扫描、预编译字节码、砍掉真正冗余的每请求分发。 | import 加速器、precompile 幂等与 sanitizer/registry 微优化 OS 通用，应上游；冷启动*量级*是 Windows/源码运行专属。相关：P-043（首次分发延迟）、P-044（WMI/SSL/import 开销）。 |
| **P-046** | `tui_gateway/server.py`、`tests/gateway/test_provider_models_rpc.py` | `provider.probe` / `provider.models` 新增可选 `api_mode` 参数：`"anthropic_messages"` 时共享的 `_fetch_provider_model_ids` 切换到 Anthropic 协议——URL 候选镜像 SDK 自动追加 `/v1/messages` 的规则（裸域名 → `{base}/v1/models`，嵌套路径回退 host 根），鉴权改用 `x-api-key` + `anthropic-version`（对齐 `hermes_cli.models.probe_api_models`）而非 `Authorization: Bearer`；未知/缺省 `api_mode` 行为逐字节不变。 | CN 桌面端供应商目录新增了一批 Anthropic 协议的 Claude Code 中转站（PackyCode、AICodeMirror 等）与 MiniMax `/anthropic` 端点；它们的「测试连接」走 OpenAI 风格探测（Bearer + `/models` 启发式），严格的 Anthropic 网关会拒绝——有效密钥被误报为鉴权失败。 | 或可上游（P-011/P-036 的姊妹） |
| **P-047** | `tui_gateway/cli_delegation.py`（新增）、`tui_gateway/server.py`、`skills/autonomous-ai-agents/claude-code/SKILL.md`、`skills/autonomous-ai-agents/codex/SKILL.md`、`tests/tui_gateway/test_cli_delegation_classifier.py`（新增）、`tests/tui_gateway/test_cli_delegation_events.py`（新增）、`tests/tui_gateway/test_cli_delegation_stream.py`（新增） | 新增三个 gateway 事件——`delegation.cli.started` / `delegation.cli.output` / `delegation.cli.completed`——识别经 `terminal` 工具委派给外部编码代理 CLI 的调用（Claude Code `claude -p …` / Codex `codex exec …`）。纯函数命令分类器逐层剥壳 `cd X &&`、env 前缀、`timeout`、`bash -lc`、管道，排除 tmux/ssh 与运维调用（`--version`、`claude mcp`、`codex login`），提取 mode/prompt/workdir/flags。`delegation_id == tool_call_id`，客户端据此把既有工具卡「升级」而非双渲染。后台委派在既有 `process_registry.on_output` sink 里加第二个消费者，watcher 线程 500ms 合并冲刷实时输出（ANSI 剥离、`redact_sensitive_text(force=True)`、单次 4KB / 每委派 256KB 上限），进程退出映射为 `completed/failed/killed/lost`，并解析 Claude `--output-format json\|stream-json` / Codex `--json` 结果（`session_id`、`num_turns`、`total_cost_usd`）。技能升版（claude-code 2.3.0、codex 1.1.0）引导委派走 `background=true` + 结构化输出。显式非目标：tmux 交互式委派不跟踪；`process submit` 输入不回显。 | CN 桌面端要可视化 hermes 对 Claude Code / Codex 的多 Agent 委派（"我的代理的子代理现在在干什么"）。技能把所有委派都汇入 `terminal` 工具且没有任何结构化标记，UI 只能对 80 字符截断预览做模式匹配——前台调用完成前更是零输出。gateway 是唯一能统一分类、关联并推流的收口点。 | CN 桌面端驱动，但事件本身与客户端无关；待上游桌面端有委派视图后或可上游。分类器 fixture 与 Hermes-CN-Desktop `web/src/lib/cli-delegation.test.ts` 字面镜像——改一处必改两处。 |

| **P-048** | `pyproject.toml`、`uv.lock`、`FORK_NOTES.md` | **要求 Python ≥3.14** — 将 `requires-python` 从 `>=3.11,<3.14` 更新为 `>=3.14`。上调 `pywinpty` 上限至 `<4`（v3.0.5 包含 cp314 wheels）；`uv lock` 升级 `pywin32` v311→v312（包含 cp314 wheels）。修复下游测试/代码不兼容：(1) Python 3.14 的 tomllib 拒绝 TOML 基础字符串中未转义的 `\U`/`\T` 等——修复 nemo_relay 测试使用 `.as_posix()` 生成正斜杠 Windows 路径；(2) `shlex.split(cmd, posix=True)` 在 Windows 上吃掉反斜杠——在 disk-cleanup 插件路径提取中增加 `posix=False` 通道；(3) Windows 上 `os.path.expanduser` 读取 `USERPROFILE` 而非 `HOME`——修复波浪号展开测试；(4) `signal.SIGKILL` / `socket.AF_UNIX` / `os.uname` 在 Windows 上不存在——添加 `pytest.mark.skipif` 标记；(5) 子进程探测字符串缺少 `orjson`——添加 import。`uv sync` + `uv build` 已在 Windows Python 3.14.3 上通过验证。相关测试文件 274 通过、6 跳过。 | Python 3.11/3.12/3.13 已在本 fork 达到生命周期终点；上游仍支持 ≥3.11。tomllib 反斜杠问题是 py3.14+ 的严格性变更；shlex 吃反斜杠问题在旧 Python 上也存在但被 Git-Bash 掩盖（P-019 已移除）。 | `requires-python` 调整属 fork 策略，不与上游兼容。各单项 bug 修复（TOML f-string、shlex posix 标志、USERPROFILE 回退）属通用改进，应单独上游化。 **CI 修复（2026-12-08）：** `httptools`、`lz4`、`pilk`、`pyyaml`、`ruamel-yaml-clib`、`zstandard` 没有 Linux cp315 wheel（官方只到 <3.15），`nix/python.nix` 为它们的 sdist 补上构建后端；`cn-desktop` 里的 `mem0ai` 加了“非 Windows ARM64”标记，因为 grpcio（经 qdrant-client 引入）没有 win_arm64 wheel、MSVC arm64 也编不过，Windows arm64 不带 mem0 记忆后端。 |
| **P-049** | `tools/terminal_post_process.py`（新增）、`tools/terminal_command_rewrite.py`（新增）、`tools/rtk_provision.py`（新增）、`tools/terminal_tool.py`、`hermes_constants.py`、`hermes_cli/dep_ensure.py`、`scripts/install.ps1`、`scripts/install.sh`、`scripts/install_coreutils.py`、`tests/tools/test_terminal_post_process.py`（新增）、`tools/file_operations.py`、`tools/tirith_security.py`、`hermes_cli/commands.py`、`tests/tools/test_file_operations.py`、`tests/tools/test_search_error_guard.py`、`tests/tools/test_search_hidden_dirs.py`、`tests/tools/test_tirith_security.py` | **终端输出后处理管线 + rtk (reasoning toolkit) 集成。** (1) 新增 `terminal_post_process.py`：多阶段管线——ANSI 剥离 + `
`→`
` 归一化、重复行去重（单行+多行块模式、可配阈值）、基于行数的头/尾截断加折叠标记、超长输出导出到会话文件、YAML 风格元数据块组装。(2) 新增 `rtk_provision.py`：`rtk` 二进制的运行时检测与路径解析（仿 `_find_rg()` 模式），依次查找 managed tools 目录 → 旧版 `$HERMES_HOME/bin` → PATH，带 `functools.lru_cache`。(3) 新增 `terminal_command_rewrite.py`：Shell 命令感知的重写，为已知的高输出命令（`git`、`cargo`、`npm`、`ls`、`grep`、`cat`、`python`、`docker`、PowerShell cmdlet 等）前置 `rtk`，正确解析 `;`/`&&`/`||`/`|` 分割，尊重引号和 subshell。(4) `terminal_tool.py` 新增 `token_kill`（默认 True）和 `max_lines` 参数；执行前可重写命令通过 rtk，执行后走完整后处理管线（替换了旧的内联 ANSI 剥离 + 字符级截断）。(5) `hermes_constants.py`：新增 `get_managed_tools_dir()` 返回 `<HERMES_HOME>/tools`（兼容旧版 `<HERMES_HOME>/bin` 兜底）。(6) `dep_ensure.py`：将 `rtk` 加入 `_DEP_CHECKS`/`_DEP_DESCRIPTIONS`；重构 `_find_rg()` 和 coreutils 检查使用 `get_managed_tools_dir()` 加旧版兜底。(7) `file_operations.py`/`commands.py`：使用 `_find_rg()` 而非裸 `shutil.which("rg")`，优先使用托管副本。(8) `tirith_security.py`：将自动安装目标从旧版 `$HERMES_HOME/bin/tirith` 迁移到 `get_managed_tools_dir()`，保留向后兼容的 PATH 兜底。(9) `scripts/install.ps1`/`install.sh`：增加 rtk 下载和 `hermes doctor` 检查。(10) `scripts/install_coreutils.py`：使用 `get_managed_tools_dir()` 获取管理工具路径。 | 旧的终端输出处理仅仅是一段 inline ANSI 剥离 + 硬编码的 40%/60% 字符级截断，没有去重、没有行级截断、模型也无法控制输出行数。像 `git log`、`cargo test`、`docker ps`、`npm install` 这样的命令可能产生成千上万行重复输出——模型为每一行重复内容买单。rtk 是一个外部 CLI，能在数据到达 agent 之前原生折叠重复行；后处理管线在 rtk 不可用或禁用时提供第二道防线（去重 + 行截断）。新的 `max_lines` 参数让模型可以指定行数（头+尾加折叠标记），比旧的字节级截断更直观。`get_managed_tools_dir()` 的整合把外部二进制移到了 `<HERMES_HOME>/tools/`（从通用的 `bin/` 迁出），避免污染 PATH 且更易管理。 | 建议上游（通用终端输出品质改进；去重/截断/导出管线是纯 Python 无外部依赖；managed-tools-dir 模式是通用维护改进）。 |

| **P-050 / P-052 / P-054** | `tools/environments/local.py`、`tools/terminal_tool.py`、`agent/prompt_builder.py`、`hermes_cli/config.py`、`hermes_cli/gateway.py`、`tools/environments/base.py`、`scripts/keystroke_diagnostic.py`、`apps/desktop/electron/main.ts`、`apps/desktop/electron/windows-hermes-resolution.test.ts`、`tests/tools/test_shell_resolution.py`、`tests/tools/test_terminal_dynamic_description.py`、`tests/tools/test_local_git_bash_port.py`（新增）、README 文件、网站文档、`skills/autonomous-ai-agents/hermes-agent/SKILL.md`、`FORK_NOTES*.md` | **重新开放 `HERMES_SHELL_TYPE=bash` 作为可选的显式 Windows shell（仅限预装 Git Bash、不自动下载），并逐步加固。** P-050 重新允许 Windows 上的 `HERMES_SHELL_TYPE=bash`：`_resolve_shell()` 用 `_find_bash_posix()` 查找预装 bash 而非抛错；恢复 `_WINDOWS_BASH_SHELL_HINT` 与 bash 分发分支；两个 PowerShell 提示从 5 条扩到 14 条（Verb-Noun cmdlet、.NET 管道、比较/逻辑运算符、字符串引号、splatting、`$LASTEXITCODE`、反引号规避）；桌面端 `findGitBash()` 简化（移除 PortableGit 自动下载候选），预检按配置条件检查 bash（`shell:bash`）或 PowerShell（默认）；README/文档更新（PowerShell 默认，Git Bash 可选 opt-in）。P-052 移植 kimi `bash_tool` 的 win32 对等实现：win32 门控 `fix_bash_command`（POSIX 主机逐字节空操作）、git.exe 发现链（`where.exe git` / `git --exec-path`）作为 `_find_bash` 的**最后**候选源、`_is_git_bash_install` 标记 + `_with_msystem_neutralized`（`export MSYSTEM=; `）让子进程看到空 MSYSTEM 而非 `MINGW64`、`_encode_startup_script`（base64+gzip，为将来交互式 `bash -i` 备好）、macOS bash 候选、以及 `_run_bash` 启动解析出的 `self._shell_path`。P-054 让 Git Bash 缺失/损坏时**回退**到 PowerShell 链路（pwsh → powershell.exe）并告警，不再启动失败：`_resolve_shell()` 的 bash 分支不再让 `_find_bash()` 的 `RuntimeError` 外传；`_detect_shell_for_description()` 仅在真正找到可用 Git Bash 时报告 `"bash"`；桌面预检（`ensureRuntime`）改为告警而非抛错。 | P-019 让 PowerShell 5.1 成为 Windows 唯一 shell 并禁止 `HERMES_SHELL_TYPE=bash`，但本 fork 用户可能仍为 VCS 操作安装 Git for Windows，且部分工作流合法需要 POSIX 语法；以显式 opt-in（不自动下载）重新开放 bash 可在不重引自动安装复杂度的前提下恢复灵活性。P-052 修复了该路径上的 MSYSTEM `MINGW64` 平台误判与漏掉 per-user/choco/scoop/并排安装的问题。P-054 确保过期的 `shell: bash` 配置或未安装/被策略禁用的 Git 优雅降级到始终可用的 PowerShell，而不是卡死整个 terminal 工具。 | 建议上游（用户选择权、无自动下载风险；优雅降级是通用能力） |
| **P-051** | 全仓库——shipped 代码中 269 处文本模式 `subprocess.run/Popen/call/check_call/check_output` 调用点（`agent/coding_context.py`、`agent/system_prompt.py`、`hermes_cli/web_server.py`、`tools/tts_tool.py`、`tools/transcription_tools.py`、`hermes_cli/_subprocess_compat.py`、…）、`tests/test_subprocess_text_pipe_decoding.py`（新增） | **给每一条文本模式子进程管道钉死显式解码——消灭 GBK `_readerthread` UnicodeDecodeError 这一类 bug。** 按约定输出 UTF-8 的子进程（git、gh、rg、python/pip/uv、node/npm、docker、ssh/scp、systemctl、tmux、cosign、codex/claude CLI、hermes 自身、…）钉 `encoding="utf-8", errors="replace"`；输出 OEM/ANSI 代码页的 Windows 原生工具（`tasklist`/`taskkill`/`netstat`/`where`）只钉 `errors="replace"`；三处 `**kwargs` dict 展开点（`_fs_git_branch`、`_run_command_tts`、`_run_command_stt`）在 dict 内补同样钉法；`_subprocess_compat.py` 的 drop-in wrapper 缺 `import subprocess` 的潜在 `NameError` 一并修复。 | zh-CN Windows（cp936、py3.14 无 UTF-8 模式）上 `subprocess.run(..., text=True)` 用 `locale.getpreferredencoding(False)` 包子进程管道；一个 GBK 非法字节（如实 = `E5 AE 9E` 的中间字节 `0xAE`）就会杀死 CPython 的 daemon `_readerthread`，调用方拿到 `stdout is None` 且无任何异常——会话开始的 workspace 快照因此从 system prompt 里静默消失。 | 应上游——逐点钉法与新的 AST 不变式回归测试 OS 无关。相关：c210b9621（slash worker 管道钉法）、P-042、P-019。 |
| **P-062** | `tests/` —— 两轮共 240 个文件：首轮 170（8 个整文件删除、162 个文件编辑）；后续（2026-08-14）70（7 个整文件删除、63 个文件编辑） | **测试套件卫生清理：移除 ad-hoc / magic-mock / 防 LLM 幻觉测试。** 基于仓库自身对 change-detector 测试的禁令（AGENTS.md「Don't write change-detector tests」），通过子代理审查对 1,203 个候选测试文件（63 个强信号 + 39 个中等信号分块）进行三分类：删除 8 个整文件（复制生产逻辑的自我指涉测试、只测第三方库的测试、纯 schema/enum 字面量钉死文件）以及 **162 个文件中的 546 个测试**——包括 change-detector 字面量钉死（模型列表、工具数量、schema 形状、版本/常量冻结）、magic-mock 调用签名钉死、mock 自指同义反复、`inspect.getsource`/AST 源码形状钉死、内联重写生产逻辑而从不调用真实代码的测试、以及批量凑覆盖率的冒烟测试。共删除约 10,467 行；保留 1,033 个文件（行为 / 回归 / 不变量 / E2E 测试）。**后续（2026-08-14）：** 用 AST 分类器重扫全部 2,956 个测试文件，再删除 7 个纯源码形状钉死整文件 + 70 个文件中的 105 个测试（约 3,088 行）——合计 15 个整文件 / 651 个测试 / 约 13,555 行；全套仍可收集（32,902 个测试、0 错误），ruff 干净，每个被编辑文件均重跑通过。审计清单：仓库根目录 `deletion_plan2.json`。 | 测试套件积累了一类测试，其唯一目的是冻结当前值或代码形状，防止编辑代码库的 LLM 静默改动它们。这类测试在任何有意改动时都会失败、徒增维护噪音、且从不验证行为——与仓库「Behavior contracts over snapshots」的原则背道而驰。 | 测试质量清理，非行为补丁——删除标准与 AGENTS.md 自身指引一致，可为上游测试卫生提供参考 |
| **P-063** | `tools/runtime_compat.py`（新增）、`gateway/platforms/webhook_filters.py`、`gateway/run.py`、`gateway/slash_commands.py`、`hermes_cli/main.py`、`hermes_cli/gateway.py`、`hermes_cli/gateway_windows.py`、`hermes_cli/kanban_db.py`、`hermes_cli/relaunch.py`、`hermes_cli/web_server.py`、`hermes_cli/uninstall.py`、`hermes_cli/profiles.py`、`hermes_cli/tools_config.py`、`hermes_cli/codex_runtime_plugin_migration.py`、`tui_gateway/server.py`、`tui_gateway/host_supervisor.py`、`tools/todo_tool.py`、`tools/tts_tool.py`、`tools/mcp_tool.py`、`tools/code_execution_tool.py`、`tools/lazy_deps.py`、`plugins/google_meet/*`、`plugins/memory/{hindsight,mem0}/*`、`skills/productivity/google-workspace/scripts/setup.py`、`tests/` | **把每一个"把 python 当解释器 spawn"的调用点收口到冻结运行时咽喉。** CN 便携桌面 runtime 是 PyInstaller 冻结的 exe，没有独立的 `python.exe`——内部 `sys.executable` 就是 Hermes CLI 本体，`[sys.executable, script.py]` / `[sys.executable, "-m", mod]` / `[sys.executable, "-c", code]` 会变成 `hermes <arg>` 并以 argparse "invalid choice" 死掉。新 `tools/runtime_compat.py` 集中提供 `is_frozen_runtime()`、`hermes_cli_argv()`（冻结下丢掉 `-m hermes_cli.main` 前缀）与 `run_python_script_in_process()`（进程内 `runpy` 运行器，带超时/stdin 捕获，泛化 cron 修复）。每个生产 spawn 点现在：(1) 经 `hermes_cli_argv` 重新调用 CLI（kanban dispatcher、relaunch、dashboard reexec、web-server 分离动作、uninstall、gateway run/restart argv 构造、`gateway_windows` cmd/vbs/argv 构造）；(2) 冻结时进程内运行可信脚本（webhook 路由脚本、todo 校验、NeuTTS 合成、Piper 语音下载）；(3) 需要真 python 时跳过或明确拒绝（MCP stdio watchdog wrapper、execute_code 沙箱、Google Meet bot、Codex 迁移、uv/pip 懒安装、`hermes update`）；(4) TUI slash-worker / compute-host / gateway restart-watch / update-gateway-helper 改走新的隐藏 CLI 子命令（`__slash-worker`、`__compute-host`、`__gateway-restart-watch`、`__update-gateway-helper`）。 | 与 cron 修复同根因（`#whitecat_inspect`）：冻结桌面 runtime 没有独立 python，所有假设 `sys.executable` 是解释器的子进程点在桌面端全挂。只修 cron 会留下 ~30 个同类调用点继续坏。 | 打包 CN 专属（上游不发冻结 exe）；`hermes_cli_argv`/进程内运行器模式通用，可作为 compat helper 上游。 |
| **P-064** | `agent/prompt_builder.py`、`tests/agent/test_prompt_builder.py`、`tests/agent/test_system_prompt.py`、`tests/agent/test_platform_hint_desktop.py` | **压缩并精简 `prompt_builder.py` 中的核心 system prompt 指引。** `HERMES_AGENT_INTRODUCTION`、`HERMES_AGENT_HELP_GUIDANCE`、`MEMORY_GUIDANCE`、`SESSION_SEARCH_GUIDANCE`、`SKILLS_GUIDANCE`、`KANBAN_GUIDANCE`、`TOOL_USE_ENFORCEMENT_GUIDANCE`、`TASK_COMPLETION_GUIDANCE`、`PARALLEL_TOOL_CALL_GUIDANCE`、`OPENAI_MODEL_EXECUTION_GUIDANCE`、`GOOGLE_MODEL_OPERATIONAL_GUIDANCE`、`STEER_CHANNEL_NOTE`、`computer_use_guidance`、`PLATFORM_HINTS` 以及 Windows PowerShell/pwsh shell hint 全部重写为简洁、指令式表述，同时保留原有行为契约。移除冗长的 XML 标签骨架、长篇示例和重复解释；消息平台共用 `_MEDIA_DELIVERY_HINT`。测试从字面短语检查改为行为不变量断言（标题、核心概念），避免微调措辞即失败。 | 过长的 system prompt 消耗 token 并稀释模型注意力；更短的指令在保持同样规则（用行动代替计划、验证、并行独立调用、事实用工具、不伪造、平台媒体投递、PowerShell 语法）的前提下提升信噪比。 | **本线已没有：** 合 v1.0.3 时用了上游的提示词，P-064 的改动在代码里一处不剩。原为：建议上游（通用提示词质量 / token 效率改进） |
| **P-065** | `tools/delegate_tool.py`、`tools/session_search_tool.py`、`tools/code_execution_tool.py`、`tools/terminal_tool.py`、`tools/skill_manager_tool.py`、`tools/memory_tool.py`、`tools/todo_tool.py`、`tools/clarify_tool.py`、`tools/browser_tool.py`、`tools/file_tools.py`、`tools/process_registry.py`、`tools/vision_tools.py`、`tools/tts_tool.py`、`tools/skills_tool.py`、`tools/agent_swarm.py`、`tools/web_tools.py`、`agent/coding_context.py`、`agent/prompt_builder.py` | **第二轮：压缩工具 schema 描述与剩余 system-prompt 块以节省 token。** 工具描述是每次 API 调用最大的固定成本（每个工具都随每次调用发送）——默认 28 个核心工具的总 schema 从 47,535 字符降至 ~29,964（降 37%；描述 25,237→13,330，参数 22,298→16,634）。重点：delegate_task 4002→1458、session_search 3547→1246、execute_code 2454→1559、terminal 2398→1364、skill_manage 1800→1001、memory 1476→884、todo 1299→760、clarify 1185→745；browser/file/vision/process/tts/skills/web 各 −40%。保留所有影响行为的关键事实：调用形态、动态限额（delegate 并发/嵌套深度从配置渲染）、必填参数、何时不用及替代工具、PowerShell/bash 命令映射。system-prompt 块：`CODING_AGENT_GUIDANCE` 2626→1387、`KANBAN_GUIDANCE` 5481→2798、`computer_use_guidance` 815→581、`PLATFORM_HINTS["yuanbao"]` 1072→667。未改任何 schema 结构、handler、函数名或测试文件；动态 schema 机制（delegate_task/execute_code/terminal）保持完好。验证：定向套件全绿（856 passed），完整 `tests/tools` 3,672 passed（4 个 MSYS pathconv 环境类失败在纯净基线同样失败），ruff 干净。 | 延续 P-064：指引常量之后，工具描述是下一个 token 杠杆——每次 API 调用都会重发全部模型工具 schema，减 37% 字符直接降成本并提升信噪比。 | **本线大部分已没有：** 合 v1.0.3 后只剩 `agent/coding_context.py` 里的 `CODING_AGENT_GUIDANCE` 一段，工具描述和其余提示词的压缩都没带过来。原为：建议上游（通用 token 效率改进，无 CN 专属行为） |
| P-080 | .github/workflows/release-runtime.yml, scripts/pin_windows_sqlite.py | Windows 运行时在建 venv 和 PyInstaller 打包前，把 setup-python 自带的 `DLLs\sqlite3.dll`（SQLite 3.50.4）换成 sqlite.org 官方、校验 SHA3 的 3.54.1；Intel macOS 改用 uv 独立版 CPython 3.14.7（与 arm64 相同），因为 setup-python 的 macOS CPython 静态链接 3.50.4。 | P-078 的发布检查发现 cn.22 的 Windows 与 Intel macOS 运行时仍有 WAL 重置损坏缺陷（Core #181）；cn.21 使用相同解释器。 | 中文版发布工具；setup-python 自带 SQLite 3.51.3+ 后可删除。 |
| ~~P-085~~（v0.23.6 删除：官方已等价，image_gen/openai `_named_endpoint` (#83080/#65309/#97928)） | `plugins/image_gen/openai/__init__.py` | OpenAI 生图后端可以接 OpenAI 兼容中转站：`image_gen.openai.base_url` / `key_env`，或 `image_gen.openai.provider: custom:<名称>` 复用已保存自定义渠道的地址和密钥，其次 `OPENAI_BASE_URL`；目录外的 `image_gen.openai.model`（如 `gpt-image-2.5-flare`）原样发送、不带 `quality`。客户端改用只认环境变量代理的 httpx，并清空 `OpenAI-Project` 头。 | 社群反馈（QQ 1 群，2026-12-03）：桌面版配的中转站能聊天，但生图只能打 api.openai.com 的 `gpt-image-2`。 | 上游 3fa2c45bd8 + fc08fdb171 的回移，下次同步后删除。 |
| P-086 | `tui_gateway/server.py`、`hermes_cli/config_defaults.py`、`hermes_cli/auth.py`、`hermes_cli/models.py`、`hermes_cli/setup.py`、`agent/model_metadata.py` | `provider.models` / `provider.probe` 支持 Z.AI 国际版 GLM 编程套餐（`zai-coding-global`）：用 `ZAI_CODING_API_KEY` 从 `https://api.z.ai/api/coding/paas/v4/models` 拉取模型列表，做法与 P-036 的 `zai-coding-cn` 相同。编程套餐探测列表、`zai` 精选列表和上下文表加入 `glm-5.4`（目前仅编程套餐可用；1M 上下文，见 docs.z.ai/guides/llm/glm-5.4）。 | 社群反馈（2026-12-03）：国际版编程套餐 Key 在桌面端测试连接通过，但模型列表和刷新都没有 GLM-5.4；此前只有国内版编程套餐有列表预设。 | 仅 fork（CN 桌面端预设） |
| P-087 | `plugins/platforms/email/adapter.py` | 恢复模块级 `imaplib` / `smtplib` 导入，并用 `try/except ImportError` 包住，运行时缺这两个模块时仍由 `_check_dependencies()` 给出清晰报错。 | 分叉提交 3ce3fe2b15 删掉了这两个导入，但 `connect()` 仍在使用（`imaplib.IMAP4_SSL`、`imaplib.IMAP4.error`、`smtplib.SMTPAuthenticationError`），邮件平台每次连接都报 `NameError: name 'imaplib' is not defined`，被记成 IMAP 连接失败；test_email / test_adapter_connect_classification / test_poller_fd_lifecycle 共 10 个测试失败。 | 仅分叉（上游在模块级导入） |
| P-092 | .github/workflows/release-runtime.yml、scripts/smoke_runtime_plugins.py | 发布门禁，在签名后、上传前对最终产物执行：冻结 runtime 在屏蔽外连的情况下逐个导入 `_internal/plugins` 下的全部插件 manifest（普通插件和平台插件走 `PluginManager`，model-providers 和 memory 用各自加载器的模块名），并要求产物里的插件 manifest 与源码树完全一致。任何导入失败、残留或缺失都让构建失败。同一脚本也能诊断已安装的 runtime（`HERMES_SMOKE_PLUGINS_DIR`、`HERMES_SMOKE_PLUGINS_SOURCE`）。 | Enzo-Win 上的 cn.25 每次启动有 14 个内置插件导入失败（weixin/qqbot/signal/whatsapp_cloud/bluebubbles 平台、session-token、delegation `default`、web-perplexity、meta-ai、lmstudio、solstice、tencent-tokenhub、computer_use/cua、config_backends/remote）。这些是 0.23.0-cn.19 的文件：NSIS 升级只覆盖不删除，把它们留在安装目录的 `bundled-plugins` 里，桌面端每次启动又复制进 runtime；加载失败的内置平台插件会占住同名平台，导致这五个渠道拿不到适配器。安装器清理见桌面端 PR #697。 | 仅 fork（中文版发布工具） |
| P-111 | tools/environments/base.py、tools/environments/local.py、tools/environments/windows_env.py | `_wrap_command` 在 source 会话快照之后，把 `$HERMES_DESKTOP_CLI_DIR`（CN 桌面版导出，即放着当前内置运行时 `hermes` 启动器的 `desktop-bin`）放回 PATH 最前，并去掉其它位置的重复项，避免回写的快照越来越长。只对本地后端生效（`_desktop_cli_dir_for_shell`，Git Bash 下转成 `/c/...` 形式）；远程后端或变量未设置时不改动。Windows 上 `refresh_env_from_registry` 用注册表值整体替换 PATH 时，同样保留这个目录在最前。 | 桌面版自查：登录 shell 快照把 `~/.local/bin`（另一套 Hermes 安装，用自己的 `~/.hermes`）排在 `desktop-bin` 前面，Agent 执行 `hermes config set` 改到了别的安装。与 Hermes-CN-Desktop #744 配套。 | CN 独有（桌面集成）。 |
| ~~P-113~~（v0.23.6 删除：官方已把 Copilot 移出内核改为插件，插件不读 `gh auth token`，见 `hermes_cli/left_core_migration/provider_use.py` `copilot_relogin_notice`） | agent/credential_pool.py | Copilot 自动发现凭据（gh CLI 的 `gh auth token`、`COPILOT_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN`）改为只在 `is_provider_explicitly_configured("copilot")` 时进行，与 anthropic 已有的门槛一致（auth.json 当前提供商、`model.provider`、MoA 槽位或 Copilot 环境变量）。否则不跑 `gh auth token`，也不做令牌交换。 | 桌面版自查：装了 gh CLI 但不用 Copilot 的机器，每次凭据列举都会塞进 Copilot、做令牌交换（重试最长约 35 秒），一天刷 168 条「token exchange degraded」。2026-12-07 Enzo 定：加门槛，没选 Copilot 时模型选择器不显示它可以接受。 | 官方无条件自动发现 Copilot。 |
| P-108 | skills/autonomous-ai-agents/hermes-agent/SKILL.md | 在技能正文前加「在 Hermes 中文社区桌面版里运行时」一节：Tauri 外壳、数据目录用 `$HERMES_HOME` 而不是 `~/.hermes`、`desktop-ui.sqlite`、`desktop-bin/hermes` 启动器及如何用 `command -v hermes` 确认、`runtime/current.json`、不要自行升级内核；介绍桌面形态的那句不再只说 Electron。 | 桌面版自查：Agent 按官方形态（Electron、CDP 9222、`~/.hermes`）理解环境，`hermes config set` 改到了别的安装。 | CN 独有内容。 |
| P-107 | agent/credential_pool.py、agent/image_routing.py、tui_gateway/ws.py、tools/memory_tool.py、tools/skill_manager_tool.py | 清理桌面版自查发现的噪音：Copilot「token exchange degraded」同一来源每进程只警告一次；模型已在 `providers.<p>.models` 下列出、只是没写 `supports_vision` 时，按厂商目录兜底的日志从 WARNING「not listed」改为 INFO「没声明 supports_vision」（真没列出的照旧警告）；对端提前断开导致 ready 帧没送达降为 INFO；`memory` 既没 `action` 也没 `operations` 时直接说缺少 action；`skill_manage` schema 写明新建技能 description 不超过 60 字。 | 桌面版真实日志：没用 Copilot 却一天 168 条 Copilot 警告（gh CLI 令牌被自动发现），切换会话产生 51 条 ws ERROR，已列出的模型被说成「not listed」，`Unknown action 'None'`。 | Copilot 警告官方已重写；厂商目录兜底是 fork 独有；ws ERROR 官方仍在（v0.23.6 ws.py:687）；memory 缺 action 官方已处理（memory_tool.py:275）。 |
| ~~P-106~~（v0.23.6 删除：官方已等价，ae92d198b7 `gateway/shutdown_watchdog.py` TCP fallback (`loop_tick_tcp_port`)） | gateway/shutdown_watchdog.py | `<HERMES_HOME>/state/gateway.loop-tick.<pid>.sock` 超过 `sun_path` 上限（macOS 104 字节、Linux 108）时，`get_loop_tick_socket_path` 改用 `$TMPDIR/hermes-<uid>/lt.<home 的 sha256 前 10 位>.<pid>.sock`（再不行用系统临时目录）。生产端和探测端共用这个函数；清理残留 socket 只匹配同一个 home；目录权限 0700。 | 桌面版自查：桌面版 home 在 `~/Library/Application Support/cn.org.hermesagent.desktop/runtime/hermes-home`，路径约 121 字节，绑定报 `OSError: AF_UNIX path too long`，网关一直没有 loop-tick 存活见证。 | 官方未修（v0.23.6 的 `get_loop_tick_socket_path` 没变，官方测试自己改用短 tmp_path 绕开）。 |
| P-105 | tools/url_safety.py | 移植官方 `security.fake_ip_ranges`：域名的解析结果落在声明的 fake-ip 网段内时放行，预检和连接时检查都生效。字面 IP 的 URL 以及真实内网、回环、链路本地、CGNAT 地址照旧拦截，与它们重叠的声明会被忽略。CN 版没写这个键时默认 `198.18.0.0/15`，写 `[]` 关闭。 | 桌面版自查：Clash/Surge TUN fake-ip 模式下所有公网域名都解析到 198.18.0.0/15，web_extract 拦掉了 `github.com -> 198.18.0.194`。 | 官方 v0.23.6 已有该配置（0f870069ea、e4c00097b4、2837d25259），默认为空；升级时取官方代码，只补回 CN 默认值。 |
| P-104 | model_tools.py | 工具参数只有一个 `arguments` 键、且工具 schema 本身没有 `arguments` 参数时，`handle_function_call` 拆掉这层包装（最多 8 层，支持对象或 JSON 字符串）。 | Desktop #554：部分模型把工具参数包进一层或多层 `arguments`，`command`、`path` 等字段解析为 `None`，terminal / write_file / patch 每次调用都失败。 | 仅 CN 的防御性修复。 |
| P-103 | tools/environments/local.py、tools/environments/powershell_session.py | 探测 PowerShell 7 改用 `-ErrorAction Ignore`；前台、后台包装脚本和持久会话在执行用户命令前先清空 `$Error`。 | Desktop #464：没装 PowerShell 7 时，`Get-Command pwsh -ErrorAction SilentlyContinue` 仍会往 `$Error` 记一条，导致所有纯 cmdlet 命令（`echo`、`Get-Location`、`dir`）在普通 Windows 10/11 上都报退出码 1，模型会把成功的命令当成失败。 | 上游同样受影响（包装脚本相同）。 |
| P-102 | hermes_cli/web_server.py | `_normalize_message_content` 支持列表（图文混排）内容：逐个处理文本段，去掉只含元数据的文本段，其他非字符串内容原样返回。 | Desktop #739：带图片的用户消息以 `\x00json:[...]` 存储，读出来是列表；对它调 `.strip()` 会抛异常，导致整个会话的 `GET /api/sessions/{id}/messages` 返回 500，桌面端显示成空对话。 | 仅 CN（该规范化函数是 CN 分支新增的）。 |
| P-101 | `hermes_cli/model_switch.py`、`tui_gateway/server.py` | 按模型名解析渠道时（`switch_model` 第 d.5 步），`get_compatible_custom_providers` 为 `providers.<key>` 生成的兼容副本（带 `provider_key=<key>`）不再算作第二个渠道。确实有多个渠道声明同一模型时，按以下顺序选择：先按名称或唯一别名匹配会话当前渠道，再看会话当前端点上的候选，最后用调用方传入的 `preferred_providers`（桌面端依次传会话固定的选择、恢复时的覆盖和 `model.provider`）。选中后直接路由到该渠道的标识，让凭据按该渠道显式解析，并记一条 WARNING。没有任何依据时仍然失败，结果带 `ambiguous_providers`，网关据此给出不含命令行参数的提示；回复中途排队的切换也原样发出这条提示，不再加英文前缀。 | 审计证据 C（2026-12-04）：配置里只有一个 `providers.micu`（名称 "Micu"）。回复进行中排队的消息在发送时失败：桌面端用 `config.set model claude-opus-5-5` 重新提交选择，不带 `--provider`；运行中 agent 的渠道是运行时解析出的 `custom`，第 d.5 步同时看到 `micu` 和 `custom:Micu`，报 "Re-run with --provider"，并显示两次。曾尝试改为留在裸 `custom` 上，已放弃：渠道不变时这条路径会从配置重新解析 `custom`，结果落到 OpenRouter 默认端点（401）。 | 去重应提交上游；优先顺序由桌面端决定 |
| P-100 | `tui_gateway/event_envelope.py`（新增）、`tui_gateway/event_replay.py`、`tui_gateway/server.py`、`tui_gateway/methods_prompt.py`、`tui_gateway/methods_session.py`、`tui_gateway/ws.py`、`tui_gateway/entry.py`、`hermes_state_turns.py`（新增）、`hermes_state_common.py`、`hermes_cli/web_routers/sessions.py` | 给桌面端聊天「单一事实源」用的网关事件契约。**与上游一致：**`tui_gateway/event_replay.py` 直接用上游文件（字节上限、缓冲淘汰后序号不回退 #100122），只多写一个 `seq` 的别名 `session_seq`；回复帧的 `payload` 带上游 `stream_segments.py` 的身份（`message.start`：`turn_id`；`message.delta`：`turn_id`/`segment`/`offset`，按 UTF-16 计；`message.interim`：`turn_id`/`segment`）。**CN 独有：**一轮内的每个帧在 `params` 层带 `turn_id`、`message_id`（`<turn_id>:assistant`）和本轮提问的 `client_message_id`；`prompt.submit` 接受 `client_message_id`，并在返回里回显它和 `turn_id`/`message_id`；本轮落库的消息行打上标签（turn_id、message_id、client_message_id、session_seq/seq_epoch/seq_session_id 水位），REST `/api/sessions/{id}/messages` 每行都返回这些键（未知为 None）；失败的轮次（服务商报错、异常、看门狗超时、agent 初始化失败）在终止帧之前写入新表 `turn_failures`，REST 和 `session.history` 带 `include_failed_turns=true` 时返回（状态、error_type、http_status、display_text、可否重试、用户原话）；`session.resume` 接受 `since_seq` / `epoch` / `since_session_id`，在 `result.replay` 里补发漏掉的事件；`gateway.ready` 声明 `cn_event_protocol: 1`。 | 审计 P0-2（2026-12-04）：桌面版 0.9.6 靠文本匹配把实时流和历史拼在一起，回复会重复、失败的轮次刷新后消失；断线重连也拿不回离线期间发出的事件。 | event_replay.py 和 payload 身份字段与上游一致（同步时用上游版本，再补回 `session_seq` 别名）；其余仅分叉 |
| P-109 | tui_gateway/server.py | `message.complete`（正常结束和出错结束两条路径）新增 `turn_usage`：本轮的 input/output/total/cache_read/cache_write/reasoning/calls，等于当前会话计数减去本轮开始时的快照，并带上实际服务本轮的 `provider` 和 `model`。agent 中途被替换或计数变小时取当前值。`usage` 仍是会话累计值。 | 桌面端把累计的 `usage` 当成单轮存下再逐轮相加，n 轮会话被放大成 1+2+…+n 倍（埋点 30 天约 71 万亿 token）；又缺 provider，97% 的行是 `unknown`。 | 可以：通用、只新增字段。 |
| P-112 | — | **已撤回（2026-12-07）**。原为单次 API 调用的 TTFT、断流、错误类别统计，供中转站测评；桌面端测评不做了（D-0060），整体撤回。编号作废，不再复用。 | — | — |
| P-091 | `agent/image_routing.py` | 中转站 provider（如 `micu`）和 models.dev 都查不到某个模型、config.yaml 也没声明时，按模型名找到原厂（claude-* → anthropic、gpt-*/o* → openai、gemini-* → gemini、deepseek-* → deepseek、grok-* → xai），用原厂 models.dev 里同名模型的视觉能力，并只提示一次应在 `providers.<中转站>.models` 里声明。 | Enzo-Win 0.9.6：`micu` 上的 `model.default: claude-opus-5-5` 不在 `providers.micu.models` 里，视觉能力判定为未知，主模型被当成纯文本模型。 | Fork-only |
| P-095 | `tui_gateway/server.py`、`tui_gateway/ws.py`、`tui_gateway/entry.py` | 选择的模型正是正在构建的 agent 所用的模型时，`config.set model` 不再等构建完成（记为待应用，回合开始时处理）；模型、端点、api_mode、凭据都没变时，`_apply_model_switch` 跳过切换，只记录会话选择（同一端点上的 `custom` 与 `custom:<名称>`、同一命令的 `key_cmd` 视为相同）；首个 WS 连接或 stdio 启动时，在后台线程预热首次构建（OpenAI 导入、插件、运行时 provider、工具集和工具定义，含上下文长度探测）。 | 桌面端每次发第一条消息前都会确认一次会话模型。cn.25 上这个调用要等 agent 冷构建完成，再把同一个模型重新应用一遍：Mac Studio 0.9–1.7 秒，Windows 约 2 秒。现在 `config.set` 只要 1–6 毫秒，从发送到请求发出由 1.1–2.2 秒降到约 0.33 秒（有预热时）。 | 仅分叉 |
| P-090 | `tools/registry.py`、`skills/software-development/dogfood/SKILL.md`、`skills/autonomous-ai-agents/computer-use/SKILL.md` | `dogfood` 声明 `requires_toolsets: [browser]`，`computer-use` 声明 `requires_toolsets: [computer_use]`，对应工具集不可用时 skills 清单不再列出它们。`check_fn` 日志去重在 v0.23.6 升级时去掉（Enzo 2026-12-07：日志级别和官方一致）：官方对返回 False 的检查记 INFO（进 agent.log，不进 errors.log），抛异常、超时和核心工具掉线仍记 WARNING。 | Enzo-Win 0.9.6：errors.log 每次 TTL 重新探测都重复同样 18 条工具集不可用警告（772 行中占 378 行）；浏览器和 computer-use 工具没注册时，skills 清单仍然列出 `dogfood` / `computer-use`。 | Fork-only |
| ~~P-093~~（v0.23.6 删除：官方已等价，`set_theme` `layout` replaces apply_layout; result-level hints upstream） | `tools/tool_search.py`、`toolsets.py` | 删掉结果级的 `available_sources`/`hint` 块：它取的是**最后一个**查询的 `hits`，是多查询搜索之前遗留的合并残留，上游 1e86a263ed 已经把兜底提示移到每个查询分组里。`apply_layout` 写进静态的 `desktop_ui` 工具集：`tools/apply_layout_tool.py` 本来就把它注册在这里，但 `resolve_toolset("desktop_ui")` 要等懒加载索引导入该模块后才看得到。 | release/v0.9.0-stable 上 4 个测试失败：test_tool_search / test_tool_search_multiquery（只有最后一个查询落空时也出现结果级兜底）；test_gui_surface_toolsets 单独跑通过，在 test_tui_gateway_server / test_compaction_transcript_order 导入该工具后失败。 | Fork-only（CN 保留按查询分组的来源兜底；上游已把 toolsets 移到 tools/toolsets.py） |
| P-089 | `tools/tool_search.py`、`hermes_cli/config_defaults.py`、`tools/mcp_tool.py` | 新增 `tools.tool_search.listing_max_tools_per_group`（默认 40）：延迟加载工具超过该数量的 MCP 服务器/工具集，在 `tool_search` 描述里只列一行摘要（名称、工具数、工具名里的常见词），即使逐个列名放得下预算也不展开；设为 0 恢复旧行为。`mcp-stderr.log` 的启动标记加上 pid，CLI 启动时再加上 `hermes mcp <子命令>`。 | Enzo-Win 0.9.6（2026-12-05）：278 个工具的 `rea` MCP 服务器在 `tool_search` 描述里被逐个列名（9.7k 字符，每次请求约 2.4k token），延迟加载只省了 schema 没省名字。一分钟内 5 次 `hermes mcp add/test` 在共享日志里看起来像服务器崩溃重启。 | Fork-only |
| P-088 | `tui_gateway/server.py`、`agent/agent_runtime_helpers.py`、`hermes_state.py`、`hermes_cli/web_server.py`、`hermes_cli/web_routers/sessions.py` | 只有真正切换模型（已有助手回复，且模型或端点变了）时才写入 `[System: The active model …]` 标记，并带上切换时刻的时间戳；消息交替修复不再把标记和用户消息合并成一条（发给模型的副本仍会合并）；重写对话时，没有时间戳的行（压缩摘要、旧标记）取相邻两行之间的时间，而不是重写时刻；会话接口对旧版“标记+用户消息”合并行只显示用户消息。 | Enzo-Win、内核 cn.25：桌面端在每个新会话发第一条消息前都会应用一次模型，于是标记排在第一条用户消息前面，交替修复把两者合并成一条没有时间戳的消息；上下文压缩把它和摘要以压缩时刻重新写入，而保留下来的旧消息仍是原来的时间。活动行按 id 读成 01:15 → 01:09 … → 01:15 → 01:09，桌面端按 `createdAt` 排序后消息顺序错乱，标记文字还每轮都发给模型。 | 仅分叉（上游有同样的合并逻辑，可考虑提交上游） |
| P-094 | `tui_gateway/methods_session.py` | 对网关已回收的运行时调用 `session.usage`，返回 `{"needs_resume": true, "session_id": ...}`，不再报 4001 并写 `session-scoped RPC rejected` 警告；其他会话级 RPC 仍然拒绝。`check_fn` 日志降级部分（逐条 DEBUG、每会话一行 INFO 汇总）在 v0.23.6 升级时去掉（Enzo 2026-12-07：和官方一致），抛异常的检查重新记 WARNING，丢失 secret scope 的问题也能看到。 | 2026-12-05 体验审计 P0-6：只有 P-090 时，每次内核启动后的第一轮桌面对话仍往 errors.log 写约 16 条 `check_fn ... returned False` 警告（看板模式关闭、未配置 HA、没有浏览器后端，都是正常配置）；桌面端对已回收会话的 usage 轮询把 gui.log / errors.log 刷满拒绝记录。 | 仅 fork（桌面端 usage 约定） |
| P-096 | `run_agent.py`、`agent/chat_completion_helpers.py`、`agent/conversation_loop.py`、`tui_gateway/server.py` | AIAgent 新增可选属性 `phase_callback(phase, info)` 和 `_emit_phase()`：每次流式请求（chat completions 和 Anthropic）依次报告 `connecting` / `waiting_first_token` / `streaming`；三处重试等待报告 `retrying` / `rate_limited`（attempt、max_attempts、retry_in_s、reason），不经过状态缓冲。TUI 网关按会话绑定它，发出新事件 `turn.phase` `{phase, text, at, ...}`，text 为中文（连接模型中 / 等待首个 token / 重试第 N 次（原因）/ 被限流，X 秒后重试 / 上下文压缩中）；上下文压缩状态也会发 `turn.phase: compacting`。`tool.start` 增加简短的 `description`：模型自带 `description` 参数时用它，否则为常用内置工具生成（`运行 pnpm test`、`读取 x.py`）。旧客户端会忽略这两项。 | 审计：一次长推理回复在正文出现前只有 6 个 `thinking.delta` 帧，首个 token 前约 7–8 秒和被缓冲的重试期间完全没有事件。推理内容本身早已逐块转发（`reasoning.delta`）。 | Fork-only |
| P-097 | `tui_gateway/server.py`、`tui_gateway/methods_session.py` | 给 Desktop 的对话操作：新增 `session.regenerate`（沿用 `/retry` 的回滚路径丢掉最后一轮，含工具调用，并在同一个 RPC 里重新提交原文；含图片的轮次在删除任何内容之前就拒绝；提交失败时把原文交回客户端）；新增 `session.edit`（`prompt.submit` 已确认截断路径的显式包装，可选 `keep_original` 先把编辑前的完整对话复制成分支并关闭其活动 agent）；`session.branch` 新增 `before_row_id` / `through_row_id`，按持久化消息地址分叉；`session.undo` 新增 `turns`，并返回被撤销的用户消息原文，用于预填输入框。 | P2-6：Desktop 需要像 Claude Desktop 那样的重新生成、编辑重发、从第 N 条分叉和撤销；Core 原来只有整段分支、单轮撤销和两步式的 TUI `/retry`。 | Fork-only |
| P-098 | `agent/auxiliary_client.py`、`agent/agent_runtime_helpers.py`、`agent/coding_context.py`、`tools/memory_tool.py`、`tests/conftest.py`、`pyproject.toml`（markers）、`tests/agent/*` | 测试健康第二轮。代码修复：异步辅助客户端保留 keepalive httpx 客户端（只认环境变量代理、按 URL 设置 verify），不再被无条件设置的默认客户端覆盖；没有自带 key 的命名自定义 provider 在同一主机时继承主 key，anthropic_messages 且没有 key 时返回 None——原来占位 key 先赋值，让这两步都成了死代码；memory 工具的单存储描述改写和编程简报的无 `todo` 改写，与被改写的文本共用同一个常量（两处都已悄悄失效）；`sanitize_api_messages` 不再导入 run_agent。测试修复：过期的桩、缺失的 `json` 导入；conftest 里关闭 SessionDB 的 fixture 改用弱引用，GC 释放类用例才能通过。新增 `requires_anthropic` / `requires_mcp` 标记，可选 SDK 缺失时跳过并给出安装提示。 第三轮（tests/tools）：`tools/code_kernel.py` 的读线程遇到 `read1()` 返回非 bytes 时按 EOF 处理（假 proc 是 MagicMock 时 stderr 读线程会空转、抢 GIL，内存涨到 12–24 GB）；conftest 新增 autouse 防护，禁止 `ensure_dependency` 在测试里真的运行安装脚本（下载 agent-browser/Node 会让 tests/tools 卡住），并关闭测试遗留的会话内核；过期测试按现行约定更新（指定的委派命令找不到时直接报错、委派角色由深度决定、放大改为按需开启）；自带 SDK 桩的 fixture 绕过按包元数据判断的懒安装检查；新增 `requires_fal` 标记；真实 profile 重启测试不再启动宿主机上的 Chrome。 | cn.27 集成：tests/agent 有 37 个在 base 上同样失败的用例，导致 tests/agent 无法作为回归门禁。 | Fork-only |

### P-050 / P-052 / P-054：Git Bash 重新开放为显式 Windows opt-in，并逐步加固

**现象 / 需求。** P-019 让 Windows PowerShell 5.1 成为唯一受支持的 Windows shell，并禁止 `HERMES_SHELL_TYPE=bash`。但本 fork 用户可能仍为 VCS 操作安装 Git for Windows，且部分工作流合法需要 POSIX shell 语法。以显式 opt-in（仅预装、不自动下载）重新允许 bash 可恢复灵活性，而不重引自动安装复杂度或 PortableGit 下载。然而 P-019 时代 Git Bash 缺失（或无法启动——Mandatory-ASLR 失败类）时的硬 `RuntimeError`，意味着过期的 `terminal.shell: bash` 配置、未安装 Git for Windows、或被策略禁用的 Git Bash 会直接卡死整个 terminal 工具——尽管 PowerShell 5.1 随每个 Windows 系统自带，且 `auto` 模式本就使用 pwsh → powershell.exe 链路。另外，在重新开放的 bash 路径上，一次性 `bash -c` 的子进程会误判平台（`MSYSTEM=MINGW64`）、Git Bash 发现会漏掉 per-user/choco/scoop/并排安装、`fix_bash_command` 在 POSIX 主机上无条件运行、且 `_run_bash` 可能启动一个与 `_resolve_shell` 所选不同的 bash。

**P-050 做了什么**（重新开放 `HERMES_SHELL_TYPE=bash` 为显式 opt-in）：

1. **`tools/environments/local.py`** — `_resolve_shell()` 用 `_find_bash_posix()` 查找预装 bash，不再抛 `RuntimeError`。
2. **`agent/prompt_builder.py`** — 保留 `_WINDOWS_BASH_SHELL_HINT` 与 `bash` 分发分支；`_WINDOWS_POWERSHELL_SHELL_HINT` 更新为提及 `pwsh_transform` 的自动降级；两个提示从 5 条扩到 14 条（Verb-Noun cmdlet、.NET 管道、比较/逻辑运算符、字符串引号、splatting、`$LASTEXITCODE`、反引号规避）。
3. **`apps/desktop/electron/main.ts`** — `findGitBash()` 简化（移除 PortableGit 自动下载候选）；预检按配置条件检查 bash（`shell:bash`）或 PowerShell（默认）。
4. **测试** — `test_windows_bash_found_returns_bash` 与 `test_windows_bash_not_found_raises_helpful_error` 替代旧的 `test_windows_bash_raises_runtime_error`。
5. **文档** — 所有 README 与网站文档把 PowerShell 描述为默认 shell、Git Bash 为可选 opt-in。跨平台测试修复：`TestCwdHandling` 先查原始 `docker_cwd_source`、`TestExtractImageRefs` 正则扩展支持 Windows 盘符路径 + `os.path.normpath`、3 个测试文件的平台无关路径断言、易闪 Windows 测试标 `xfail(strict=False)`。

**P-052 做了什么**（kimi `bash_tool` win32 对等移植，全部在 `tools/environments/local.py`）：

1. **调用处 win32 门控** — `_wrap_command` 在 `fix_bash_command` 前检查 `sys.platform == "win32"`（POSIX 主机逐字节空操作）；仅当修复器真正改动命令时才记录 `_bash_fix_warnings`。
2. **git.exe 发现链** — `_where_git_executables`（`where.exe git`）、`_git_bash_candidate_from_git_path`（`<gitDir>/../bin/bash.exe`）、`_git_exec_path`（带超时 `git --exec-path`）、`_git_install_root_from_exec_path`（从 `mingw*/libexec/git-core` 上溯）、`_git_bash_candidates_from_exec_path`；接入 `_find_bash` 作为**最后**候选源（env 覆盖 → 托管便携 Git → 已知位置 → PATH 之后）；`where.exe`/`git` 子进程用 `windows_hide_flags()`。
3. **MSYSTEM 中和** — `_is_git_bash_install`（盘符锚定 `<root>/cmd/git.exe` 标记；`bin/bash.exe` 与 `usr/bin/bash.exe` 两种布局；真实 MSYS2 安装永不匹配）+ `_MSYSTEM_NEUTRALIZE_PREFIX = "export MSYSTEM=; "` + `_with_msystem_neutralized`，在 `_wrap_command` 的 win32 分支、bash-fix 之后逐命令应用，让子进程即使快照导出 `MINGW64` 也看到空 `MSYSTEM`。
4. **`_encode_startup_script`** — base64+gzip 自解码单行封装（stdlib `base64`/`gzip`；与 kimi 的 `pybase64` 输出一致）。暂无生产调用者——它是交互式 `bash -i` 引导集的三分之一，为将来的交互式 Git Bash 模式备好。
5. **macOS bash 候选** — `_bash_candidates_macos`（`/opt/homebrew`、`/usr/local`、`/opt/local`）、`_bash_candidates_system`、`_git_bash_for_macos`；`_find_bash_posix` 增加 darwin 分支，优先新 Homebrew/MacPorts bash 而非系统 bash 3.2。Linux 顺序不变。
6. **一致性修复** — `_run_bash` 的 bash 分支启动 `self._shell_path`（环境初始化时解析出的 Git Bash，已含 git.exe 链），不再重新 `_find_bash_posix()`，保证 `init_session` 与实际执行用同一个二进制。

**P-054 做了什么**（Git Bash 缺失/损坏 → 优雅回退 PowerShell）：

1. **`tools/environments/local.py` — `_resolve_shell()`。** `bash` 分支用 `try/except RuntimeError` 包住 `_find_bash()`（Git Bash 未找到、或 ASLR 修复提示类），并通过 `_bash_starts()` 缓存复查把"候选存在但探针全失败"也判为不可用。bash 不可用时记录携带原因的 warning，返回与 `auto` 相同的 `pwsh` → `powershell.exe` 链路。`_find_bash()` 本身不变（对需要硬错误的调用者仍抛错，例如 `_git_bash_bin_dirs` 的 try/except 路径）。
2. **`tools/terminal_tool.py` — `_detect_shell_for_description()`。** bash 模式仅在 `_IS_WINDOWS` 为真 且 `_find_bash()` 返回的路径通过 `_bash_starts()` 时才报告 `"bash"`；否则 `"powershell"`（terminal 实际回退到的 shell）。探测以真实 OS 标志门控，mock `platform.system()` 不会触发真实 bash 搜索。旧的 P-019 过期注释已删除。
3. **`apps/desktop/electron/main.ts` — 预检。** `HERMES_SHELL_TYPE=bash` 且 `findGitBash()` 失败时，`ensureRuntime` 改为 `console.warn` 并继续走 PowerShell 可用性校验（与核心回退一致），不再抛错。
4. **测试。** `test_shell_resolution.py`：`test_windows_bash_found_returns_bash` 增加 `_bash_starts=True` mock；旧的 `test_windows_bash_not_found_raises_helpful_error` 被 `test_windows_bash_missing_falls_back_to_pwsh`、`test_windows_bash_missing_falls_back_to_powershell`、`test_windows_bash_broken_falls_back_to_powershell` 取代。`test_terminal_dynamic_description.py`：新增 `test_detect_windows_explicit_bash_returns_bash_when_found`，原测试改名为 `test_detect_windows_explicit_bash_returns_powershell_when_bash_unavailable`。

**有意未改。** `_find_bash()` 对其直接调用者仍保留 `RuntimeError`（"Git Bash is not found" 与 ASLR 修复提示契约在那里仍有价值）。Windows 上 `auto` 默认不变（本就 PowerShell 优先）。POSIX 行为不变。不新增 Git 自动下载——回退只切换到始终存在的 PowerShell 链路。

**测试情况。** `tests/tools/test_local_git_bash_port.py`（新增，44 个用例：编码往返 + 载荷安全性；`_is_git_bash_install` 布局/标记/盘符锚定；`_with_msystem_neutralized` win32+Git Bash / 非 Git Bash / 非 win32 / None；发现链纯函数 + 子进程 mock；`_find_bash` 接线；macOS darwin 偏好；`_wrap_command` MSYSTEM 接线；`_run_bash` 启动解析出的 shell 路径）与 `tests/tools/test_shell_resolution.py` + `tests/tools/test_terminal_dynamic_description.py`（47 通过），以及相关套件 `test_local_env_windows_msys.py`、`test_find_shell.py`、`test_bash_fix.py`、`test_local_shell_init.py`、`test_process_registry.py`。完整 `tests/tools` 套件：8687 通过、330 跳过（均为平台专属跳过）。编辑的 Python 文件 `ruff check` 干净。

**是否上游？** 建议——显式选中的 shell 缺失时优雅降级是通用能力；PowerShell 随每个 Windows 系统自带，回退始终安全。MSYSTEM 中和、git.exe 发现链、标记检查与 macOS 候选是 kimi 的设计且通用；win32 门控与 `_run_bash` shell 路径一致性是正确性修复。POSIX 或 Git Bash 健康时无行为变化。有意不移植：`_bash_runs`（已被 Hermes 更强的 `_bash_starts` 取代）与 Windows shell 默认策略（刻意分叉）。


### P-062：测试套件卫生清理——移除 ad-hoc / magic-mock / 防 LLM 幻觉测试

**现象 / 需求。** 测试套件积累了一类测试，其唯一目的是冻结当前值或代码形状，防止编辑代码库的 LLM 静默改动它们（"防幻觉"护栏）：精确的模型/命令/工具列表（`assert models == ["gpt-4.1-mini", ...]`）、枚举计数（`len(tools) == 42`）、schema 形状钉死（`"query" in schema["parameters"]["properties"]`）、版本/常量字面量冻结、`inspect.getsource`/AST 源码形状钉死、mock 自指同义反复（`assert x == MagicMock()` 一类）、内联重写生产逻辑却从不调用真实代码的测试、以及批量凑覆盖率的冒烟测试。AGENTS.md 明确禁止这类测试（"Don't write change-detector tests" / "Behavior contracts over snapshots——不要冻结当前值（模型列表、配置版本字面量、枚举计数）"）。它们在任何有意改动时都会失败、从不验证行为、还给每次全量回归增加噪音。

**改动内容**（全部在 `tests/` 内）：

1. **信号扫描**——按 change-detector 信号（schema 形状钉死、字面量列表钉死、版本钉死、`len()==N` 钉死、`assert_called_once_with` 载荷钉死、仅 isinstance/hasattr/is-not-None 检查）对全部 2,257 个测试文件逐文件打分；1,203 个有信号的文件拆成 102 个分块（63 强信号 + 39 中等信号）。
2. **子代理三分类**——每个分块按书面规则（`TEST_TRIAGE_RUBRIC.md`）审查，偏保守（"拿不准就保留"）。保留 1,033 个文件（行为 / 回归 / 不变量 / E2E / 性能测试，含 wire-contract 测试与带 issue 编号的回归复现）。
3. **删除**——**8 个整文件**（复制生产逻辑的自我指涉测试如 `test_step_callback_compat.py`、只测第三方库的测试如 `test_xxhash_migration.py` / `test_process_loop_event_loop_warning.py`、纯 schema/enum 字面量钉死文件如 `test_hindsight_config_schema.py`）以及 **162 个文件中的 546 个测试**（约 10,467 行）。
4. **类感知 AST 删除**——`delete_tests2.py` 仅在类的全部方法都被命中（且类内方法数 > 0）时才整类删除，支持整类目标，并在 verdict 中类名前缀拼写错误时回退到非限定名匹配；删除后折叠多余空行，保存前逐个重新解析校验。

**回归防护。** 全套仍可收集（44,538 个测试）；所有被编辑文件均已重跑：**8,809 通过、398 跳过、0 失败**（覆盖全部 162 个编辑文件）；跨目录 32 文件抽样亦通过（862 通过、0 失败）。被删除模块无跨文件引用，被删除测试名无悬空调用。

**是否可上游？** 删除*标准*与 AGENTS.md 自身指引一致，可为上游测试卫生提供参考；但本次清理本身是 fork 维护动作，不是行为补丁。`deletion_plan.json`（每个被删测试及其原因的审计清单）与 `TEST_TRIAGE_RUBRIC.md`（规则）保留在仓库根目录备查。
**P-062 后续（2026-08-14）。** 继续清理：用 AST 分类器重扫整个 `tests/` 目录（2,956 个文件），由子代理按同一规则对每个命中候选做三分类。删除 **7 个整文件**（全部为源码形状钉死文件：`test_nous_oauth_401_guidance.py`、`test_48031_model_switch_after_auto_reset.py`、`test_adapter_connect_is_reconnect_contract.py`、`test_aiohttp_body_caps.py`、`test_discord_opus.py`、`test_no_shadowed_test_definitions.py`、`test_install_ps1_native_stderr_eap.py`）以及 **70 个文件中的 105 个测试**——`inspect.getsource`/AST/正则源码形状钉死、字面量模型/路由/常量目录钉死、`len()==N` 枚举计数钉死、签名存在性钉死、仅 `hasattr`/`callable` 存在性测试、裸 import 冒烟测试、写了一半的桩测试、以及只测内置函数/Mock 调用的空性能基准。约删除 3,088 行。保留了所有行为 / 回归 / 不变量 / E2E / 不抛异常契约测试（包括 AGENTS.md 认可的 `inspect.signature` 插件兼容契约）。验证：全套仍可收集（32,902 个测试、0 错误）、ruff 对所有改动文件干净、每个被编辑文件均重跑通过。审计清单：仓库根目录 `deletion_plan2.json`；扫描器/规则保留在 `.kimix_cache/test_hygiene/` 下。

### P-049：终端输出后处理管线 + rtk (reasoning toolkit) 集成
**现象。** `git log`、`cargo test`、`npm install`、`docker ps` 或 `ls -R` 等终端命令会输出数千行重复内容——重复的错误行、进度条、状态行——而模型为每一行重复内容支付 token，浪费上下文和 API 预算。旧的管线只是一段内联的 ANSI 剥离 + 硬编码的 40%/60% 字符级头尾截断，完全没有去重功能。也没有 `max_lines` 参数，模型只能通过字节上限控制输出大小。

**改动内容。**

1. **`tools/terminal_post_process.py`（新增）。** 多阶段输出后处理管线：
   - **阶段 1 — `filter_output()`：** 剥离 ANSI 转义序列（Rich 版更彻底），归一化 `\r\n`→`\n` / 孤立的 `\r`→`\n`。
   - **阶段 2 — `_save_original_output()`：** 在破坏性过滤前，将已过滤但未去重的原始输出保存到 `~/.hermes/sessions/<uuid>/terminal_output_original.txt`。
   - **阶段 3 — `_dedup_output()`：** 单行去重（首次出现加注 `"  (N repeats)"`）和多行块去重（贪婪检测连续重复的线块，最多 3 行，例如重复的 `Downloading 45%`→`Downloading 100%` 进度序列）。可配 `_DEFAULT_DEDUP_THRESHOLD=3`。
   - **阶段 4 — `_truncate_lines()`：** 基于行数的头/尾截断，插入 `[... N lines omitted ...]` 折叠标记。保留前 `floor(max_lines/2)` 和后 `ceil(max_lines/2)-1` 行。
   - **阶段 5 — `_token_filter_output()`：** 将上述阶段组合为单一管线，返回结构化 `TerminalOutputResult`，附带元数据标志（`dedup_applied`、`lines_truncated`、`original_path` 等）。当 `rtk` 已处理过去重时跳过去重。
   - **阶段 6 — `_maybe_export_output_async()`：** 输出超过 `_DEFAULT_EXPORT_CHARS`（4096）时导出到 `~/.hermes/sessions/<uuid>/terminal_output_exported.txt`，返回替换消息。
   - **阶段 7 — `_build_session_output_block()`：** 组装 YAML 风格元数据块（task_id、status、exit_code、elapsed_seconds、output、截断标志）供工具结果使用。

2. **`tools/rtk_provision.py`（新增）。** `rtk` 二进制的运行时检测与路径解析——完全仿照 `_find_rg()` 模式：
   - 优先级：托管 `<HERMES_HOME>/tools/rtk` → 旧版 `<HERMES_HOME>/bin/rtk` → `PATH` 通过 `shutil.which`。
   - 每个候选都运行 `rtk --version` 验证可用性。
   - 通过 `functools.lru_cache` 进程级缓存。

3. **`tools/terminal_command_rewrite.py`（新增）。** Shell 命令感知的重写：
   - 维护 `_RTK_KNOWN_COMMANDS`（git、cargo、pytest、npm、pnpm、yarn、docker、kubectl、ls、grep、rg、find、cat、head、tail、python、pip、go、rustc、make、cmake、curl、wget、ps、df、du、netstat、ss、systemctl、journalctl，以及 PowerShell cmdlet 如 Get-ChildItem、Get-Content、Select-String 等）。
   - `_rewrite_shell_segment()`：找到第一个真正的可执行 token（跳过环境变量 `KEY=VALUE` 赋值和 `sudo`），若匹配已知命令列表则前置 `rtk`。
   - `_split_shell_segments()`：正确解析 `;`/`&&`/`||`/`|` 分割，尊重引号、转义和 `$(...)` subshell。
   - Shell 元字符读取始终推进游标，避免 `2>&1` 等重定向在命令重写时卡死 Gateway 事件循环；`tests/tools/test_terminal_command_rewrite.py` 覆盖该回归。
   - 尊重 `RTK_DISABLED=1` 前缀和已经以 `rtk` 开头的命令。

4. **`tools/terminal_tool.py`** — 集成：
   - 新增参数：`token_kill: bool = True`（默认开启）和 `max_lines: Optional[int] = None`。
   - 执行前：当 `token_kill=True` 且 `rtk` 可用时，通过 `_maybe_rewrite_shell_command_with_rtk()` 重写命令；`rtk_rewritten` 标志传给后处理，让去重知道 rtk 已处理。
   - 执行后：旧的内联 ANSI 剥离 + 字符级截断完全被新管线取代（`filter_output` → `_token_filter_output` → `_maybe_export_output_async` → ANSI 双层保护）。
   - 新参数 schema 已加入 `TERMINAL_SCHEMA`。

5. **`hermes_constants.py`** — 新增 `get_managed_tools_dir()`：返回 `<HERMES_HOME>/tools`，对现有安装保留旧版 `<HERMES_HOME>/bin` 兜底。

6. **`hermes_cli/dep_ensure.py`** — 将 `rtk` 加入 `_DEP_CHECKS`/`_DEP_DESCRIPTIONS`；重构 `_find_rg()` 和 coreutils 检查使用新的 `get_managed_tools_dir()` 加旧版兜底（此前硬编码为 `<HERMES_HOME>/bin`）。

7. **安装脚本**（`scripts/install.ps1`、`scripts/install.sh`）：增加从 GitHub releases（`rtk-ai/rtk`，版本 0.43.0）下载 `rtk` 二进制，安装到 managed tools 目录，以及 `hermes doctor` 检查。

8. **伴生改动**（使用新的 `get_managed_tools_dir()` / `_find_rg()` from dep_ensure）：`tools/file_operations.py`（搜索使用 `_find_rg()`）、`tools/tirith_security.py`（自动安装目标迁移到 managed tools 目录）、`hermes_cli/commands.py`（ripgrepy 路径解析）、`scripts/install_coreutils.py`（管理工具路径）。

**测试。** `tests/tools/test_terminal_post_process.py`（新增，约 295 行）覆盖：ANSI 剥离、CR/LF 归一化、单行和块去重（低于阈值、高于阈值、空、单行）、行截断（低于限制、无操作、折叠标记、空、小 max_lines）、完整管线集成（直通、去重开关、rtk_rewritten 跳过、行截断、原始保存、返回类型）、超长导出（低于/超过/恰好等于限制）、原始保存到临时文件、元数据块组装（完整+最小）。现有 terminal/file/search/tirith 测试已更新以覆盖 managed-tools-dir 解析。Ruff 检查通过。

**是否可上游？** 可以——去重/截断/导出管线是纯 Python 无外部依赖；managed-tools-dir 模式（`get_managed_tools_dir()`）是一个通用的维护改进，整合了 Hermes 发现自身下载的二进制文件的方式。rtk 集成（命令重写 + 二进制检测）依赖第三方 CLI（`rtk-ai/rtk`），可作为可选增强提交上游。

## dev-fix 编号对照表

`dev-fix` 在 2026-09-06 分叉后给自己的补丁另编了号，P-062、P-063、P-067..P-075 在那边的含义和这里不同。本线已发的编号不改；dev-fix 的补丁移植过来时在这里重新领号。dev-fix 各编号的去向：

| dev-fix 编号 | dev-fix 上的内容 | 本线 |
|---|---|---|
| P-041（共有） | 等待用户回答、审批、凭据时暂停看门狗（`4a94c472875`、`1572426ab58`） | 有等价提交 `10991b48177`；合 v1.0.3 时丢掉的看门狗本体 cn.4 已补回，等人回应的请求（clarify、审批、sudo、密钥）没结束时暂停计时（见 P-041） |
| P-052（共有） | `bash_fix` 三次升级（`cfad1c22160`、`efbc700345a`、`9a90528c9fc`） | 未移植（待定）；本线仍是 2026-08-11 版 `bash_fix` |
| P-062（第二义） | Moss TTS 插件 | 未移植（待定） |
| P-063（第二义） | Moss 语音转写和后端 API | 未移植（待定）；插件 STT 选择 v1.0.3 上游已有 |
| P-067（第一义） | GLM：探测到的模型和声明的 `models:` 取并集（#193，`2bc898d8174`） | P-136 |
| P-067（第二义）、P-072（第二义） | Desktop 版本探针、`hermes_embedded` | 不移植：`/api/version` 在 `hermes_cli/web_routers/cn_fork.py`；`hermes_embedded` 方案已撤 |
| P-068 | Python 上限放到 3.15 | 本线已有（`requires-python <3.16`） |
| P-069 | 每进程一个 state.db 写者 | v1.0.3 上游已有（`open_persistence`） |
| P-070 | 不激活为别的解释器建的依赖环境 | v1.0.3 上游已有（`pm/environments.py`） |
| P-071 | PM 工具链升到 Python 3.15.2 | 本线已有；符号链接目标摘要统一斜杠那部分未移植（待定） |
| P-072（第一义） | 2026-11-16 整合迁移 | 大多本线已有或上游已有；中文 Windows 时间戳那项未移植（待定） |
| P-073 | terminal 按调用选 shell（`bash` \| `pwsh`） | 未移植（待定） |
| P-074 | 提示词审计压缩 | 未移植（待定） |
| P-075 | shell 默认 `auto`，按命令选 | 未移植（待定；依赖 P-073） |
| 无 | `468dee0f4a1`（Windows 测试尾巴） | P-130（skill_lock）、P-131（后台 Git Bash 改写）；其余未移植 |
| 无 | `598966c768e`（`MSG_DONTWAIT`） | P-132 |
| 无 | `34b3c92c800`（15 个 tracker 问题，其中有 #254 cua-driver 控制台窗口、#266 适配器清理时的 `CancelledError`、#130 微信 `getUploadUrl` 的 token） | P-133（#254）、P-134（#266）、P-135（#130）；其余问题未移植 |
| 无 | `8b5a63e5ece`（`.gitignore` 的 `build/`） | 已移植，不编号（改成 `/build/`；原规则本来就是本仓库加的） |
| 无 | `34b3c92c800`（#262 浏览补表的时间预算），连同 `d0cc94523ed` 里 `_apply_additive_schema` 的那一段 | P-138 |

## 发布和维护支撑

这些不是运行时行为补丁，但属于 fork 维护能力：

| 范围 | 目标文件 | 做了什么 |
|---|---|---|
| 上游同步 | `scripts/sync-upstream.sh`, `.github/workflows/upstream-watch.yml`, `MAINTAINING.md` | 固化“临时同步分支 + PR 回 main”的同步流程，避免直接在 `main` 合上游 |
| managed runtime | `.github/workflows/release-runtime.yml`, `scripts/sign_runtime_manifest.py`, `docs/RUNTIME_RELEASES.md` | 构建 PyInstaller runtime，签名 manifest，并发布给 desktop 下载 |

## 补丁详情

### P-047：CLI 委派事件——可视化 Claude Code / Codex 交接

**症状 / 需求。** hermes 经 `claude-code` / `codex` 技能把编码任务交给外部 CLI，实际形态是 `terminal` 工具跑 `claude -p …` / `codex exec …`。在事件流上这只是一次匿名工具调用：`tool.start` 只有 80 字符截断预览，`tool.complete` 才有全量命令与最终输出。UI 无法可靠判定"这是一次委派"，前台运行期间完全无输出可看，`--resume` 所需的 session_id、轮数、成本也只能各客户端自行脆弱解析。

**改动。**
- `tui_gateway/cli_delegation.py`（新增）：纯函数分类器（`classify_cli_delegation` → `DelegationSpec{agent, mode, prompt_excerpt, workdir, flags}`）；Claude stream-json 与 Codex 两代 JSON 形态的归一化解析；`DelegationTracker` 单例负责生命周期 + 惰性 watcher daemon 线程。
- `tui_gateway/server.py` 四处接线：`_on_tool_start` 分类命中发 `delegation.cli.started`（与 `tool.start` 同 `_tool_progress_enabled` 门控）；`_on_tool_complete` 前台直接终态（从 terminal 输出解析结果对象）、后台绑定 `process_registry` 会话；`_emit_agent_terminal_output` 加第二个 sink 消费者喂 tracker；`_wire_agent_terminal_output` 装配 tracker（`emit=_emit`、`is_alive=sid in _sessions`）。
- 事件：`started`（`delegation_id == tool_call_id`、agent、mode、execution、脱敏命令 ≤2000、prompt 摘录 ≤200、workdir、flags）→ `output`（仅后台：500ms 合并 `chunk` ≤4KB（ANSI 剥离+脱敏）、每委派累计 256KB 后仅发归一化 `events[]`（≤20/次）并标 `truncated`）→ `completed`（`status ∈ completed|failed|killed|lost`、exit_code、时长、脱敏 `output_tail` ≤4KB、解析后 `result`）。不设单独 failed 事件——终态一个原子 payload。
- 技能：claude-code 2.3.0 新增「Hermes background + streaming」小节（>30s 任务优先 `--output-format stream-json --verbose --include-partial-messages` + `background=true, notify_on_complete=true`，短任务前台 `--output-format json`）及两条 Rules（结构化输出、保留 `session_id`）；codex 1.1.0 后台示例加 `--json`（"if supported" 措辞对冲版本差异）+ `notify_on_complete=true`。
- 清理：死会话条目静默清扫；6 小时过期发 `lost`；无绑定委派时 watcher 线程自动退出。

**兼容性。** 纯增量事件类型——ui-tui 的 `asGatewayEvent` 只要求 `.type` 且按已知类型分发；CN 桌面端 `parseGatewayEvent` 对未知事件回退 `RawGatewayEvent`；上游 `apps/desktop` 忽略未知类型。非目标已登记：tmux 交互式委派（无稳定进程可绑）保持普通工具卡；`process(action="submit")` 输入不回显。

**测试。** `test_cli_delegation_classifier.py`（表驱动 fixture，与桌面仓字面共享）、`test_cli_delegation_events.py`（接线行为：前台两拍、后台绑定、blocked 直接 failed、非委派静默、门控关闭静默）、`test_cli_delegation_stream.py`（跨 chunk 半行拼接、上限、ANSI 剥离、退出状态映射、进程消失、死会话清扫、过期）。

**可否上游？** 或可——事件与客户端无关，价值取决于上游桌面端何时有委派视图。与 `Hermes-CN-Desktop/web/src/lib/cli-delegation.test.ts` 的 fixture 镜像必须同步维护。

---

### P-041：修复 Windows 桌面端 `write_file` → `terminal` 卡死回合

**现象**（Windows 桌面端）：助手先发出一个没有前导正文的 `write_file` 工具调用，该工具很快完成后模型又发出第二个工具调用（`terminal`）。UI 显示"正在运行终端命令"并伴随思考中指示器，始终不产生最终助手消息；用户发送 `again` 也无法恢复。

**根因**：桌面端流状态机由 `message.start` 初始化，期望收到 `message.delta` 文本或最终的 `message.complete`。纯工具调用的助手消息两者都不提供：`message.start` 之后第一个实质性事件是 `tool.start`。缺少显式边界时，合并后的助手消息从第一个 `tool.start` 起一直 `pending` 到最终 `message.complete`。如果后续任何事件延迟或乱序，UI 没有可恢复的清晰节点。另一诱因是核心循环在工具执行前会 flush `stream_delta_callback(None)`，但网关只设置了 `_stream_callback`，该 flush 对网关无效；若两者接在一起，`None` 增量会被误发为 `message.delta {text: null}`。

**改动**：
- `agent/agent_init.py`、`agent/conversation_loop.py`：新增 `tool_calls_committed_callback` 参数；在追加工具调用助手消息后、执行工具前调用。
- `tui_gateway/server.py`：把回调接到 `assistant.tool_calls_committed` 事件（携带 role、finish_reason、tool_call_ids、has_content）；在 `_stream` 中过滤 `None` 增量；新增按会话事件追踪（`gateway.event_trace`）到 `~/.hermes/logs/tui_gateway_events.log`，以及回合不活动看门狗（`gateway.turn_watchdog_seconds`，默认 600 秒），超时后 emit `error` 并释放 `session["running"]`。
- `apps/desktop/src/app/session/hooks/use-message-stream/gateway-event.ts`：处理 `assistant.tool_calls_committed`，flush 队列增量并把 `sawAssistantPayload` 标为 true、`awaitingResponse` 标为 false。
- `apps/desktop/src/lib/chat-messages.ts`：强化 `findToolPartIndex`，仅在 stable id 匹配且工具名也匹配时才复用 pending 行。
- `hermes_cli/config.py`：登记新的 `gateway.event_trace` 与 `gateway.turn_watchdog_seconds` 配置项。
- **1.0 线（cn.4）**：合 v0.23.6 时看门狗丢了（官方把 `clarify` 改成服务端向客户端的请求，原来的暂停挂点没了）。现在补回为 `tui_gateway/turn_watchdog.py`，在 `tui_gateway/prompt_turn.py::_invoke_agent` 里围着 `agent.run_conversation` 启停。和 cn.27 的区别：空闲时钟用 agent 的 `get_activity_summary()["seconds_since_activity"]`，并扣掉主机睡眠时间（和官方 `gateway.run._watch_gateway_turn_inactivity` 一样），因为 1.0 的用量 ticker 定时发帧，按发帧计时永远不会超时；除窗口读取（`preview.read`、`preview.act`、`terminal.read`、`window.read`）外，只要有服务端请求在等人回答就暂停，回答后重新给满一个窗口；`gateway.turn_watchdog_seconds: 0` 真正关闭（cn.27 会退回 600）。超时后和 cn.27 一样：记录失败（P-100，`turn_timeout`）、发 `error`、释放会话、中断 agent。测试见 `tests/tui_gateway/test_turn_watchdog.py`；原先跳过的 `test_turn_watchdog_pauses_for_clarify_then_rearms`（依赖已删除的 `_block` 登记表）已删除。
- 测试：`tests/run_agent/test_tool_call_streaming_convergence.py`、`tests/tui_gateway/test_tool_call_committed_event.py`，并在 `apps/desktop/src/lib/chat-messages.test.ts` 新增用例。

**是否可上游？** 是。该事件通用，匹配强化修复了所有消费网关事件流的客户端在纯工具调用回合上的状态机缺口。

---

### P-026：桌面托管运行时收敛第三方缓存到 HERMES_HOME

**现象**（Windows 桌面）：用户把 CN 桌面装到 D 盘以躲开快满的 C 盘，但 C 盘仍持续增长。桌面端自身的运行时树已经收敛，但内核引入的 Python 库仍把缓存散落在 C 盘的用户主目录里。

**根因**：huggingface/transformers、torch、tiktoken、matplotlib、nltk、playwright 在未设置各自环境变量时，默认把缓存写到用户主目录（`~/.cache/...`、`%USERPROFILE%\...`），而托管运行时从未设置它们——于是无论装到哪个盘，这些缓存都逃逸出收敛根。当前运行时里真实可达的命中是 tiktoken（`hermes_cli/tools_config.py`）和 transformers tokenizer（`trajectory_compressor.py`）；playwright 已在 `browser_tool.py` 里自收敛，但只作用于其子进程环境，并非进程级。

**修复**：`hermes_constants.configure_managed_runtime_caches()` 用 `setdefault` 把 `HF_HOME`、`HUGGINGFACE_HUB_CACHE`、`TORCH_HOME`、`TIKTOKEN_CACHE_DIR`、`MPLCONFIGDIR`、`NLTK_DATA`、`PLAYWRIGHT_BROWSERS_PATH` 指向 `<HERMES_HOME>/cache/<tool>`；仅当 `TMPDIR/TEMP/TMP` 都未设置时，再把它们指向 `<HERMES_HOME>/cache/tmp`。由于桌面端把 `HERMES_HOME` 设在其收敛的 `runtime_root()` 下（全新 Windows 安装时锚定到安装目录——见 Hermes-CN-Desktop），这些缓存随之落到所选盘。函数以 `HERMES_DESKTOP_MANAGED=1` 门控并使用 `setdefault`，因此独立 CLI 安装保留其共享 `~/.cache`（不触发重新下载），用户显式设置的值始终优先。挂在 `hermes_bootstrap`（每个入口最先 import）里，确保早于 transformers/tiktoken/playwright 加载。

**测试**：`tests/test_managed_runtime_caches.py`——未设 `HERMES_DESKTOP_MANAGED` 时无操作；托管时把缓存变量设到 HERMES_HOME 下；`setdefault` 不覆盖已有值；已配置临时目录时不动它。

### P-001：provider dict/list 不一致修复

这个补丁已被上游等价修复，本 fork 不再携带。当前 `_apply_model_switch` 中 `user_provs = cfg.get("providers")` 已能处理所需配置形态。

---

### P-002：`POST /api/upload`

**现象**：desktop 或 web composer 拖拽上传文件时，请求 `/api/upload` 返回 404。

**原因**：上游曾经加入过 dashboard 附件上传接口，后来又移除；desktop 仍需要这个能力。

**改动**：增加 FastAPI handler，接收 multipart `file` 和 `session_id`，写入 `~/.hermes/sessions/<id>/attachments/`，返回 `{ok, filename, path, size, mime_type}`。文件名冲突复用上游 `_next_unique_path`。

**风险和约束**：
- 走 dashboard session token 鉴权。
- 只写入指定 session 的 attachments 目录。
- 不覆盖已有文件。
- 不做会触发执行语义的 content-type 处理。

**是否上游**：可以考虑，但需要先确认上游当初移除该接口的原因。

---

### P-003：去掉 `/api/ws` 的 embedded TUI 门禁

**现象**：desktop 运行 `hermes dashboard --no-open` 时，`/api/ws` upgrade 会被关闭，聊天不可用。

**原因**：上游的 `_DASHBOARD_EMBEDDED_CHAT_ENABLED` 只在 `hermes dashboard --tui` 模式下打开。desktop 是 headless dashboard + 独立 UI，不会启用这个标志。

**改动**：移除 `/api/ws` 对 `_DASHBOARD_EMBEDDED_CHAT_ENABLED` 的检查。接口仍受 session token 和 loopback host 约束。

**风险和约束**：持有同源 session token 的 Web UI 可以在非 `--tui` 模式访问 gateway。这和 `/api/pty`、`/api/pub`、`/api/events` 的安全边界一致。

**是否上游**：建议上游。当前门禁会阻断合法的外部 Web UI 用法。

**v0.16.0 同步更新**：上游 #38591 现在默认开启 embedded chat(`_DASHBOARD_EMBEDDED_CHAT_ENABLED` 默认 `True`)并移除了 dashboard 的 `--tui` 标志,原始现象默认不再出现。fork 仍保留 `/api/ws` 上的显式去门禁,以便即使将来 embedded chat 被关闭,gateway RPC 通道(v2 web UI / 桌面端使用)仍可达。

---

### P-004：`GET /api/fs/list`

**现象**：web 工作区选择器没有目录浏览能力，只能退化为 `window.prompt()` 让用户输入路径。

**原因**：纯 Web UI 无法调用系统文件夹选择对话框；上游 dashboard 也没有文件夹浏览 API。

**改动**：增加 `GET /api/fs/list?path=<dir>&include_hidden=<bool>`，返回 `{path, parent, home, entries: [{name, path, is_dir}]}`。

路径处理规则：
- 支持 `~` 展开。
- 使用 `Path.resolve(strict=False)` 折叠 `..`。
- 限制在用户 home 子树内。
- 响应最多 5000 项。
- 默认隐藏隐藏文件。

**风险和约束**：这是目录枚举接口，因此必须保留 token 鉴权、home 子树限制和大目录上限。

**是否上游**：取决于上游是否希望 browser-only Web UI 成为一等场景。

---

### P-005：`GET /api/mcp-servers`

**现象**：desktop 健康检查需要知道 MCP server 总数和启用数，但不应读取完整 MCP 配置。

**原因**：MCP 配置中的 `command`、`args`、`env` 可能包含敏感信息。上游没有只读摘要接口。

**改动**：返回 `{summary: {total, enabled}, servers: [{name, enabled}]}`，刻意不返回 `command`、`args`、`env`。

**风险和约束**：只读摘要，风险低。必须继续避免暴露密钥和启动参数。

**是否上游**：建议上游，其他 dashboard frontend 也会用到。

---

### P-006：CN provider 的 `OPTIONAL_ENV_VARS`

**现象**：desktop 模型设置页列出 CN provider，但 env 面板没有对应 `*_API_KEY` 输入项。

**原因**：上游 metadata 主要覆盖 OpenAI、Anthropic、Google、DeepSeek 等全球 provider。

**改动**：为 ARK、QIANFAN、HUNYUAN、SILICONFLOW、MODELSCOPE、AI302、COMPSHARE 等注册 provider 类环境变量，并补充中文说明和官方文档链接。

**风险和约束**：设置页会多出一批高级 provider 配置项，不改变现有解析逻辑。

**是否上游**：部分 provider 也许可以单独上游，但整体是 CN 专属。

---

### P-007：gateway WS dispatch 异常可观测性

**现象**：前端偶发只显示 “WebSocket closed”，后端没有足够上下文定位 dispatch 异常。

**原因**：`tui_gateway/ws.py` 中 dispatch/write 发生异常时会跳出循环并关闭连接，客户端只能看到连接断开。

**改动**：
- 包裹 `server.dispatch` 和 `transport.write_async`。
- 将 traceback 写入 `~/.hermes/logs/dispatch_exceptions.log`。
- 返回 JSON-RPC error（code `-32000`）。
- 保持连接继续可用。

**风险和约束**：异常日志会增长；客户端应把 `-32000` 视为通用服务端错误。

**是否上游**：强烈建议。正常路径行为不变，主要提升诊断能力。

---

### P-008：`GET/PUT /api/profiles/active`

**现象**：desktop profile 切换器需要读取和设置 sticky active profile。

**原因**：上游有 profile 列表、创建、删除、重命名、SOUL 读写，但没有对 `~/.hermes/active_profile` 的 HTTP getter/setter。

**改动**：
- `GET /api/profiles/active` 返回 `{name}`，文件不存在时返回 `default`。
- `PUT /api/profiles/active` 接收 `{name}` 并写入 sticky 设置。

**风险和约束**：该接口只影响下次启动默认 profile，不改变当前 dashboard 进程正在使用的 `HERMES_HOME`。desktop 需要提示用户重启。

**Desktop 托管的命名档案→默认档案重启修复**：Desktop 为保证失败可恢复，会先启动替换 dashboard，确认就绪后才清除 `active_profile`。旧逻辑在替换进程启动时读取这个尚未清除的 sticky 文件，把 Desktop 显式传入的根 `HERMES_HOME` 又改回 `profiles/<旧档案>`。现在当 `HERMES_DESKTOP_MANAGED=1` 且没有显式 `--profile` 时，`_apply_profile_override()` 以 Desktop 传入的 `HERMES_HOME` 为准；显式 `--profile` 仍然优先，独立 CLI/systemd 的 sticky 行为不变。回归覆盖见 `tests/hermes_cli/test_apply_profile_override.py`。

**是否上游**：建议上游，属于明显的 API 对称性缺口。

---

### P-009：SSE+POST gateway transport —— **已弃用**

> **弃用说明（2026-06-09）**：桌面端自 0.4 起已切换到 runtime 原生的
> `/api/ws` JSON-RPC WebSocket（与官方 Electron 桌面端 `apps/desktop` 同一
> transport）——SSE+POST 路径无心跳、每个 RPC 一次 HTTP 往返、异步 ack 拆分
> 导致在途回合脆弱。**这两个端点必须保留**到 ≤ 0.3.x 旧外壳 EOL：Tauri 外壳
> 没有自更新，而 runtime 会在其下热更新，新 runtime 必须继续服务旧外壳。
> `/api/v2/events` 每次连接会打一条弃用日志，便于在移除前从 runtime 日志
> 量化残留用量。

**现象**：desktop 需要稳定、浏览器友好的流式 transport。只依赖 `/api/ws` 时，桌面壳和网络环境下的故障更难诊断。

**原因**：上游 gateway 主要通过 WebSocket 暴露。desktop 希望服务端到客户端走 EventSource，客户端到服务端走普通 HTTP POST。

**改动**：
- 增加 `GET /api/v2/events` 推送 SSE frame。
- 增加 `POST /api/v2/rpc` 发送 gateway JSON-RPC 请求。
- 增加 `tui_gateway/sse.py` transport 实现。

**风险和约束**：新增一个经过鉴权的 gateway transport 面。鉴权应继续复用 dashboard session token。

**是否上游**：可以考虑。它对 browser-hosted dashboard 和桌面壳有价值，但会扩大上游需要维护的 transport 矩阵。

---

### P-010：`LONGCAT_API_KEY`

**现象**：CN 模型设置包含 LongCat，但 env metadata 没有 `LONGCAT_API_KEY`。

**原因**：上游 provider metadata 未覆盖 LongCat。

**改动**：将 `LONGCAT_API_KEY` 加入 `OPTIONAL_ENV_VARS`。

**风险和约束**：设置页多一个 provider credential 输入项。

**是否上游**：只有在上游正式支持 LongCat 时才适合提交。

---

### P-011：模型过滤和 provider probe

**现象**：desktop 需要按 provider slug 过滤模型选择器，并在不启动完整 agent turn 的情况下轻量探测 provider。

**原因**：上游 `model.options` 返回较宽泛的选项；没有专用的 provider 探测 RPC。

**改动**：
- `model.options` 增加 `slug_filter`。
- 增加 `provider.probe` gateway RPC。

**风险和约束**：`provider.probe` 不应返回密钥、原始配置或敏感错误细节。

**是否上游**：可以考虑，但需要先审定 probe 的返回结构和错误语义。

---

### P-012：`_model_flow_anthropic()` 支持可选自定义 `base_url`

**现象**：在交互式添加 Anthropic 模型时，代码无条件执行 `model.pop("base_url", None)`，导致任何预配置或期望的自定义 `base_url` 被静默丢弃。

**原因**：`_model_flow_anthropic()` 原本假设所有 Anthropic 请求都应走官方 `https://api.anthropic.com`，未考虑使用兼容代理、OpenRouter 或私有端点的场景。

**改动**：
- 移除无条件的 `model.pop("base_url", None)`。
- 在模型选择后增加交互式提示，显示当前 `base_url`（默认 `https://api.anthropic.com`）。
- 用户输入自定义地址则保存到 `model["base_url"]`。
- 用户直接回车则保留已有 `base_url`；仅在原本不存在时才将其移除，让运行时回退到硬编码的官方地址。

**风险和约束**：无。`runtime_provider.py` 对 `anthropic` provider 已使用 `model_cfg.get("base_url")` 读取配置，无需额外运行时改动。

**是否上游**：建议上游。该改动向后兼容，且能支持合法的第三方 Anthropic 兼容端点场景。

---

### P-013：`handle_function_call` 自动修复工具参数键名

**现象**：LLM 发起工具调用时经常使用同义词或拼写错误的参数名（如 `file` 代替 `path`、`cmd` 代替 `command`、`backgroud` 代替 `background`），导致工具层返回 "unknown parameter" 或直接失败。

**原因**：Hermes 的 JSON Schema 较为严格，LLM 对字段名的漂移会直接透传给工具 handler，而 handler 通常不认识这些别名。

**改动**：
- 在 `model_tools.py` 中引入 `repair_tool_arg_keys()` 与 `_repair_nested_args()`。
- 定义全局别名表 `TOOL_FIELD_ALIASES`，覆盖通用、文件、Shell、Web、任务、待办、输入、搜索、记忆、定时任务、技能等多类参数名。
- 定义 `TOOL_SPECIFIC_ALIASES` 实现工具级覆盖（如 `delegate_task` 将 `task` 映射到 `goal` 而非全局的 `prompt`；`cronjob` 将 `command` 映射到 `action`）。
- 当别名表未命中时，使用 `difflib.get_close_matches` 对拼写错误进行模糊匹配。
- 根据 schema 中的 `properties` 与 `items` 定义，递归修复嵌套对象和对象数组内部的键名。
- 提供可选回调钩子 `set_arg_repair_callback`，供外部系统（TUI、ACP）在顶层键名被修复时得到通知。
- 在 `handle_function_call()` 中于 `coerce_tool_args()` 之前调用修复逻辑，因此修复后的键仍会正常经历类型强制转换。
- 新增完整测试 `tests/run_agent/test_repair_tool_arg_keys.py`。

**风险和约束**：极低。该函数是纯键名映射变换，无法识别的键保持原样；模糊匹配仅对长度 ≥4 且相似度 ≥0.75–0.80 的键生效，随机字段不会被误改名。

**是否上游**：建议上游。这是与平台、provider 无关的通用健壮性提升，对所有 Hermes 部署都有价值。

---

### P-014：冻结 desktop runtime 缺失原生 MCP 客户端

**现象**（issue #16）：用户在 `~/.hermes/config.yaml` 正确配置了 `mcp_servers`，MCP server 脚本独立运行正常，但 CN Desktop agent 启动后从不连接它——`agent.log` 中没有任何 MCP 发现/连接日志，工具列表里也没有 `mcp_*` 工具。在宿主机执行 `pip install mcp` 也无济于事。

**根因**：原生 MCP 客户端其实已完整实现（`tools/mcp_tool.py`、`discover_mcp_tools()`），但其 SDK 是只存在于 `[mcp]` extra 的可选依赖。runtime 发布流程当时只安装 `.[web,anthropic]`，因此冻结后的 PyInstaller 产物**没有**打进 `mcp` 包。于是冻结 runtime 内 `_MCP_AVAILABLE` 为 `False`，`discover_mcp_tools()` 仅以 `debug` 级别记录后返回 `[]`——在默认 INFO 日志级别下完全不可见。宿主机的 `pip install mcp` 无关紧要，因为冻结 runtime 自带独立解释器和依赖。

**改动内容**：
- `release-runtime.yml`：把 `mcp` SDK 打进产物（安装入口后并入 `cn-desktop` extra，见 P-015），PyInstaller 增加 `--collect-submodules mcp` 与 `--copy-metadata mcp`，并扩展校验步骤——若缺少 `mcp-*.dist-info` 则直接让构建失败（防止再次悄悄回归）。
- `tools/mcp_tool.py`：当已配置 `mcp_servers` 但 SDK 不可用时，`discover_mcp_tools()` 改为输出一次 `WARNING`（“mcp_servers are configured but the MCP SDK is not available …”），而非静默的 debug。未配置 MCP 的用户仍走安静的 debug 分支。
- `hermes_cli/config.py`：把 `mcp_servers` 加入 `_KNOWN_ROOT_KEYS`，让根级 schema 文档保持准确。
- `docs/RUNTIME_RELEASES.md`：将 MCP 列为 runtime 必备依赖，并更新手动 dry-run 命令。
- `tests/tools/test_mcp_tool.py`：覆盖“已配置则告警 / 未配置则安静 / 仅告警一次”三种行为。

**风险和约束**：冻结 runtime 体积增加 `mcp` SDK 及其传递依赖（`anyio`/`httpx-sse`/`sse-starlette`，均已随 `web`/`anthropic` 存在）。对已包含 `[mcp]` extra 的源码安装无行为变化。

**是否上游**：打包改动是 CN runtime 特有（上游不构建这些 PyInstaller 产物）；`mcp_tool.py` 的诊断日志与 `mcp_servers` 根键属于通用改进，值得上游。

---

### P-015：冻结 desktop runtime 缺失 IM 平台后端

**现象**：桌面用户正确填了飞书 App ID/Secret 到 `.env`，在 `config.yaml` 加了飞书平台，网关进程也在跑——但就是连不上飞书；打包应用内 `lark-oapi`"无法安装"。钉钉、企业微信、微信同理。

**根因**：和 P-014 完全同源，只是范围更广。IM 适配器（`gateway/platforms/feishu.py`、`dingtalk.py`、`wecom*.py`、`weixin.py`）都在 `try/except` 里导入 SDK，包缺失时降级为 `*_AVAILABLE = False`。这些 SDK 只存在于可选 extra（`[feishu]`→`lark-oapi`、`[dingtalk]`→`dingtalk-stream`+`alibabacloud-*`、`[wecom]`→`defusedxml`；微信**没有** extra，需要 `aiohttp`/`qrcode`/`cryptography`）。`[all]` 的策略故意排除它们，因为它们能通过 `tools/lazy_deps.py` 懒安装——但**冻结的 PyInstaller 二进制里懒安装根本跑不了**（没有可用 pip），而 desktop runtime 当时只装了 `.[web,anthropic,mcp]`，于是一个都没带。用户在宿主机执行的 `pip install lark-oapi` 写进的是系统 Python，冻结 runtime 从不使用。

**改动内容**：
- `pyproject.toml`：新增 `cn-desktop` 聚合 extra，列出冻结 runtime 必须预打包的所有后端——`web`、`anthropic`、`mcp`、`feishu`、`dingtalk`、`wecom`，外加微信用的 `aiohttp`/`qrcode`/`cryptography`（pin 与现有 extra 对齐）。这是"桌面端打包什么"的单一事实来源，刻意区别于 `[all]` 的懒安装策略。
- `release-runtime.yml`：安装 `.[cn-desktop]`；为 `lark_oapi`、`dingtalk_stream`、`alibabacloud_dingtalk`（+`alibabacloud_tea_openapi`/`alibabacloud_tea_util`）、`aiohttp`、`qrcode` 增加 `--collect-submodules`/`--copy-metadata`；新增**构建环境 import 冒烟**——逐个 import 适配器并断言其 `*_AVAILABLE` 为 True（缺依赖立即失败）；并把校验步骤推广为断言每个打包后端的 `dist-info` 都在冻结产物里。
- `docs/RUNTIME_RELEASES.md`：把 `cn-desktop` extra 记录为"以后新增桌面后端"的入口，并标注 `alibabacloud_*` 收集较脆（首次发版需对真实钉钉机器人做连通冒烟）。
- `uv.lock`：为新 extra 重新生成（`uv lock --check` 通过）。

**风险和约束**：冻结 runtime 体积增加 IM SDK 及其传递依赖（尤其是纯 Python 的 `alibabacloud_*` 链）。它们都是纯 Python、有跨平台 wheel/sdist——不像 `matrix` 的 `python-olm` 需要 C 工具链，那个仍刻意排除。对源码安装无影响。

**是否上游**：否。上游不构建这些 PyInstaller 产物，`cn-desktop` extra 与打包均为 CN runtime 特有。

---

### P-016 / P-019 / P-XXX：PowerShell 原生执行——Git-Bash→PowerShell 迁移 + pwsh 检测

> P-019 完成了 P-016 开启的迁移，移除全部剩余 Git Bash 发现逻辑，只针对 **Windows PowerShell 5.1**（`powershell.exe`）；P-XXX（落地时未编号）其后又在 P-019 之上恢复 pwsh 优先检测。三者合并描述如下。

**现象 / 需求。** Windows 上 agent 硬编码为始终使用 Git Bash。PowerShell 启动更快（`-NoProfile`）、原生处理 Windows 路径（无需 `/c/foo` 翻译）。此外 terminal 工具的静态 `TERMINAL_TOOL_DESCRIPTION` 引用了原生 PowerShell 中不存在的 Linux/bash 命令。上游 `LocalEnvironment` 只支持 bash，因此完全没有 PowerShell 路径。

**P-016 做了什么**（已被 P-019 取代）：

1. **`tools/environments/local.py`** — 新增 `_resolve_shell()`：Windows 上先探测 `pwsh.exe`（PS7），回退到 `powershell.exe`（PS5.1）或 Git Bash。新增 `_run_pwsh()`、`_wrap_command_pwsh()`，覆写 `init_session()`、`_run_bash()`、`_wrap_command()`。支持 `HERMES_SHELL_TYPE` 与 `HERMES_PWSH_PATH`。
2. **`tools/terminal_tool.py`** — 动态描述：`_detect_shell_for_description()` + `_build_dynamic_terminal_description()` 把 Linux/bash 命令引用替换为 PowerShell cmdlet。
3. **`model_tools.py`** — 把 `_shell_fp` 加入 `get_tool_definitions()` 缓存键。
4. **`tools/environments/process_pwsh.py`** — `pwsh_transform()` 把 PS7+ 语法（`?:`、`??`、`&&`、`||`、`?.`、`?[`）降级为 PS5.1 兼容的 `if/else`，带警告传递，让 LLM 获知其 PS7 语法被降级。

**P-019 做了什么**（完成迁移；仅 Windows PowerShell 5.1）：

1. **`tools/environments/local.py`** — 核心 shell 解析：移除 `_find_bash()`（约 130 行，7 策略 + WSL 启动器过滤 + 带死 `_install_git` import 的自动安装），仅对非 Windows 保留最小化 `_find_bash_posix()`。`_find_pwsh_simple` → `_find_powershell()`（就是 `shutil.which("powershell.exe") or "powershell.exe"`——不再探测 `pwsh.exe`）。`_resolve_shell()` 在 Windows 上始终返回 `("powershell", path)`；`HERMES_SHELL_TYPE=bash` 抛 `RuntimeError`；移除 `HERMES_PWSH_PATH` 支持。重命名 `_run_pwsh` → `_run_powershell`、`_wrap_command_pwsh` → `_wrap_command_powershell`。**`pwsh_transform` 改为始终开启**（移除 `if os.path.basename(...).startswith("powershell")` 门）。`_update_cwd`/`_extract_cwd_from_output` 的 MSYS 归一化以 `self._shell_type == "bash"` 门控。
2. **`tools/terminal_tool.py`** — 移除 "Windows Git Bash" 描述分支（死代码）；`_detect_shell_for_description()` 在 Windows 上始终返回 `"powershell"`。
3. **`agent/prompt_builder.py`** — `_WINDOWS_BASH_SHELL_HINT` 换成 `_WINDOWS_POWERSHELL_SHELL_HINT`（PS5.1 语法：`;` 而非 `&&`、`$env:VAR`、无 `?:`/`??`/`?.`）。
4. **`cli.py`** — `_normalize_git_bash_path` → `_normalize_msys_path`。
5. **`apps/desktop/electron/main.cjs`** — `findGitBash()`（约 40 行）换成 `findPowerShell()`（约 15 行）；预检校验 `powershell.exe`。
6. **`scripts/install.ps1`** — 移除 `Install-Git` bash 发现 + `Set-GitBashEnvVar`（约 210 行），简化 `Stage-Git`，增加防御性 `powershell.exe` 检查，去掉全部 `HERMES_GIT_BASH_PATH` 引用。
7. **`hermes_cli/uninstall.py`** — 从环境变量清理中移除 `HERMES_GIT_BASH_PATH`。
8. **`cron/scheduler.py`** — 更新 `.sh`/`.bash` 错误消息（不再提 Git for Windows）。
9. **注释清理** — `tools/environments/base.py`、`tools/file_operations.py`、`tools/browser_tool.py`："Git Bash" → "PowerShell" 或通用 "shell"。
10. **测试** — `test_shell_resolution.py`（重写）、`test_terminal_dynamic_description.py`（移除 bash-on-Windows 测试）、`test_windows_native_support.py`、`test_local_env_windows_msys.py` 更新。
11. **文档** — `windows-native.md`、`environment-variables.md`、`contributing.md` 改为 PowerShell 5.1 描述。
12. **PowerShell UTF-8 编码加固** — `tools/environments/windows_env.py` 新增 `ps_with_utf8()`，前置 `[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $OutputEncoding=[System.Text.Encoding]::UTF8;`；在 `local.py` 的 `pwsh_transform()` 之后调用；仅对 PowerShell 子进程保留 `encoding="utf-8", errors="replace"`（`hermes_cli/claw.py`、`clipboard.py`、`gateway.py`、`managed_uv.py`）；`hermes_bootstrap.py` 把 Windows 控制台代码页设为 CP_UTF8（65001）并提供 `HERMES_DISABLE_WINDOWS_UTF8=1` 逃逸开关；撤销所有非 PowerShell 子进程上的 `encoding="utf-8"`；新增测试（`test_clipboard.py::TestClipboardPowershellEncoding`、`test_local_pwsh_warnings.py::TestRunPowershellUtf8Encoding` / `TestPwshTransformAndUtf8Compose`、`test_windows_encoding.py`、`scripts/verify_windows_utf8.py`）。

**P-XXX 做了什么**（pwsh 优先后续，未编号）：

1. **`tools/environments/local.py`** — 新增 `_find_pwsh()` 多步检测（PATH、ProgramFiles、注册表、LocalAppData）。`_resolve_shell()` 现在优先 pwsh 而非 powershell.exe。`_wrap_command_powershell()` 在原生 pwsh 时跳过 `pwsh_transform`。所有分发点（`init_session`、`_run_bash`、`_wrap_command`、`_update_cwd`、`_extract_cwd_from_output`）同时接受 `"powershell"` 与 `"pwsh"` 类型。
2. **`tools/terminal_tool.py`** — `_detect_shell_for_description()` 探测 pwsh，找到即返回 `"pwsh"`；`_build_dynamic_terminal_description()` 增加 pwsh 变体。
3. **`agent/prompt_builder.py`** — pwsh 可用时使用 `_WINDOWS_PWSH_SHELL_HINT`（无 PS5.1 限制警告）。

**为什么需要**：
- `powershell.exe`（5.1）随每套 Windows 10/11 自带——零安装、零下载。
- 比 Git Bash 启动更快、原生处理 Windows 路径、避免 POSIX 翻译开销。
- P-019 删除约 400 行死代码（7 策略 bash 发现、WSL 启动器过滤、PortableGit 自动安装、`HERMES_GIT_BASH_PATH`、`HERMES_PWSH_PATH`）；agent 在 Windows 上拥有唯一、可预测、始终可用的 shell。P-016 的 `pwsh.exe`（PS7）探测是不必要的复杂度——5.1 全覆盖。
- P-XXX：装了 pwsh 的用户此前白白承受 PS7→PS5.1 转换开销与 PS5.1 限制警告；pwsh 可用时直接使用并完全跳过降级转换。

**风险和约束**：
- `HERMES_SHELL_TYPE=bash` 在 Windows 上抛清晰的 `RuntimeError`（直到 P-050/P-052/P-054 把它重新开放为显式 opt-in——见合并后的 P-050/P-052/P-054 条目）。
- `HERMES_PWSH_PATH` 与 `HERMES_GIT_BASH_PATH` 环境变量不再被识别。
- 所有命令无条件经过 `pwsh_transform`（除非 P-XXX 下原生 pwsh 运行）。
- PowerShell 命令现在能可靠往返非 ASCII 输出（中文、emoji、带重音字符）；非 PowerShell 子进程仍用系统 locale，这是 fork 刻意保持的保守范围。

**是否上游？** 建议。P-019 完成 P-016 开启的迁移，使 Hermes 成为零依赖的 Windows 程序；P-XXX 是通用后续。

**同步说明（2026-06-27，`chore/sync-upstream-20260627`）**：上游会周期性在 `main` 上重新引入 Git Bash 机制。本次同步的 `upstream/main` 恢复了 `tools/environments/local.py` 里的 7 策略 `_find_bash()`、`tools/terminal_tool.py` 里的静态终端描述、以及 `website/docs/developer-guide/contributing.md` 里的 Git-Bash 措辞。同步**重申 P-016/P-019**——保留 fork 的 PowerShell-only 路径，只在上面嫁接上游*独立*的修复：`_find_shell()` 的 POSIX 后台 spawn `$SHELL` 优先（#42203，改调 fork 的 `_find_bash_posix()`）；`start_new_session`；install-dir PATH 可达性；以及 `apps/desktop/electron/main.cjs` 的 no-console-python 助手（`getNoConsoleVenvPython`/`toNoConsolePython`/`applyWindowsNoConsoleSpawnHints`/`unwrapWindowsVenvHermesCommand`）与 fork 的 async 后端解析结合（探测是 `async` 的，fork 的 `await` 是必需的）。未来同步应预期同样的 Git-Bash 漂移并以同样方式解决。

**`cli.py` 分解清理（2026-06-27）**：此前一次同步在 `HermesCLI` 内联留了一大块"从上游 CLI 分解恢复"的方法。上游现在通过 `CLICommandsMixin` / `CLIAgentSetupMixin`（`HermesCLI` 继承）提供这些方法，因此本次同步按 MAINTAINING.md "上游已加等价功能就移除本地 fork 实现"删掉了冗余的内联副本。重新应用到 `cli.py` 的唯一真正 fork 改动是 P-019 的重命名；未使用的 `_new_session_id` 助手（0 调用者）一并删除。

---

### P-017：跨迭代重复工具调用检测（无限循环断路器）

**现象**：在复杂任务（长时间构建、多步骤重构）中，agent 有时会陷入无限循环，跨连续 API 迭代反复调用相同的工具和相同参数——例如反复读取同一文件，或使用相同命令反复调用 `run`。现有的 `_deduplicate_tool_calls()` 仅移除**同一次**工具批次中的精确重复，完全无法检测跨迭代重复。

**根因**：此前没有跨步骤去重机制。每个 API 迭代的工具结果进入下一次 LLM 调用时，对之前尝试过什么完全没有历史感知。

**改动内容**：

1. **`agent/tool_dedup.py`** — 新增 `ToolDedupTracker` 类模块：
   - 通过 `_canonical_tool_arguments()` 对工具调用键规范化（字典递归排序、回退到 `str()`）。
   - 跟踪 `_seen_call_keys`（所有跨步骤见过的调用）和 `_consecutive_key`/`_consecutive_count`（连续调用计数）。
   - `begin_step(previous_calls, step_no, turn_id)`：从上一步的工具调用结果中植入状态。
   - `end_step()`：返回本步的调用列表供下一次迭代使用，并更新连续计数。
   - `check_and_register(tool_name, arguments)`：在工具执行期间调用；若调用键在前序步骤中已出现过，则在重复计数达到 3、5、8 时返回逐步升级的提示文本。
   - 逐级提示：计数 3 时温和提醒（`<system-reminder>`：“你在重复完全相同工具调用…”）。计数 5 和 8 时更强提示，明确给出工具名、重复次数和参数。

2. **`agent/agent_init.py`** — 在 `AIAgent` 实例上初始化 `_tool_dedup_tracker`。

3. **`agent/conversation_loop.py`** — 步骤生命周期：
   - 每次 API 调用前：`begin_step()` 从上一次迭代的调用结果植入跨步骤状态。
   - 所有工具结果收集完成后：`end_step()` 捕获本次迭代的调用供下一次使用。

4. **`agent/tool_executor.py`** — 去重检查注入：
   - 在 `execute_tool_calls_concurrent()` 中：每次工具执行后调用 `check_and_register()`，将提示文本追加到结果中。
   - 在 `execute_tool_calls_sequential()` 中：相同模式。

**风险和约束**：
- 触发去重时，工具结果可能增加数百字符（`<system-reminder>` 文本）。
- LLM 可见提示文本，可能影响其下一步决策——这正是预期行为。
- 线程安全：`check_and_register()` 使用 `threading.Lock()` 保护并发执行路径中的共享状态。

**是否上游**：机制是通用的，但集成点（`agent_init.py`、`conversation_loop.py`、`tool_executor.py`）与 fork 的 agent 架构高度耦合。可作为通用可观测性钩子提出。

---

### P-018：`agent/agent_init.py` 空 API key 保护

**现象**：当 API key 为空（参数显式传入 `""`，环境变量未设置）时，agent 会以底层 OpenAI 或 Anthropic SDK 认证异常的形式 panic，而不是给出清晰可操作的错误提示。在 TUI/gateway 后台线程中，堆栈信息不会暴露给用户，看起来像静默崩溃。

**根因**：`init_agent()` 在将 `api_key` 交给 `_create_openai_client()` 或 `build_anthropic_client()` 之前，没有显式验证其非空。空字符串流入 SDK 构造函数后产生令人困惑的异常。

**改动内容**：
- 新增 `_api_key_required(provider, api_key, base_url)` 辅助函数，对真正不需要字面量密钥的 provider（Azure Entra ID callable token、`"aws-sdk"` / `"no-key-required"`、Bedrock）返回 `False`。
- 在 `anthropic_messages` 分支的 `build_anthropic_client()` 调用前插入保护。
- 在 `chat_completions` 分支的 `_create_openai_client()` 调用前插入保护。
- 两个保护都在 key 为空且 provider 需要密钥时抛出 `RuntimeError("no API key (param empty, env vars unset)")`。
- 新增两个 pytest 用例分别覆盖 `chat_completions` 和 `anthropic_messages` 的空 key 路径。

**风险和约束**：对真正不需要密钥的 provider（本地端点 `"no-key-required"`、Bedrock、Azure Entra ID）无影响。fallback 循环（`fallback_model` / `fallback_providers`）仍在保护之前执行。

**是否上游**：建议上游。改动纯增量、与 provider 无关，能同时改善 CLI、TUI、gateway 和直接 `AIAgent()` 调用的用户体验。

---

### P-021：Cron 调度器可靠性修复 — 防止静默停摆

**现象**：定时任务在默认日志级别下无任何错误提示就停止执行。Gateway 仍在运行且健康，但 `hermes cron list` 显示任务的 `next_run_at` 已过期却一直不触发。

**根因**：四个相互独立的故障模式：

1. **Daemon 线程静默死亡** — ticker 线程顶部的导入语句在 try/except 之外，`ImportError` 会直接杀死 daemon 线程且零日志。
2. **僵尸锁文件** — 进程被 `SIGKILL` 或内核 panic 后 `.tick.lock` 永不清理，后续进程永远获取不到锁。
3. **损坏的 `jobs.json`** — 首次 tick 中 `load_jobs()` 抛 `RuntimeError`，线程在产生任何输出前死亡。
4. **时区解释漂移** — 旧的无时区时间戳按系统本地时间解释，与配置时区不一致时所有调度时间静默偏移。

同时修复了 `hermes_time.py` 中 `def now():` 缺失的既有 bug。

**改动**：`gateway/run.py`（F-1/F-4）、`cron/scheduler.py`（F-3/F-7）、`cron/jobs.py`（F-5）、`hermes_time.py`（F-7）。详见英文版 Fork Notes。

**是否上游**：建议上游。通用可靠性修复，与平台和 provider 无关。

---

### P-024：`sanitize_api_messages` 空内容消息过滤

> 原先误编号为 **P-022**，与上面的"流式 stale 检测"补丁撞号（后者有 `cn/P-022-provider-stream-hang` 分支与 `[CN-fork] P-022` 提交坐实 P-022；本空内容过滤补丁没有自己的 P-022 提交，故移到下一个空号）。

**现象**：长会话（如飞书 3-13h）在调用模型 API 时偶发 HTTP 400，错误信息如 MiMo 的 `"text is not set"` 或某些严格 OpenAI 兼容网关的空内容拒绝。出错的请求里包含 `content` 被压缩/截断为空字符串的 `assistant` 或 `user` 消息。

**根因**：部分 provider（MiMo v2.5、严格的 OpenAI 兼容网关）拒绝 `content` 为 `""` 且没有工具载荷的消息。Agent 的上下文压缩器会留下这类空消息；此前的预调用清理器只修复了孤儿 tool result 并去掉了 `session_meta` 角色消息，但没有清理空内容的 `assistant`/`user`/`function` 消息。

**改动**：

- 在 `sanitize_api_messages` 的孤儿修复之后新增一轮过滤：角色属于 `{assistant, user, function}`、`content` 严格等于 `""` 且没有有效载荷的消息会被丢弃。
- 可保留 `assistant` 消息的有效载荷包括：
  - `tool_calls`
  - `codex_reasoning_items`
  - `codex_message_items`
  - `reasoning_content`
- 这样 codex / DeepSeek reasoning 回放和工具调用链保持完整，同时剔除触发网关校验错误的空消息。
- `system` 消息故意保留不处理（各 provider 行为不同，避免误删）。
- 完全没有 `content` 键的消息也保留不动，以便需要时让 API 按自身规则报错，避免掩盖其他 bug。

**涉及文件**：
- `agent/agent_runtime_helpers.py` — 在 `sanitize_api_messages` 中加入空内容过滤。
- `tests/run_agent/test_agent_guardrails.py` — 新增 11 个聚焦回归测试，覆盖 assistant/user/function 空内容丢弃、带 tool calls / codex reasoning / reasoning content 时的保留、system 保留、多连续空消息丢弃、幂等性等。
- `tests/run_agent/test_session_meta_filtering.py` — 新增 `TestSanitizeApiMessagesEmptyContentFilter` 类，提供端到端回归测试，包括 MiMo "text is not set" 场景。

**副作用**：
- 重度压缩后到达 API 的消息数会略少，这是预期行为，因为这些消息本身没有可用内容。
- 如果上游调用方出于某种协议目的故意传入空 `assistant` 消息，现在除非携带上述识别载荷，否则会被丢弃。

**是否上游**：建议上游。过滤逻辑与 provider 无关，能防范一类真实的网关拒绝，且已有较全面的测试覆盖。

---

### P-027：`save_config_value()` 绝不创建项目级 `cli-config.yaml`

**现象**：并行测试跑批下，`tests/hermes_cli/test_ignore_user_config_flags.py::test_user_config_skipped_when_flag_set` 失败（一旦 `tests/test_tui_gateway_server.py` 进入同一 CI 切片就稳定复现）：`HERMES_IGNORE_USER_CONFIG=1` 时 `load_cli_config()` 返回泄漏的 `model.default`（`anthropic/claude-sonnet-4.6`）而不是内建默认值。

**根因**：`save_config_value()` 用 `config_path = user_config_path if user_config_path.exists() else project_config_path`。当（测试隔离的）`HERMES_HOME` 没有 `config.yaml` 时，它写入——并**创建**——`<repo>/cli-config.yaml`（已安装包/源码树内的项目配置）且从不清理。`scripts/run_tests.sh` 每个测试文件跑在自己的子进程里，但 8 个并行 worker 共享工作树，泄漏文件污染任何并发跑、其 `load_cli_config()` 回退到 `project_config_path` 的测试——正是 `--ignore-user-config` 读取路径。`tests/test_tui_gateway_server.py` 是写入方。

**修复**：只在项目 `cli-config.yaml` **已存在**时才写入它；否则写入（并创建）用户配置。`save_config_value()` 不再在源码树里创建文件。

**是否上游？** 是——往已安装包目录写配置是通用 footgun，与 CN 无关。

---

### P-044：agent 初始化期的 WMI + SSL Windows 开销——无 WMI 平台检测 + 记忆化 CA guard

**现象。** agent-init 火焰图（`.plans/15-WMI-SSL-Windows-Overhead.md`）标出两个 Windows 特有 C 扩展热点：`_wmi.exec_query`（自耗时 2.91%）与 `_ssl._SSLContext.set_default_verify_paths`（8.19%），外加 import loader 成本（`_io.open_code` 4.39%、`builtins.compile`）。

**根因（在 py3.14/Windows 上实测确认，非照搬计划）。**
1. **WMI。** 计划归咎于 `import wmi` / `pywin32` 依赖，但本树**没有** `wmi` 包的使用。真正来源是 stdlib `platform` 模块：Python 3.12+ 的 `platform.uname()` 通过 `_wmi` 内建解析 Windows release + machine 字段（`win32_ver` 与 `_get_machine_win32` 各发一次 `_wmi.exec_query`，冷 ~40-90ms）。`platform.system()` 与 `platform.release()` 都会构造 `uname()`，而 fork 在十来个文件的**模块作用域**跑 `_IS_WINDOWS = platform.system() == "Windows"`——于是 `from run_agent import AIAgent` 导入级联里 WMI 服务被命中**两次**（定位到 `hermes_cli/config.py` + `agent/credential_pool.py`），`agent/prompt_builder.py` 的 `platform.release()` 每次初始化构建 system prompt 时又命中**一次**。
2. **SSL。** `agent/ssl_guard.verify_ca_bundle()` 每次 `AIAgent` 构造都跑（`agent/agent_init.py`），并构建一次性 `ssl.create_default_context(cafile=certifi.where())` 来证明 CA bundle 可加载——Windows 上 ~225ms，每次初始化都重复支付（实测冷 244ms、暖 225ms），网关/subagent 集群每个 agent 都重载 CA 存储。

**修复。**
1. **`platform_utils.py`（新增，无 WMI、纯 stdlib）。** `is_windows()` / `is_macos()` / `is_linux()` 从 `sys.platform` 常量解析（不构造 `uname()` → 不触发 WMI）；`windows_release()` 用 CPython 自带的版本→名称表从 `sys.getwindowsversion()` 的 build 号推导出与 `platform.release()` 相同的 release 标签（如 `"11"`），跳过 `win32_ver` 的 WMI 探测；`host_os_label()` 供 prompt/诊断主机行使用。7 处模块级 `_IS_WINDOWS = platform.system() == "Windows"` 标志（`hermes_cli/config.py`、`hermes_cli/dep_ensure.py`、`tools/code_execution_tool.py`、`tools/environments/{powershell_session,local}.py`、`tools/process_registry.py`、内置 `plugins/platforms/whatsapp/adapter.py` 的 inline `sys.platform`）以及 `prompt_builder` 的 Windows 主机行改用它。**结果：导入级联与 `build_environment_hints()` 期间 `_wmi.exec_query` 调用 0 次**（原来 2 + ≥1）；主机行逐字节一致（`Host: Windows (11)`）。
2. **记忆化 CA guard（`agent/ssl_guard.py`）。** `verify_ca_bundle()` 以四个 CA 环境变量 + certifi bundle（path/size/mtime）的廉价指纹为键缓存*成功*结论。CA 配置不变时每个进程只校验一次（重复调用 ~0.05ms vs ~225ms）；任何变更（改了环境变量、重装 certifi）都会击碎指纹并重新校验+重新抛出，早破 bundle 的错误契约完整保留。`_reset_ca_bundle_cache()` 是测试钩子；`test_ssl_ca_guard.py` 增加 autouse reset 保证既有 broken-bundle 用例保持隔离。
3. **`scripts/precompile.py`（新增）。** 基于 `compileall` 的提前 `.pyc` 预热，面向源码运行布局（CN fork 的 Windows 默认），首次 import 不必在热路径上付 `builtins.compile` + `_io.open_code` + Defender 扫描新写字节码。坏源文件绝不致命（报告后返回非零）。`platform_utils` 登记进 `pyproject.toml` `py-modules`。
4. **Defender 提示。** `tools/environments/windows_env.suggest_defender_exclusion()` 返回可执行的"把 HERMES_HOME 加入 Defender 排除"建议，经 `hermes doctor` 展示（`_check_windows_defender_hint()`），与 P-042 既有的 `FILE_ATTRIBUTE_TEMPORARY` 写路径提示互为补充。仅提示——不动任何 Defender 设置。

**结果。** WMI 从导入级联与 prompt 构建路径中彻底移除（0 次查询）。每次 init 重复的 SSL 证书加载消失（每个进程至多付一次，而非每个 `AIAgent` 付一次）。两个火焰热点在主导测量套件的重复 init / 网关路径上均朝计划的 `< 0.1%` 目标收敛。

**测试。** `tests/tools/test_wmi_ssl_windows_overhead.py`（新增）：`platform_utils` 与 `sys.platform` 一致且从不调用 `platform.uname()`/`system()`；`windows_release()` 在 Windows 上等于 `platform.release()` 且无 `_wmi`（Windows-only 追踪）；Windows-only 子进程守卫断言 import `run_agent` + `build_environment_hints()` 发出**零**次 `_wmi.exec_query`；`precompile_all` 产出 `.pyc`、语法错误时返回 `False`（不抛）、缺失路径 no-op；Defender 提示平台门控。`tests/agent/test_ssl_ca_guard.py`（扩展）：记忆化在配置不变时跳过重校验、环境变量变更时重校验并抛出、指纹追踪 certifi 身份——所有既有 SSL-guard 用例仍通过。`ruff check` 干净。

**是否上游？** 是——`platform_utils`（`sys.platform` 惯用法在每个 OS 上都正确）与 CA-guard 记忆化与 provider/OS 无关；只有 WMI 的*量级*是 py3.12+-on-Windows 特有。相关：P-042（Windows 子进程 spawn 开销）、P-043（首次分发延迟）。

---

### P-045：Flame-graph import 系统优化

**现象 / 目标。** agent-init 火焰图（`.plans/16-Flame-Graph-Import-Optimizations.md`）把冷启动 agent 的 **~71%** 归因于 Python import 系统——主要是 `builtins.compile`（~10.82%）、`_io.open_code`（~4.39%）、模块搜索统计 `nt.stat`（~1.6%）/ `nt._path_exists`（~2.1%）。

**计划里被证伪的两条（实现前先验证过）。** 计划五条建议中有两条在本树不成立，故刻意未按原文实现：
- *"在热路径上用 `type(x) is dict` 换掉 `isinstance`。"* 基准：`type(d) is dict`（0.069s/5M）并不比 `isinstance(d, dict)`（0.067s/5M）快——CPython 已有快路径——而保正确性的组合形式（`type() is ... or isinstance(...)`）反而更慢（0.085s）。照搬会拖慢热路径。
- *"初始化期间的 34.4 万次 isinstance / 15.3 万次 getattr 是冗余计算。"* 这些绝大多数是第三方**import 期**类构造（pydantic、OpenAI SDK），不是 Hermes 代码。真正的对策是不急切 import 它们——已由懒代理 + 懒工具索引（P-043）完成，并经下面的加速器强化——而不是改写我们自己的类型检查。

**实现内容。**
1. **`import_accelerator.py`（新增）——一方 meta-path finder。** `sys.meta_path[0]` finder 用 dict 查找解析 Hermes 自身的顶层模块/包，跳过标准机制按 `sys.path` 逐条 `FileFinder` 扫描的开销。关键正确性选择：**精选 allow-list**（镜像 pyproject `py-modules` + `packages.find`——盲目 `os.listdir` 会把仓库本地 `packaging/` 目录注册进去并遮蔽真正的 PyPI `packaging` 依赖）；**包优先于模块**（仓库根 `agent.py` harness 绝不赢过 `agent/` 包）；`spec_from_file_location` 保留 stdlib `SourceFileLoader` 及其 `.pyc` 缓存；每个非一方名字 O(1) 透传（单次 dict miss）；`HERMES_DISABLE_IMPORT_ACCELERATOR` 可关。从 `hermes_bootstrap`（每个入口最早的 import）安装，并从 `run_agent` 幂等安装。映射在构建期校验一次，不做逐 resolve 的 re-stat——早期版本做了，反而比 PathFinder 的缓存目录命中更贵、让暖 import 慢 ~1.7%；去掉后加速器在暖树上中性到更快，冷启动/`sys.path` 把 site-packages 排前时仍绕过扫描。
2. **`scripts/precompile.py` —— 幂等 + 后台。** 新增 `precompile_if_needed()`（源码+解释器指纹与磁盘 stamp 一致时跳过）、`precompile_in_background()`（daemon 线程）、`[tool.hermes.precompile]` 目标读取、`--if-needed`/`--force` CLI。`hermes_bootstrap.maybe_precompile_on_start()` 仅当 `HERMES_PRECOMPILE_ON_START` 已设且不在 pytest/冻结下运行后台预热（隔离的逐文件测试运行器给每个文件一个全新临时 `HERMES_HOME`，无门控的预热会在每个子进程里起一个 `compileall` 线程）。`pip install` 已对安装包做字节编译；这是给源码运行布局（CN fork 的 Windows 默认）准备的——那里首次 import 否则要付 `builtins.compile`。
3. **每请求微优化。** `agent/message_utils.get_tool_call_function_and_id()` 把 `sanitize_api_messages` 此前对每个 tool_call 做的两次 `isinstance(tc, dict)` 分发（`get_tool_call_function` + `get_tool_call_id`）合并为一次；sanitizer 在每次 LLM 请求前对整段历史运行，因此对工具调用密集的会话有可测收益。`tools/registry.get_definitions()` 现在只在短暂锁内快照*被请求的*条目，不再每次调用物化整个 ~250 工具注册表的 `{name: entry}` map。

**测试。** `tests/test_import_accelerator.py`（新增）：精选名构建（agent 是包、`agent.py` 永不是模块、`packaging`/`tests` 永不注册）、保留 `.pyc` 的 `SourceFileLoader` spec、O(1) 透传、子模块透传、幂等安装/卸载、env 关闭、以及 `test_import_hook_bypass`——子进程证明把仓库根从 `sys.path` 剥掉后模块仍经加速器导入（且不咨询 `PathFinder`），而移除加速器的对照组失败。`tests/test_precompile.py`（新增）：指纹稳定性/敏感性、`precompile_if_needed` 编译→跳过→变更后重编译→force、后台完成、`precompile_all` 回归。`tests/agent/test_message_utils.py`（扩展）：`test_isinstance_caching` 把融合访问器与两个分离访问器在 dict/SDK 对象/畸形输入上逐字节钉死。所有既有 sanitizer/registry/bootstrap/懒 import 不变量测试仍通过（受影响范围 581 个）；`ruff check` 干净。

**可上游？** 加速器、precompile 幂等与 sanitizer/registry 微优化与 OS 无关；冷启动量级是 Windows/源码运行特有。相关：P-043、P-044。

---

### P-051：给每一条文本模式子进程管道钉死解码——消灭 GBK `_readerthread` UnicodeDecodeError 这一类 bug

**现象。** zh-CN Windows（ANSI 代码页 936、py3.14 无 UTF-8 模式）上，CLI 在第一个对话回合结束后打印 `Exception in thread Thread-N (_readerthread): UnicodeDecodeError: 'gbk' codec can't decode byte 0xae ... illegal multibyte sequence`，随后继续运行，但受影响输出被静默丢弃。

**根因。** `subprocess.run(..., text=True)` 未传 `encoding=`/`errors=` 时，用 `io.TextIOWrapper` 以 `locale.getpreferredencoding(False)` 包住子进程管道——zh-CN Windows 上即 cp936/GBK。现代跨平台子进程（git、python、node、uv、docker、gh、…）无论 ANSI 代码页如何都写 UTF-8；一个 GBK 非法字节（如实 = `E5 AE 9E` 的中间字节 `0xAE`，中文提交信息常见）在 CPython 的 daemon `_readerthread`（`subprocess.py`: `buffer.append(fh.read())`）内抛错，只能经 `threading.excepthook` 浮出，且 `result.stdout is None`——调用方永远看不到异常。报告的实例是会话开始的 workspace 快照（`agent/system_prompt.py` → `coding_system_blocks()` → `agent/coding_context.py::_git()` 对含中文提交信息的仓库跑 `git status --porcelain=2 --branch` / `git log -3 --pretty=%h %s`）：reader 线程死亡后 `_git()` 撞上 `None.strip()`，`system_prompt.py` 的宽 `except` 吞掉——整个 workspace 块从 system prompt 里静默消失。用 `python -X utf8=0`（→ cp936）对输出 UTF-8 CJK 的子进程逐字节复现：同样的 `subprocess.py:1613 _readerthread` 帧、同样的 `0xae` 消息、之后 `stdout is None`。

**修复。** 类级修复，不止报告的那个点——全仓库 AST 审计发现 shipped 代码中 **269 处文本模式子进程调用点**缺显式解码（另有 3 处藏在 `**kwargs` dict 展开后面）：
1. **按约定输出 UTF-8 的子进程**（git、gh、rg、python/pip/uv、node/npm、docker、ssh/scp、systemctl/loginctl/launchctl/ps/lsof、tmux、s6、cosign、codex/claude CLI、secret CLI、hermes 自身、用户 shell 片段、…）：钉 `encoding="utf-8", errors="replace"`——按子进程实际写出的内容解码，坏字节永远杀不死 reader 线程。
2. **输出 OEM/ANSI 代码页的 Windows 原生工具**（`tasklist`、`taskkill`、`netstat`、`where`）：只钉 `errors="replace"`——locale 解码在那里才是忠实选择（本地化消息与中文路径保持正确）；唯一的 bug 是严格性。这与 `gateway/status.py::terminate_pid` 既有的文档化加固一致。
3. 三处 `**kwargs` dict 展开点（`hermes_cli/web_server.py::_fs_git_branch`、`tools/tts_tool.py::_run_command_tts`、`tools/transcription_tools.py::_run_command_stt`）在各自 dict 内补同样钉法。
4. 顺手修复：`hermes_cli/_subprocess_compat.py` 的（当前未用的）drop-in wrapper 用了 `subprocess.run`/`Popen` 却 `import subprocess`——潜在 `NameError`；补上 import，wrapper docstring 现在记录文本模式解码陷阱。

**回归防护。** `tests/test_subprocess_text_pipe_decoding.py`（新增）：(a) 对 shipped 代码的静态 AST 不变式——每个文本模式 `subprocess.run/Popen/call/check_call/check_output` 调用（含具名 dict 与 inline `**dict` 展开形式）必须传显式 `errors=`——让这一类不可能经未来代码或上游同步卷土重来；(b) 行为测试把对任何 codec 都非法的字节经 `coding_context._git` 管道，断言线程存活且 UTF-8 CJK 完整落地（解码已钉死，任何 locale 下确定性通过）。沿用 `tests/tui_gateway/test_slash_worker_utf8_decode.py` 的先例（同一 bug 类更早为长生命周期子进程管道修复，commit c210b9621）。

**测试。** 新守卫：2 通过。受影响范围扫描（330 个测试文件，覆盖每个被编辑模块——clipboard、docker/ssh/singularity 环境、kanban、gateway、tui_gateway、cli worktree 助手、main 更新流程、tools_config、lazy_deps、computer_use、cron、webhook、transcription/tts/voice、secret 源、插件）在分支与未改动基线上都跑：基线 206 失败 vs 分支 209 失败，其中 205 个是相同的既有批量组合污染（每个抽查失败单独跑都通过；如 `test_update_autostash.py` 的 4 个文件级失败在未改动的基线上也复现）。4 个分支独有失败是 exact-kwargs change-detector 断言（`test_webhook_integration`、`test_whatsapp_connect`、`test_update_autostash`、`test_docker_environment`）——更新为新契约；whatsapp `_terminate_bridge_process` 的 taskkill 点移到 locale 风格（仅 `errors="replace"`）组以匹配其 Windows 原生输出。1 个基线独有失败是 flaky 污染。`scripts/check-windows-footguns.py --all` 干净（793 文件）；`ruff check .` 构造上干净（只开 PLW1514/`open()`-encoding，本次未触及；CI lint.yml 是执行门）。

**是否上游？** 是——逐点钉法与 AST 不变式测试 OS 无关（崩溃只在非 UTF-8 Windows locale 上*显现*，但把 UTF-8 管道按 locale 解码在哪里都是错的）。相关：c210b9621（slash worker + Copilot ACP 管道钉法）、P-042（Windows 子进程开销）、P-019（Windows shell 处理）。

---

## Windows 兼容性补丁

以下补丁由 Maxwell Geng 贡献，用于提升 Windows 平台的一等支持体验，均可向上游提交。

### `282cfeeca` — 为 `shlex.split` 增加 `posix` 选项以兼容 Windows

**做了什么**：在代码库所有涉及到 `subprocess` 的 `shlex.split()` 调用中增加 `posix=os.name == "posix"` 参数，防止 Windows 路径中的反斜杠被误解析为转义字符。

**涉及文件**：
- `agent/copilot_acp_client.py`
- `agent/shell_hooks.py`
- `agent/subdirectory_hints.py`
- `cli.py`
- `gateway/run.py`
- `hermes_cli/auth.py`
- `hermes_cli/gateway_windows.py`
- `hermes_cli/memory_setup.py`
- `tools/transcription_tools.py`

**上游状态**：建议上游。纯 Windows bug 修复，POSIX 下行为无变化。

### `ada59ec36` — 修复 10 个在 Windows 上失败的测试，使其跨平台

**做了什么**：让 10 个测试用例在 Windows 上正确通过或优雅跳过：

| 测试 | 修复方式 |
|---|---|
| `test_make_run_env_appends_homebrew_on_minimal_path` | Windows 下跳过（POSIX PATH 注入在该平台被有意跳过）。 |
| `test_returns_root_when_only_root_exists` | Windows 下对 cwd 做 `os.path.normpath()`，使带正斜杠的路径能正确走到文件系统根目录。 |
| `test_close_stdin_allows_eof_driven_process_to_finish` | 用 `cat` 代替 `python3`；PTY 库缺失时跳过；winpty 传 `str`、ptyprocess 传 `bytes`。 |
| `test_popen_killed_when_thread_creation_fails` | 仅在 `os.getpgid` 存在时（POSIX）patch。 |
| `test_popen_killed_when_write_checkpoint_fails` | 仅在 `os.getpgid` 存在时（POSIX）patch。 |
| `test_kill_detached_session_uses_host_pid` | 直接 mock `_terminate_host_pid`，不再依赖内部 `psutil` 调用。 |
| `test_windows_does_not_call_psutil` | 增加 `pytest.importorskip("psutil")`。 |
| `test_posix_walks_tree_and_terminates_children_then_parent` | 增加 `pytest.importorskip("psutil")`。 |
| `test_posix_no_such_process_swallowed` | 增加 `pytest.importorskip("psutil")`。 |
| `test_posix_oserror_falls_back_to_os_kill` | 增加 `pytest.importorskip("psutil")`。 |

**涉及文件**：
- `tests/tools/test_local_env_blocklist.py`
- `tests/tools/test_process_registry.py`
- `tools/environments/local.py`
- `tools/process_registry.py`

**上游状态**：建议上游。扩展 CI 到 Windows 覆盖，不改变生产行为。

### `1a75a7672` — ~~Windows 下自动安装 Git-Bash，并将 Windows 风格命令转换为 POSIX 风格~~ **已删除**

**状态**：已移除。Git for Windows 自动安装与 Git Bash 回退支持已被删除，改为原生 PowerShell 执行（见 P-016）。以下文件已移除：
- `tools/environments/_install_git.py`
- `tools/environments/_process_bash_command.py`

Windows 平台现在要求使用 PowerShell 7（`pwsh`）或 Windows PowerShell（系统 PowerShell）。Shell 通过 `_find_pwsh` 解析，不再自动安装——PowerShell 属于 Windows 标准组件，默认已可用。

### P-058：Windows 默认 shell 偏好——git-bash → pwsh → powershell 5.1

**现象 / 需求。** P-050 恢复了 Git Bash 作为 Windows 上*可选显式* shell（`HERMES_SHELL_TYPE=bash`），P-052 又移植了 kimi 的完整 bash 发现链，但默认/`auto` 解析仍然直奔 PowerShell 7 → Windows PowerShell 5.1，从不探测 bash。装了 Git for Windows 的 Windows 用户（很常见——装 git 就带 bash，且常为 VCS 操作而装）即使机器上有完全可用的 POSIX shell，默认仍拿到 PowerShell 语法提示与 PowerShell 后台包装脚本。`_detect_shell_for_description` 对显式 `HERMES_SHELL_TYPE=bash` 也仍返回 `"powershell"`（P-019 遗留守卫），导致模型被要求用 PowerShell 语法、实际却跑在 bash 下。

**改动内容。**

1. **`tools/environments/local.py` —— 非抛错 `_find_bash` 探测。** `_find_bash()` 增加 `raise_if_missing: bool = True`；两处现有 raise 点（ASLR/msys 失败类与最后的 `RuntimeError("Git Bash is not found ...")`）在 `raise_if_missing is False` 时改为返回 `None`。所有既有调用者保持原来的提示性 RuntimeError（默认参数保留行为）。默认/auto 解析路径用非抛错探测实现“有 git-bash 就用”。
2. **`tools/environments/local.py` —— `_resolve_shell()` 默认 git-bash 优先。** Windows `auto`/未设置现在解析为：`_find_bash(raise_if_missing=False)` → `("bash", path)`；否则 `_find_pwsh()` → `("pwsh", path)`；否则 `_find_powershell()` → `("powershell", path)`。显式 `bash`（缺失时抛错，不变）、显式 `pwsh`/`powershell`（pwsh → 5.1，**绝不** git-bash，不变）、未知值（抛错，不变）三个分支不动。相关 docstring 更新（`_resolve_shell`、`_find_shell`、`LocalEnvironment`）。
3. **`tools/environments/local.py` —— 新增 `_build_bash_background_script()`。** 镜像 `_build_powershell_background_script()` 用于 Windows 上的 bash 后台路径：构造 `bash -lc` 脚本——`cd` 到 cwd（带守卫，`|| exit 126`）、通过 `eval` 执行命令、在提供 cwd_file 时把 `pwd`（MSYS 形式；消费端经 `_msys_to_windows_path` 转换）写入、以命令的 `$?` 退出。复用 `_quote_bash_path`/`_bash_safe_path` 嵌入路径。（本基底不存在 P-052 的 MSYSTEM 辅助函数——wrapper 与 `BaseEnvironment._wrap_command` 保持一致。）
4. **`tools/terminal_tool.py` —— shell 感知的描述检测。** `_detect_shell_for_description()` 镜像解析顺序：显式 `bash` → `"bash"`（移除遗留 `"powershell"` 守卫）；`auto`/未设置 → 有 bash 用 bash，否则 pwsh，否则 powershell；显式 `pwsh`/`powershell` 不变；未知值按 auto 处理（描述路径不得抛错）。`_build_dynamic_terminal_description` 不变（bash 已映射到 Linux/bash 句子，对 git-bash 正确）。
5. **`tools/process_registry.py` —— 后台与 PTY 拉起跟随 shell。** `_spawn_windows_powershell_local()` / `_spawn_windows_pty_local()` 按 `shell_type` 分支：`"bash"` → `_build_bash_background_script()` + `[shell_path, "-lc", script]`（非 PTY 的 Popen 保持相同的 creationflags/env/管道处理；PTY 经 winpty 同参数）；PowerShell 保留既有 `-NoProfile` 路径。PTY docstring 改为 shell 通用。
6. **`agent/prompt_builder.py` —— auto shell 提示优先 git-bash。** `build_environment_hints()` 的 auto/未知分支按新默认选提示：存在 git-bash → `_WINDOWS_BASH_SHELL_HINT`；否则 PATH 有 pwsh → `_WINDOWS_PWSH_SHELL_HINT`；否则 `_WINDOWS_POWERSHELL_SHELL_HINT`。显式 `bash`/`powershell` 分支不变。
7. **文档与注释清扫。** `website/docs/user-guide/windows-native.md` + zh-Hans + `website/docs/reference/environment-variables.md` + zh-Hans + README 系列更新为新默认顺序；`hermes_cli/gateway.py`、`scripts/keystroke_diagnostic.py`、`tools/environments/base.py`、`hermes_cli/config.py` 的过期注释改为“存在时默认 git-bash 优先”。

**有意不动的部分。** Desktop 预检（`apps/desktop/electron/main.ts`）——需求范围限定在 `tools/terminal_tool.py` + `tools/environments/local.py`；记为后续项，保持桌面预检一致。不自动安装 git-bash（kimix 也不自动装；需求是“若存在可用的”）。非 Windows 解析不变（恒为 bash）。`_resolve_pwsh_session_reuse` / `_resolve_cmd_fast_path` 仍是 PowerShell 专属（bash 会话跳过）。

**测试。** `tests/tools/test_shell_resolution.py`（auto→bash 胜出 / auto→pwsh 回退 / 显式分支不变 / `TestBuildBashBackgroundScript`）、`tests/tools/test_terminal_dynamic_description.py`（显式 bash → `"bash"`、auto git-bash → `"bash"`、未知 → auto、Windows git-bash 描述句）、`tests/tools/test_process_registry.py`（bash 后台拉起用 `bash -lc` 包装、无 PowerShell 标志；PTY 变体）、`tests/agent/test_prompt_builder.py`（auto + git-bash → bash 提示）、`tests/tools/test_find_bash_optional_probe.py`（新增——`_find_bash(raise_if_missing=False)` → `None` 而非抛错，覆盖 ASLR/未找到/坏 bash 路径；仅存在于 dev-020 的 `test_local_git_bash_port.py` 在本基底不存在）。完整 `tests/tools` + `tests/agent` 套件通过；`ruff check .` 干净。

**是否可上游？** git-bash 优先的*默认*是刻意分叉（上游 Windows shell 默认是 PowerShell 优先，P-016/P-019/P-050）。非抛错 `_find_bash` 探测与 shell 感知的后台/PTY 拉起是通用改进，适合上游。

---

### P-061：terminal + process 工具的 LLM 易用性——pattern 等待、超时保活、交互会话、统一元数据

**现象 / 需求。** `terminal`/`process` 工具存在对 LLM 后端不利的差距：

1. **没有阻塞式 pattern 等待**——只有限速的推送式 `watch_patterns`。启动服务器的模型只能盲轮询或重跑命令。
2. **`process(action='wait')` 没有静默提前返回**——活着但不出声的进程会把 agent 阻塞满整个窗口。
3. **前台超时直接杀掉长任务**——`_wait_for_process` 在 exit 124 处杀进程；模型只能从头重跑。
4. **没有持久交互 shell / 会话续接**——只有裸的 `process write/submit`；没有“向活 shell 发命令并读它的*新*输出”。
5. **没有统一结果元数据**——`elapsed_seconds`、`wait_matched`、`output_truncated`、`original_path` 缺失或零散；后台 200KB 滚动缓冲被丢弃的中间段不可恢复（没有后台 spill，前台有）。

**改动内容。**

1. **`tools/process_registry.py` —— `wait()` 新增 `pattern` / `inactivity_timeout` / `since_chars`。** `process(action='wait', pattern=r'...')` 一次性编译正则，一旦在*新*输出中出现即返回 `status='matched'` + `wait_matched=true` + `matched_pattern`（进程继续跑）——这是 `watch_patterns` 的阻塞版。`inactivity_timeout=N` 在输出静默 N 秒后提前返回部分输出（`status='timeout'`、`inactivity_timeout=true`、`process_running=true`）；设置 pattern 时默认 120s，保证无声进程永远不会把 agent 卡死。`since_chars=<游标>` 只报告游标之后产生的输出，且（无 pattern 时）一旦有新输出就返回（`status='output'`）——续接游标原语。所有结果现在带 `elapsed_seconds`；pattern 等待在 exit/timeout 时也带 `wait_matched`/`pattern`，模型能区分真匹配与幻觉匹配。
2. **`tools/process_registry.py` —— 后台 spill / 新输出读取。** `read_log(..., output_path=<路径|'auto'>)` 把完整累积缓冲导出到磁盘（`'auto'` 用会话临时文件），并始终报告 `output_total_chars` + `output_truncated`（新增 `_buffer_overflowed` 标志，200KB 窗口回绕即置位——后台版的前台 spill 文件，被丢的中间段可恢复）。`poll(offset=N)` 变成按行游标的新输出读取（`output` = N 之后的行 + `total_lines`）。`poll`/`kill_process` 在非零退出时还报告 `exit_code_meaning`（复用 `_interpret_exit_code`）与 `hint`（失败注解）。新增共享 `_buffer_append()` 统一 pipe/PTY/poller 读线程的滚动追加 + 溢出标志。
3. **前台 → 后台保活（本地后端）。** `BaseEnvironment._wait_for_process` 新增 `wait_for_pattern`（读线程逐 chunk 扫正则，保留 4096 字符滚动尾以覆盖跨 chunk 匹配）与 `promote_callback(proc) -> session_id | None`。pattern 命中**或**超时时，只要有 promote 回调就不再杀进程——`ProcessRegistry.adopt_local()`（配 `prepare_adopt_local()` 提前建会话、由调用方 `output_callback` 预热缓冲）把存活进程注册为受管后台会话，`_wait_for_process` 返回 `{promoted: true, session_id, timed_out|pattern_matched, matched_pattern, elapsed_seconds}`。完成态由既有 `_reconcile_local_exit()` 孤儿管道守卫惰性检测。`terminal_tool(promote_on_timeout=true, wait_for_pattern=...)` 接线：模型启动服务器 → 拿到早期 READY 命中（或超时）→ 用 `process(action='poll'/'wait'/'kill')` 继续。没有回调时历史 kill-124 行为逐字节不变（有测试兜底）。
4. **交互模式 + 会话续接。** `terminal(mode='interactive')` / `interactive=true` 启动持久 shell/REPL（本地后端、PTY；`command` 可省略——默认 `bash -i` / `pwsh -NoLogo -NoExit` / `powershell -NoLogo -NoExit`）。`terminal(command=..., process_id=<session_id>)` —— 新增 `process_id` schema 参数，与内部会话 `session_id` 区分——把命令发到该后台进程的 stdin 并等待其*新*输出（`_continue_background_session` → `submit_stdin` + `wait(since_chars=baseline, pattern=..., inactivity_timeout=...)`），即会话续接。P-013 参数修复表已有 `cmd`→`command`、`bg`→`background`、`patterns`→`watch_patterns` 等；本补丁再加 process 工具按工具覆盖别名 `wait`→`block`（poll 上的 `wait: true` 表示“阻塞”，而不是映射成整数 `timeout`）。
5. **Schema + 统一元数据。** `TERMINAL_SCHEMA` 新增 `mode`、`interactive`、`process_id`、`promote_on_timeout`、`wait_for_pattern`、`inactivity_timeout`；`PROCESS_SCHEMA` 新增 `pattern`、`inactivity_timeout`、`block`、`output_path`，`offset` 描述覆盖 poll。前台 `terminal` 结果新增 `elapsed_seconds`、`output_truncated`、`wait_matched`、`original_path`（token 过滤器保留的未过滤原文），与既有 `full_output_path`/`output_total_chars` spill 元数据并存。

**兼容性。** 纯增量：既有 `wait()`/`read_log()`/`poll()` 调用与 schema 保持原行为（新参数全部 opt-in；`elapsed_seconds`/`output_total_chars`/`output_truncated` 只增不减）。`close_spill()` 现在也封死后续追加（`_spill_capped=True`），避免保活运行残留的排空 chunk 重开并截断已导出的 spill 文件。`tests/tools/test_vercel_sandbox_environment.py` 中两处脆弱的精确 dict 断言按“行为契约优于快照”准则放宽为不变式检查（output + returncode）。

**测试。** `tests/tools/test_terminal_process_llm_ergonomics.py`（新增，23 个测试）：pattern 等待（运行中命中 / 未命中即退出 / 非法正则）、静默提前返回 + pattern 默认上限、`since_chars` 只读新输出、`read_log` 导出（`output_path` + `'auto'`）与截断元数据、`poll(offset)` + `exit_code_meaning` + 截断、收养流程端到端（真实 Popen：超时保活进程可继续 poll/kill；pattern 保活；无回调仍 kill 124）、mode 归一化、交互 shell 命令、真实会话续接（真实子进程：向 stdin 发 `hello`，只返回新输出）、续接错误路径、schema 面断言。完整 `tests/tools` terminal/process/base 扫 + `tests/gateway` process/terminal/watcher 扫 + `tests/run_agent/test_repair_tool_arg_keys.py` 通过（507 + 152 + 53）；`ruff check .` 干净。扫描中仅存的失败为本仓库既有问题（临时目录 junction 的 `cwd_echo`、`test_teams` 收集、browser-path termux、顺序相关的 spill/wake-word 抖动）——用 stash 对比基线完全一致。

**是否可上游？** 通用部分可上游：阻塞式 pattern 等待、静默提前返回、`since_chars` 游标、后台 `output_path` 导出 + 截断元数据、poll 偏移读取、保活（先本地后端）、统一 `elapsed_seconds`/`exit_code_meaning`/`hint` 元数据、schema 别名——全部与后端无关。命名（`mode`、`process_id`、`block`）只是既有参数之上的糖。关联：P-049（rtk/后处理管线）、P-013（参数键修复）、P-047/P-054（委派可观测性）。

## 2026-09-06：同步官方 v0.21.0，配套 Desktop v0.9.0

- 官方 release：`v2026.8.31`，上游提交 `29112bef099274229cadff79cdff7bf7b99c4b77`；中文集成提交 `23fb1a14a425ef9808d686e79ad52089a0724638`。本次为本地集成，没有推送或发布。
- 合并上游后台委派与实时 steer/interrupt、cron continuity/notepad/monitor、MCP 2、模型元数据覆盖与流式恢复；保留中文模型镜像、模型能力字段、Windows PowerShell/UTF-8、受管目录、Wander memory、CN 群聊与桌面事件契约。
- 冻结运行时的 Python 定时脚本通过隐藏 `__run-script` 命令在独立可终止子进程内执行，避免修改主进程 stdout、argv 或全局环境。Windows 真机已验证脚本中文输出与真实 MCP stdio 服务。
- Web cron 创建接口补齐 `monitor_url`，允许 Desktop 编辑运行记忆与网页监控；todo 写入警告不再被随后的读取清空。
- 锁定 Python 3.14、uv 0.12.10；随附 Node 22.22.0、TUI 和 Dashboard 构建资源。运行时 manifest 继续使用 schema 2，配套兼容范围 Desktop 0.9.x / Core 0.21.x。
- 桌面专项测试覆盖模型路由、cron、MCP、子任务控制、Windows 工具和冻结包。官方完整测试套件与云端 CI 不属于本轮执行范围。
- Windows 终端真机验收补充：过滤 System32/Sysnative/SysWOW64 中的 WSL bash 启动器，避免将仅能处理 Linux 路径的程序选作 Git Bash。保留原有 auto 优先 Git Bash 与显式 PowerShell 的选择规则；修复包含于本地 Runtime `0.21.0-cn.3`。

## 2026-12-07：同步官方 v0.23.6 内核，配套 Desktop 0.10

- 官方 tag `v0.23.6`（`a6d60eda2aa6d0bf59189a79647ca8e35600a141`，2026-12-01），是当前最新的稳定 tag。fork 基线为 `release/v0.9.0-stable` 的 `3598cefb7a`（P-001…P-109）。分支 `rebase/upstream-v0.23.6`；没有合并、打 tag 或发布。
- 只跟官方内核（D-0035）：官方 `docs/`、`website/`、`apps/desktop` 原样取官方版本，不加 fork 补丁，也不为它们跑测试。
- Python 3.15（D-0039），用 uv 0.13.5 锁定。fork 的性能替换不移植（D-0038）：删除 ciso8601、xxhash、yarl、ripgrepy 和 `dep_ensure`（rg 由官方 `hermes pm` 管理）。fork 独有代码仍用 orjson、regex、rapidfuzz、pybase64、zstandard、lz4，已移入主依赖。
- 因官方已等价而删除：P-113（Copilot 已移出内核）、P-003、P-014（MCP stdio watchdog，官方改为 owner-death supervisor）、P-023、P-027、P-033b、P-044、P-056、P-066、P-073、P-076、P-077、P-085、P-093、P-106。P-063 中冻结运行时跳过 MCP watchdog 的部分已不适用（官方没有 watchdog 了）。
- 未移植，待定：P-012（fork 里早已丢失；官方 `_finish_model(drop_base_url=True)` 行为相同）；P-022 的 Anthropic keepalive 需要实测流式；P-037 的进程内 GBK 解码；P-043 的内置工具懒加载；P-064 的核心 system prompt 压缩（改用官方提示词）；P-065 的工具描述压缩。P-062（只删测试的改动）不重做。
- P-041 的回合无活动看门狗未移植，待定：官方把 `clarify` 改成服务端向客户端的请求，fork 暂停/重新计时的挂点没有了；`test_turn_watchdog_pauses_for_clarify_then_rearms` 标记跳过。（cn.4 已补回，见 P-041。）Desktop 端的流状态机不涉及（apps/desktop 用官方的）。
- P-018 密钥检查 / 自定义渠道直接报错：有回退链或会话策略时，主模型没有密钥不再提前失败（`agent._cn_has_fallback`）；managed worker 解析路由时传 `cn_require_key=False`，没有密钥的策略路由显示官方的认证卡片，不再走 CN 的直接报错。
- P-098 重新加在 `agent/auxiliary_client.py` 的命名自定义渠道分支：`no-key-required` 的辅助模型在同源时继承主密钥；没有密钥、非回环地址的 `anthropic_messages` 端点记警告后跳过。
- 行内 `model.api_key` 只在当前配置仍指向该渠道时生效（`_inline_provider_still_in_live_profile`），不再泄漏到接管的旧会话路由。
- 官方把 P-101 的排队切换报错改成警告通知（`notification.show`），测试随官方。
- P-051 在官方代码上重做：读取 BOM 文件一律用 `utf-8-sig`；文本模式的 subprocess 全部写明 `errors=`；另加一个 AST 测试守住这条规则。
- 按官方新结构改写的补丁：
  - web_server 拆成 `web_routers/`：P-002、P-005、P-009、P-025、P-055、P-059 分别移到 `cn_fork.py`、`cn_media.py`、`oauth.py`、`memory_providers.py`。
  - tui_gateway 拆成按方法分的模块：P-011、P-036、P-046、P-086 移到 `methods_complete.py`；P-088、P-095、P-096、P-097、P-101 分散在 `model_switch.py`、`prompt_turn.py` 和 `methods_session*.py`。
  - `tools/environments` 改为 `terminal_backends`：P-016、P-019、P-020、P-042、P-050、P-052、P-054、P-058、P-061、P-103。
  - 新的存储层：P-088，以及 P-100 的 `turn_failures` 表。
  - P-104 移到 `tools/arg_coercion.py`；P-013 改用 difflib。
- 新增与移植：
  - 新增 P-110（IM 插件镜像）。
  - P-105 改为建立在官方 `security.fake_ip_ranges` 之上。
  - P-107 只保留图像路由和 ws 两部分：memory 的报错文案、技能 description 长度说明官方已等价，Copilot 那条警告在官方代码里已经不存在。
  - P-108、P-109、P-111 已移植（P-111 改到 `terminal_backends/environment_session_env.py` 的 `_wrap_command_script`）。
- **桌面端接口变化：** 官方删除了 `clarify/sudo/secret/mcp.setup/tour/preview.*/terminal.read/window.read` 的 `.respond` 方法和 `browser.controller.*`，改为服务端向客户端发 JSON-RPC 请求。桌面端必须发送 `client.capabilities {server_requests: true}`，并应答这些请求。`approval.respond` 不变。WS 契约遇到未声明的参数会返回 4000。
- 新增 P-114：macOS「已删除 WAL 持有者」扫描只看本用户的 `python*`/`hermes*` 进程和 vnode fd，超时线程会停止；单次耗时从 7–19 秒降到 2–12 毫秒。
- `09f199097c` 的 `kanban_db.connect_existing`（事件尾随器不得重建已归档看板）删除：官方 v0.23.6 归档时留下 `archived` 墓碑，`kanban_db_connect._refuse_dead_board_resurrection` 拒绝重建（#43243），已没有调用方。
- 三方比对每个 fork 改过的文件，补回合并时丢失的 fork 改动：
  - `9bd776a29d` 模型选择器兜底提示：`model_switch_providers` 给用内置目录兜底的行加 `FALLBACK_CATALOG_WARNING`（`_PickerBuild.fallback_slugs`）。
  - `8fd322f21f` 消息平台状态：`_platform_enablement` 的无 scope 分支在 `set_secret_scope({**os.environ, **env_on_disk})` 里读磁盘凭据。
  - `09f199097c` 删除 profile 时，Windows 上连同 `<alias>.bat` 旁边遗留的无扩展名 wrapper 一起删。
  - `9085490d66` 渠道配置挂起保留；已移出内核的插件平台按结构通过块校验（`gateway/channel_config._valid_block`）。
  - `pm/` 也钉到 Python 3.15（`pm/pyproject.toml`、`pm/uv.lock`）：原先还是 3.14，而 `pm/lock.json` 钉的是 3.15.2，插件安装会失败。
  - P-039：缺 Nous 认证只记 warning、不隔离；context-engine 工具在并发路径也走 compressor。
  - P-040：`_warm_platform_registry` 放到 `web_server_app` 模块级，由 lifespan 启动。
  - P-045：`update-startup-files` 补回 `import_accelerator.py`。
  - P-047：claude-code、codex、grok、antigravity-cli 技能文字（stream-json、后台运行、危险 git 操作警告）。
  - P-049：`tools/terminal_post_process.py` 改从 `tools.results` 导入（原先整个模块导入失败）；execute_code 的 terminal 桩重新传 `token_kill`、`max_lines`。
  - P-059：去掉官方 files router 里被 `cn_media` 遮住的重复 `GET /api/media`，重新生成 handler ledger。
  - P-090：computer-use、dogfood 技能的 `requires_toolsets`。
  - fork 代码里对已搬走模块的导入：`hermes_cli/_launchers.py`（frozen 判断内联，不再导入 `tools`）、`tui_gateway/cli_delegation.py`、`cron/scheduler_script.py`。
  - 7 处子进程调用补上官方不变量要求的 `stdin=subprocess.DEVNULL`；网关重启 watcher 改用 `build_subprocess_env(scrub_secrets=False, inherit_profile_home=False, extra=overlay)` 构造环境。
  - `d3ccdbdac6`：`scripts/build_model_catalog.py` 的中文镜像地址（运行时地址本来就在）。
- P-013 的模糊键名修复跳过工具在 registry 里声明的 `compat_args`。官方 `patch` 在静态 schema 之外接受 V4A 的 `mode`/`patch`；修复把 `patch` 改名成 `path`，经 `handle_function_call` 的 V4A 补丁全部失败（回归测试 `test_patch_compat_args_are_never_renamed`）。
- `scripts/ci` 的 docs-drift 基线按 fork 的配置键和 `/swarm` 重新生成；`tests/ci/test_workflow_job_graph.py` 豁免 P-067 `release-runtime.yml` 的 `runtime-v*-cn.*` tag 触发。
- P-110 镜像：根目录 `.gitignore` 的 `examples/` 把 OpenViking 插件（固定版本树里位于 `examples/hermes-plugin`）挡在提交之外；加 `!cn_plugin_mirror/**/examples/` 例外后 `cn_vendor_plugins.py --check` 通过。fork 的 release-runtime 测试改按 v0.23.6 结构：IM 适配器和记忆插件来自镜像；钉钉、企微、supermemory、mem0 的依赖直接列在 `cn-desktop`；构建用 pm/lock.json 固定的 Python。
- Hindsight（D-0061，Enzo 2026-12-07 定：隐藏，不升级 wheel）：冻结运行时保留固定的 `hindsight-client` 0.6.1（`tools/hindsight-wheels.json`），而镜像里 v0.23.6 的 hindsight 插件要求 `>=0.10.1`。Desktop 对 0.23 及以后的内核隐藏 Hindsight；strict xfail 测试 `test_hindsight_client_pin_satisfies_mirrored_plugin` 记录这个缺口，哪天升级了固定版本它会转为失败，提醒回头处理 Desktop 的隐藏。
- P-054 在 v0.23.6 上：`tools.calls._execute_tool` 不再把 `tool_call_id` 传给 `registry.dispatch`，终端无法为前台 Claude Code/Codex 委派发 `delegation.cli.output`（Desktop 只看到开始和结束）。fork 把它加回分派参数；dispatch 会按 handler 签名丢掉不接受的参数。
- P-037（改写）：v0.23.6 把非法 UTF-8 当二进制，GBK/GB18030 编码的中文文本（Windows 记事本、Excel 导出的 CSV、.bat）完全读不了。现在 `ShellFileOperations._try_read_utf16` 的 UTF-16 转码分支也处理能严格按 GB18030 解码、含中文、无 NUL、几乎没有控制字符的文件；提示语与 UTF-16 相同（编辑后会转成 UTF-8）。旧的进程内 `mbcs` 回退不移植。
- 安装（7df43dbba7 / P-070）：v0.23.6 引导脚本在克隆前就在 `HERMES_HOME` 下写 `install.log`，旧的 `--isolated-dir` 布局（数据在 `<检出目录>/data`）会让检出目录非空、克隆失败。现在 `--isolated-dir PATH` 等于 `--hermes-home PATH`：检出在 `PATH/hermes-agent`，数据在 `PATH`，uv/pip/npm 缓存在 `PATH/cache`。对旧 fork 装出来的目录（检出在 `PATH`、数据在 `PATH/data`）重跑时，沿用旧布局原地更新。Chromium 在 pm 自己的仓库里，不再导出 `PLAYWRIGHT_BROWSERS_PATH`。旧的“先 ssh 克隆”不移植，默认用 fork 的 HTTPS 地址加官方的三次重试。
- CI 运行器（Enzo，2026-12-07 定）： 官方 workflow 用 Blacksmith 运行器（`blacksmith-*`），本仓库没有，作业一直排队。全部改成 GitHub 自带运行器：`ubuntu-24.04`、`ubuntu-24.04-arm`、`windows-2025`、`windows-11-arm`、`macos-15`、`macos-latest`；旧的大规格运行器（`*-latest-NN-core`）改成 `ubuntu-latest` / `windows-latest`。`.github/actionlint.yaml` 不再声明自定义标签。`useblacksmith/checkout`（`actions/checkout` 的直接替代）和 docker workflow 里的 Blacksmith 构建器（有本地回退）不变。
- 免费运行器上的 CI（Enzo，2026-12-08 定）：Python 测试分 12 片、每片 6 个 worker（上限 45 分钟），JS 检查 90 分钟，OS 测试默认 60 分钟、Windows 8 个 worker。被供应链 `patterns` 扫描拦下的上游原样代码，按路径 + sha256 写进 `.github/supply-chain-allowlist.txt` 豁免（扫描器读取，每条注明上游版本）；`tests/tui_gateway/test_tui_gateway_server.py`（上游即 823 KiB）加入大文件白名单。`hermes_cli/config_defaults_voice.py` 改为内联判断 `sys.frozen`，安装器 products 阶段只带标准库也能导入 `hermes_cli.config`。测试调整：`test_message_timestamps` 先探测 Windows 的 1970 年前限制（Python 3.15 已取消）再断言；`test_install_ps1_stable_default` 与 install.sh 版一样用 `HERMES_REPO_URL` 指定官方仓库。
- 代码健康棘轮（Enzo，2026-12-07 定）：`scripts/code_health/config.py` 的 `ENFORCEMENT` 设为 `advisory`。fork 在 v0.23.6 之上的改动有 465 处棘轮问题（多为 blind `except Exception`、文件行数超上限），不逐个修，只提示、不让 lint 失败。官方的规则表和其余 lint 检查（ruff、各静态守卫）照旧阻塞。开关从目标分支读，而 v0.23.6 之前的 release 分支没有这个文件，所以 `cli.py` 只在目标提交没有开关文件时改读被测分支的；目标分支有开关之后，PR 仍然不能放宽自己的检查。改回 `blocking` 即恢复官方行为。
- 移出的 fork 测试（保存在维护者的 `~/.cache/hermes-qa/up0236/removed/`，没有删）：根 `package.json` 的 agent-browser（浏览器改由 pm 管理 Chromium）、dashboard sidecar 和 Electron 版本固定（web/apps，D-0035）、进程级工具定义缓存和 `tests/performance` 下 5 个文件（fork 性能替换，D-0038）。`tests/performance`、`tests/cn_plugin_mirror` 写进 `_NON_MIRROR_DIRS`。
- P-017 的重复调用提醒改到守卫观察原始结果之后再拼接（两条路径）。之前拼在前面，相同的重放看起来像“结果变了”，抵消了官方的连续成功重放守卫（#137170）。
- 按 CN 既定行为调整的官方测试（都加了 `[CN-fork] P-NNN` 注释）：P-018（Foundry 没有 key 直接报错）、P-028（强制刷新失败返回内置快照）、P-039（不隐式用 Nous/OpenRouter；恢复 fork 版 `provider_parity` 用例）、P-088（切换标记不合并）、P-104（包裹的参数被拆开）、9085490d66（坏渠道块挂起、兄弟渠道照常加载）；官方 `/steer` 改为独立的带外 user 消息（保留 fork 前缀）、clarify 改收 `questions`、`todo` 改名 `todo_list`。
- 上面之外未移植的：P-061 poll 的 `exit_code_meaning` 和 process 等待的 `block` 别名；全仓 `errors="replace"` 扫改（307028f7e1，机械改动，子进程部分由 P-051 覆盖）。按 D-0038 不移植：jobs 读缓存、单趟合并 sanitize（“Giant optimization”），相应测试已移除。
- 终端结果只在命令改变了目录时回显 `cwd`（官方行为）；CLI 委派状态回退到委派自身的 workdir。

## 2026-12-13：同步官方 v1.0.3 内核，配套 Desktop 1.0

- 官方 tag `v1.0.3`（`0d1146454c`）合并进 cn.3（`runtime-v0.23.6-cn.3`，`12620d51`），merge base 为 `a6d60eda2aa`（v0.23.6）。分支 `upgrade/core-v1.0.3`，PR 合入 `release/v1.0-stable`（从 `12620d51` 切出；`release/v0.9.0-stable` 和 cn.1–cn.3 的 tag 都不动）。用一次 merge，不逐个提交 rebase：fork 历史保持可读，冲突只解一次。
- 只跟官方内核（D-0035）：`apps/`、`website/`、文档的冲突取官方（README 保留 fork 的）。生成文件按合并后的代码重新生成，不取任何一边：`apps/shared/src/gateway-contract.*`（`scripts/gen_gateway_contracts.py`，P-041/047/096/100/109 的契约字段因此回来了）、`tests/fixtures/prompt_surface/`、`tests/hermes_cli/serve_handler_ledger.json`、`hermes_cli/data/former_config_defaults.json`、网关命令对照页、`uv.lock`（用 uv 0.12.13，官方锁文件格式需要这个版本）。
- `pyproject.toml` 版本改为 `1.0.3`，`release-runtime.yml` 才接受 `runtime-v1.0.3-cn.N`。
- 因官方已等价而删除：P-118（官方的存储包已自己发现模块）；P-075（weixin 插件 2.0.2 在 iLink 会话过期时不再睡 10 分钟，而是把适配器标为可重试的致命错误并停止轮询，退避补丁已无可改之处，`cn_plugin_mirror/patches/weixin/` 删除）。
- 预装插件从 13 个改为 14 个（Enzo，2026-12-13）：Google 模型渠道（`plugin-catalog/google.yaml` 1.1.0）在 v1.0 移出内核，现已加入 `cn_plugin_mirror/MIRROR.yaml`。`scripts/cn_bundle_plugins.py` 把它放到 `plugins/model-providers/google`，`left_core_migration.ships_bundled` 认这个目录；冻结冒烟在断网下检查 `gemini` 和 `google-ai-ultra` 已注册、模型列表里有 Gemini、left-core 迁移不要求安装（不调用 Gemini 接口）。
- 随官方删除：内置 MCP 目录（`optional-mcps/`、`hermes_cli/mcp_catalog.py`，a789234d31a）。`/api/mcp/catalog` 不再返回条目，安装返回 410；fork 对目录安装加锁、非交互的改动随之删除；`release-runtime.yml` 不再打包 `optional-mcps`。是否恢复 CN 目录待 Enzo 决定。已决定：不恢复（Enzo 12-13），内核保持官方行为，Desktop 隐藏这一栏。
- 按 v1.0.3 新结构改写：
  - P-030 / P-033：文件工具搬到 `tools/builtin/files/`。`Shell.native_read_enabled()` 在 Windows 为真，`_cat`/`_head` 走本地读取，`_CNSearcher(Searcher)` 把 `_dispatch_search` 转回 P-030 兜底。
  - P-114：macOS 句柄扫描移到 `persistence/sqlite/_state/darwinfds.py`（官方改为共享一次扫描、超时后退避）。只扫同用户、只扫 `python*`/`hermes*`、只看 vnode 句柄三条已移植；超时线程自停那部分不再需要，共享扫描不会每次打开都漏一个线程。
  - P-100：消息历史改为游标分页（`read_transcript_page`），失败回合合并用 `has_more` 和游标判断页边界。
  - P-039：压缩的 `mode` 与官方新增的 `fresh_summary` 一起透传。
  - P-028：图片路由在官方的规范化渠道调用上保留 `allow_network=False`。
  - P-051：托管配置解析用 `read_legacy_text`。
  - P-089：MCP 启动头行移到 `tools/mcp/transport.py`。
  - P-110：懒加载依赖检查在 `_scan_files` 里跳过 `cn_plugin_mirror/`；镜像按 v1.0.3 插件目录的新 SHA 重新导出（weixin 2.0.2、feishu/qqbot 2.0.1、dingtalk/wecom/yuanbao/retaindb/byterover 为 `49f0c0fa12`、honcho 1.3.0），旧 SHA 的目录删除。feishu、qqbot、openviking 的镜像补丁原样可用。
  - P-117：冻结运行时自带 rg 的分支保留在 `tools/builtin/files/search.py`。
  - 配置迁移改为 `(config, results, quiet)`、由调用方落盘：CN 的 v28（模型目录镜像）和 v34（Desktop 行内自定义渠道修复）改为直接改 `config`，用 `_record` 记录。
  - `/steer` 前缀剥离移到 `session_rules.turns.steer_marker_text`；`terminal.shell` → `HERMES_SHELL_TYPE` 移到 `hermes_cli/terminal_env.py`。
  - 与官方新参数合并保留：proxy 和 dashboard 的端口锁（`proxy_token` / `on_listening`、`external_supervisor`）、Desktop 托管时的 profile 判断（`profile_layout_root`）、冻结运行时的网关重启 watcher、footgun 的 advisory 规则、供应链白名单、MCP 注销接口（`get_manager` 改从 `tools.mcp.auth.coordinator` 导入）。
- 不变且仍需要：P-124（官方 `hermes gateway restart` 仍是停掉再替换；`restart_when_idle` 只覆盖 SIGUSR1、`/restart` 和更新暂停）、P-125、P-122、Desktop 旧的 dashboard 会话路径（`HERMES_DESKTOP=1` + `HERMES_DASHBOARD_SESSION_TOKEN`）。
- CI 运行器：官方新增的 `windows-latest-8-core-arm` 映射为 `windows-11-arm`，与其他大规格运行器标签一致。
- 逐个补丁的去留表见维护者笔记 `core-v1/patch-table-v1.md`。
- cn.1 构建失败（P-119 冒烟），未发布，修复见 #263。这个内核的首个发布是 `runtime-v1.0.3-cn.2`。
