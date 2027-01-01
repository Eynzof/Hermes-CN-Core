# Hermes 桌面运行时第三方组件声明

下列路径均相对于解压后的运行时目录。`<HERMES_HOME>` 指用户的 Hermes 数据根目录。各组件适用各自的许可。

## 仪表盘

仪表盘构建使用 `gsap` 3.15.0，它是 `@nous-research/ui` 的可选同级依赖。仪表盘产物位于 `hermes_cli/web_dist`，构建工具会移除未使用的模块。`gsap` 适用 Webflow 的 [GSAP Standard "No Charge" License](https://gsap.com/standard-license/)。该许可未获 OSI 认可（non-OSI），使用与再分发须遵守链接中的条款。

## 可替换的 Python 组件

- [python-telegram-bot 22.8](https://pypi.org/project/python-telegram-bot/22.8/#files) 采用 LGPL-3.0-only。源码位于 `_internal/telegram/`。可将兼容版本放入 `<HERMES_HOME>/overrides/python/telegram/`。许可全文和[替换说明](python-telegram-bot/README.zh-CN.md)位于 `_internal/legal/python-telegram-bot/`。
- [edge-tts 7.3.1](https://pypi.org/project/edge-tts/7.3.1/#files) 采用 LGPL-3.0-only，字幕模块 `srt_composer.py` 采用 MIT 许可。源码位于 `_internal/edge_tts/`。可将兼容版本放入 `<HERMES_HOME>/overrides/python/edge_tts/`。GPL 全文和[替换说明](edge-tts/README.zh-CN.md)位于 `_internal/legal/edge-tts/`。LGPL 与 MIT 原文见 `_internal/edge_tts-7.3.1.dist-info/licenses/LICENSE`。

替换后请重启并运行 `hermes doctor` 查看加载来源。删除对应的替换目录并重启即可恢复随包版本。

## 命令行工具

- [Node.js](https://github.com/nodejs/node/blob/main/LICENSE) 采用 MIT 许可。完整许可及其所含第三方组件声明见 `node/LICENSE`。
- [ripgrep](https://github.com/BurntSushi/ripgrep) 可选用 MIT 或 Unlicense。随包许可文件位于 `_internal/ripgrep/`。

## 编解码依赖

桌面冻结包显式排除 `pillow-heif` 和 PyAV（`av`），避免引入其预编译包中的 GPLv2 编码库 `libx264` 和 `libx265`。这一打包规则仅适用于桌面运行时。
