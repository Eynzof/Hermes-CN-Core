"""Default Edge voice for the Chinese desktop runtime and the source CLI."""
from tools.runtime_compat import is_frozen_runtime

DEFAULT_EDGE_VOICE = "zh-CN-XiaoxiaoNeural" if is_frozen_runtime() else "en-US-AriaNeural"
