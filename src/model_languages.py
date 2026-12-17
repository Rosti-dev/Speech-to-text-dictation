"""Shared model-language metadata and resolution helpers.

Dependency-light: stdlib only. Importable from the desktop app without
pulling in FastAPI, torch, or any model runtime.
"""

DICTATION_LANGUAGE_CODES = ("auto", "en", "de", "ru", "uk")

DICTATION_LANGUAGES = [
    ("auto", "Auto (model detects)"),
    ("en", "English"),
    ("de", "German"),
    ("ru", "Russian"),
    ("uk", "Ukrainian"),
]

MODEL_LANGUAGE_INFO = {
    "cohere": {
        "type": "requires_language",
        "languages": {
            "en": "English",
            "fr": "French",
            "de": "German",
            "it": "Italian",
            "es": "Spanish",
            "pt": "Portuguese",
            "el": "Greek",
            "nl": "Dutch",
            "pl": "Polish",
            "zh": "Chinese",
            "ja": "Japanese",
            "ko": "Korean",
            "vi": "Vietnamese",
            "ar": "Arabic",
        },
        "description": "Cohere Transcribe 2B - #1 on Open ASR Leaderboard (5.42% WER)",
    },
    "canary": {
        "type": "requires_language",
        "languages": {
            "en": "English",
            "de": "German",
            "es": "Spanish",
            "fr": "French",
            "it": "Italian",
            "pt": "Portuguese",
            "ru": "Russian",
            "zh": "Chinese",
            "ja": "Japanese",
            "ko": "Korean",
            "pl": "Polish",
            "nl": "Dutch",
            "tr": "Turkish",
            "ar": "Arabic",
            "cs": "Czech",
            "fi": "Finnish",
            "el": "Greek",
            "hu": "Hungarian",
            "ro": "Romanian",
            "sk": "Slovak",
            "uk": "Ukrainian",
            "ca": "Catalan",
            "da": "Danish",
            "sv": "Swedish",
            "no": "Norwegian",
        },
        "description": "NVIDIA Canary 1B v2 - 25 European languages",
    },
    "parakeet": {
        "type": "auto_detect",
        "languages": {},
        "description": (
            "NVIDIA Parakeet TDT 0.6B v3 - 25 European languages "
            "incl. en/de/ru/uk, auto-detect, CPU/GPU"
        ),
    },
    "parakeet_speakers": {
        "type": "auto_detect",
        "languages": {},
        "description": (
            "Parakeet + Speaker Diarization - 25 European languages, "
            "auto-detect (experimental)"
        ),
    },
    "parakeet_redux": {
        "type": "auto_detect",
        "languages": {},
        "description": "Moondream Parakeet Redux - ternary 178 MB, 25 languages, auto-detect, CPU/CUDA",
    },
    "qwen": {
        "type": "auto_detect",
        "languages": {},
        "description": "Qwen3-ASR 0.6B - 52 languages, auto-detect",
    },
    "granite": {
        "type": "auto_detect",
        "languages": {},
        "description": "IBM Granite 4.0 1B - 6 languages, auto-detect",
    },
    "ark_asr_small": {
        "type": "auto_detect",
        "languages": {},
        "description": "ARK-ASR 0.6B - 19 languages, auto-detect, CPU/GPU",
    },
    "moonshine": {
        "type": "english_only",
        "languages": {"en": "English"},
        "description": "Moonshine Streaming Medium - English only, CPU-friendly",
    },
    "api_endpoint": {
        "type": "remote_endpoint",
        "languages": {},
        "description": "Remote SpeechRecognitionSystem API endpoint",
    },
}


def _config_model_language(config, model_name: str, default: str = "en") -> str:
    """Read ``config.model.<model_name>.language`` tolerantly."""
    model_cfg = getattr(config, "model", None)
    sub_cfg = getattr(model_cfg, model_name, None)
    language = getattr(sub_cfg, "language", default)
    if not isinstance(language, str) or not language:
        return default
    return language


def _normalize_requested(requested) -> str:
    if not isinstance(requested, str):
        return "auto"
    value = requested.strip().lower()
    return value if value else "auto"


def effective_language(model_name: str, requested: str, config) -> str:
    """Return the effective language code for ``model_name``.

    - Canary supports en/de/ru/uk explicitly; "auto" or an invalid code
      keeps the configured canary language.
    - Cohere supports en/de explicitly; "auto"/invalid keeps the
      configured cohere language, and ru/uk (unsupported by Cohere) also
      falls back to the configured cohere language.
    - All other models auto-detect and return "auto".
    """
    req = _normalize_requested(requested)

    if model_name == "canary":
        if req in ("en", "de", "ru", "uk"):
            return req
        return _config_model_language(config, "canary", "en")

    if model_name == "cohere":
        if req in ("en", "de"):
            return req
        return _config_model_language(config, "cohere", "en")

    return "auto"


def build_language_load_kwargs(model_name: str, requested: str, config) -> dict:
    """Build the language-related load kwargs for ``model_name``.

    Only canary and cohere take a ``language`` load kwarg; every other
    model returns an empty dict and is unaffected.
    """
    if model_name in ("canary", "cohere"):
        return {"language": effective_language(model_name, requested, config)}
    return {}
