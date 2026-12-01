# 更换默认朗读组件

Hermes 桌面版默认使用 Edge 朗读。随包提供 edge-tts 7.3.1 的 Python 源码，安装目录中的 `_internal/edge_tts/` 可供查看。该版本的原始源码可在 <https://pypi.org/project/edge-tts/7.3.1/#files> 下载。

要使用兼容的替代版本，请在自己的 Hermes 数据根目录中新建 `overrides/python/edge_tts/`，放入包含 `__init__.py` 的完整组件，然后重新启动 Hermes。在 `hermes doctor` 中可查看当前加载来源。删除这个替换目录再重启，即可恢复随包版本。

上游的完整许可保存在 `edge_tts-7.3.1.dist-info/licenses/LICENSE`，其中含 LGPL-3.0 及字幕组件的 MIT 声明。本目录另附 GPL-3.0 全文。
