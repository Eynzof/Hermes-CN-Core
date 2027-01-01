# 更换 Telegram 组件

Hermes 桌面版使用 [python-telegram-bot 22.8](https://pypi.org/project/python-telegram-bot/22.8/) 连接 Telegram。该组件采用 LGPL-3.0-only 许可。可在运行时目录的 `_internal/telegram/` 查看随包 Python 源码，也可从 [PyPI 下载原版源码](https://pypi.org/project/python-telegram-bot/22.8/#files)。

## 使用兼容的替代版本

1. 退出 Hermes。在 Hermes 数据根目录下新建 `<HERMES_HOME>/overrides/python/telegram/`。
2. 将替代版本的完整 `telegram` 包放进该目录，确保 `__init__.py` 直接位于此目录下。替代版本需要兼容随包依赖。
3. 重新启动 Hermes，运行 `hermes doctor`。在「Telegram 组件」一行确认显示「用户替换组件」及对应的文件路径。若初始化失败，Hermes 会记录警告并使用随包版本。
4. 要恢复原版，退出 Hermes，删除这个 `telegram` 替换目录并重启。此时诊断应显示「随包组件」。

本目录 `_internal/legal/python-telegram-bot/` 中的 [LGPL-3.0.txt](LGPL-3.0.txt) 和 [GPL-3.0.txt](GPL-3.0.txt) 保留了两份许可的完整原文。上游随包许可也保存在 `_internal/python_telegram_bot-22.8.dist-info/licenses/`。
