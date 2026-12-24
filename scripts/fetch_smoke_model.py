"""Download the faster-whisper tiny model for the packaged speech check.

Usage: python scripts/fetch_smoke_model.py <models folder>
Creates <models folder>/faster-whisper-tiny, verified like the app's own model downloads.
"""

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from realtime_audio_translator import models  # noqa: E402


MODEL_SHA256 = "dcb76c6586fc06cbdac6dd21f14cfd129cc4cdd9dce19bf4ffa62e59cbe6e6d1"

models.MODEL_REPOSITORIES["tiny"] = "Systran/faster-whisper-tiny"
target = models.download_model("tiny", Path(sys.argv[1]))
if hashlib.sha256((target / "model.bin").read_bytes()).hexdigest() != MODEL_SHA256:
    raise SystemExit("faster-whisper-tiny does not match its pinned hash")
# The app accepts install markers only for its own model list.
(target / models.MODEL_MARKER).unlink()
