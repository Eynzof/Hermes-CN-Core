# Windows arm64 runtime（win32-arm64）

`release-runtime` 在 GitHub 托管的 `windows-11-arm` runner 上原生构建
`hermes-agent-cn-runtime-win32-arm64`：arm64 CPython 3.14（setup-python）、
arm64 wheel、PyInstaller 的 arm64 bootloader、Node 官方 `win-arm64` 包、
SQLite 官方 `sqlite-dll-win-arm64`。产物命名、签名 manifest
（`<channel>-win32-arm64.json`）和其他平台一致，Desktop 按 `current_arch()`
（arm64）取用。

在 Desktop 正式发布 arm64 包、并在真实 arm64 Windows 设备上验收之前，这个
job 是**可选**的：`continue-on-error`，release 汇总只要求原来四个平台，arm64
产物存在时一并校验、一并进草稿。

## 与锁文件的差异

以下锁定版本在 PyPI 上没有 cp314 win_arm64 wheel（2026-12-06 用
`uv.lock` 逐包核对）。arm64 job 不在 runner 上从 sdist 编译，改为：

| 包 | 锁定版本 | arm64 处理 | 影响 |
| --- | --- | --- | --- |
| cryptography | 50.0.0 | 装 51.0.1（首个带 win_arm64 abi3 wheel 的版本） | 无功能差异；版本比其他平台新一个大版本 |
| brotli | 1.2.0 | 装 1.2.1 | 无 |
| ciso8601 | 2.3.3 | 装 2.4.1 | 无 |
| httptools | 0.7.1 | 装 0.9.0 | 无（uvicorn HTTP 解析） |
| ruamel-yaml-clib | 0.2.15 | 不装 | ruamel.yaml 退回纯 Python 实现，略慢 |
| ctranslate2 / faster-whisper | 4.7.1 / 1.2.1 | 不装（ctranslate2 没有任何 Windows arm64 构建，也没有 sdist） | **本地 Whisper 语音识别及其 Silero VAD 不可用**；云端 STT 不受影响 |
| grpcio（连同 qdrant-client、mem0ai） | 1.81.1 | 不装：没有 arm64 wheel，sdist 用 MSVC arm64 编译报 D8016（`/std:c++17` 与 `/std:c11` 冲突） | **mem0 记忆提供方在 arm64 上不可用**（qdrant-client 顶层导入 grpc，mem0ai 又导入 qdrant-client）；其他记忆提供方不受影响 |
| firecrawl-anydoc | 0.2.4 | 不装（只有 x64 wheel，Rust sdist） | `read_file` 的 PDF/Office 文档转换不可用（`read_extract._anydoc()` 返回 None） |

另外，pywinpty 的 win_arm64 wheel 只带 ConPTY 后端（`OpenConsole.exe`、`conpty.dll`），没有旧的 winpty agent；Windows 11 本来就走 ConPTY，不影响终端。

实际装进构建环境的完整列表在 job 的 `diagnostics/win32-arm64-installed.txt`。

`scripts/smoke_runtime_voice_win_arm64.py` 代替 `smoke_runtime_voice.py`，
确认上面几项确实缺席、且转写工具把本地 STT 报为不可用而不是导入崩溃。

以后若 grpcio 出了 win_arm64 wheel，或 qdrant-client/mem0 不再顶层导入 grpc，
把 `mem0ai qdrant-client grpcio` 从工作流的 `--no-install-package` 列表、
`mem0_collect` 和 `mem0_dist` 的 arm64 分支里拿掉即可恢复。

## Python 3.15

内核升级到 Python 3.15 后要重新核对：上表各包和 numpy、onnxruntime、
pydantic-core、pywin32、pywinpty 等需要 cp315 win_arm64 wheel。可以用
`uv export --locked --extra cn-desktop` 加 `uv pip install --dry-run
--python-platform aarch64-pc-windows-msvc --python-version 3.15
--only-binary :all:` 逐包检查。

## 签名

和 x64 一样：Windows Authenticode 可选、目前不签；Ed25519 manifest 签名和
压缩包哈希是强制的。
