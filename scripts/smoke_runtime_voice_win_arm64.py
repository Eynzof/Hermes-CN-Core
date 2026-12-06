"""Windows arm64 frozen runtime: local Whisper STT is absent by design.

CTranslate2 (and so faster-whisper) has no Windows arm64 build, so the arm64
payload leaves both out (docs/windows-arm64-runtime.md). Check that the
transcription tool reports local STT as unavailable rather than failing on
import, and that the ONNX Runtime wheel that does exist for arm64 loads.
"""
from importlib.util import find_spec

import onnxruntime

assert "CPUExecutionProvider" in onnxruntime.get_available_providers()
for name in ("ctranslate2", "faster_whisper"):
    assert find_spec(name) is None, f"{name} unexpectedly bundled in the arm64 runtime"

from tools import transcription_tools  # noqa: E402

assert transcription_tools._HAS_FASTER_WHISPER is False
print(f"Windows arm64 voice payload OK: ONNX Runtime {onnxruntime.__version__}, local Whisper STT unavailable")
