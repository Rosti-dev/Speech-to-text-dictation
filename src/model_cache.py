"""Centralised model-cache configuration for SpeechRecognitionSystem.

Every entry point (desktop tray app, standalone ``--api`` server,
``python -m src.api_server``, download scripts) must redirect the
Hugging Face / torch caches to a FIXED folder inside the project, so
model weights are never downloaded to a random location (e.g. the
system drive's ``~/.cache``) and the same download is reused by all
launch paths.

The desktop app used to set these variables only in ``src/main.py``,
so a standalone API run (``run.py --api`` or ``python -m src.api_server``)
fell back to the library default ``~/.cache/huggingface`` on the C:
drive, silently re-downloading gigabytes of weights to a drive the
user wants to keep free.  This module is imported (and executed) by
every entry point before any model-related import happens, so the
variables are always in place.
"""

from __future__ import annotations

import os
from pathlib import Path

# The directory this file lives in is src/, so the project root is one up.
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Fixed cache root inside the project folder (gitignored via /models/).
# ``SRS_MODEL_CACHE`` is an opt-in override for machines whose project
# lives on a slow drive: point it at a local SSD (for example
# ``%LOCALAPPDATA%\speechrecognition\models``) and the 2+ GB NeMo/HF
# checkpoints are read from the fast disk while the source tree stays put.
_DEFAULT_MODEL_CACHE = PROJECT_ROOT / "models"
_ENV_MODEL_CACHE = os.environ.get("SRS_MODEL_CACHE", "").strip()
_MODEL_CACHE = (
    Path(_ENV_MODEL_CACHE).expanduser().resolve()
    if _ENV_MODEL_CACHE
    else _DEFAULT_MODEL_CACHE
)

# Sub-folder layout.  ``HF_HOME`` is the parent of the ``hub`` tree;
# ``HUGGINGFACE_HUB_CACHE`` points the ``hub`` tree directly at
# ``models/huggingface``; ``TORCH_HOME`` redirects the torch hub cache
# (and NeMo's model cache) into ``models/torch``.  Keeping all three
# consistent means desktop, API, and scripts share ONE set of files.
_HF_HOME = str(_MODEL_CACHE)
_HF_HUB_CACHE = str(_MODEL_CACHE / "huggingface")
_TORCH_HOME = str(_MODEL_CACHE / "torch")


def configure_model_cache() -> Path:
    """Force HF/torch caches into the project ``models/`` folder.

    Sets (overwrites, per the project's "fixed folder" policy) the
    ``HF_HOME``, ``HUGGINGFACE_HUB_CACHE`` and ``TORCH_HOME``
    environment variables and creates the cache root if needed.

    Returns the cache root :class:`~pathlib.Path`.
    """
    _MODEL_CACHE.mkdir(parents=True, exist_ok=True)
    os.environ["HF_HOME"] = _HF_HOME
    os.environ["HUGGINGFACE_HUB_CACHE"] = _HF_HUB_CACHE
    os.environ["TORCH_HOME"] = _TORCH_HOME
    return _MODEL_CACHE


# Apply immediately on import so callers that merely ``import`` this
# module (instead of calling the function) still get the redirected
# caches before any huggingface_hub / torch / nemo import runs.
configure_model_cache()
