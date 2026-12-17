"""Tests for dependency-light shared model-language metadata/resolver."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

from src.model_languages import (
    DICTATION_LANGUAGE_CODES,
    DICTATION_LANGUAGES,
    MODEL_LANGUAGE_INFO,
    build_language_load_kwargs,
    effective_language,
)


def _config(canary="en", cohere="en"):
    return SimpleNamespace(
        model=SimpleNamespace(
            canary=SimpleNamespace(language=canary),
            cohere=SimpleNamespace(language=cohere),
        )
    )


def test_dictation_language_constants():
    assert DICTATION_LANGUAGE_CODES == ("auto", "en", "de", "ru", "uk")
    assert DICTATION_LANGUAGES == [
        ("auto", "Auto (model detects)"),
        ("en", "English"),
        ("de", "German"),
        ("ru", "Russian"),
        ("uk", "Ukrainian"),
    ]


def test_metadata_parakeet_multilingual_auto_detect():
    parakeet = MODEL_LANGUAGE_INFO["parakeet"]
    assert parakeet["type"] == "auto_detect"
    desc = parakeet["description"].lower()
    assert "25" in desc
    assert "auto" in desc
    for lang in ("en", "de", "ru", "uk"):
        assert lang in desc


def test_metadata_parakeet_speakers_matches_parakeet():
    assert "parakeet_speakers" in MODEL_LANGUAGE_INFO
    speakers = MODEL_LANGUAGE_INFO["parakeet_speakers"]
    assert speakers["type"] == "auto_detect"
    assert "25" in speakers["description"]
    assert "auto" in speakers["description"].lower()


def test_metadata_preserves_other_entries():
    for name in ("cohere", "canary", "parakeet_redux", "qwen", "granite",
                 "ark_asr_small", "moonshine", "api_endpoint"):
        assert name in MODEL_LANGUAGE_INFO
    assert MODEL_LANGUAGE_INFO["cohere"]["type"] == "requires_language"
    assert MODEL_LANGUAGE_INFO["canary"]["type"] == "requires_language"
    assert MODEL_LANGUAGE_INFO["moonshine"]["type"] == "english_only"


def test_canary_explicit_languages():
    cfg = _config(canary="fr")
    for lang in ("en", "de", "ru", "uk"):
        assert effective_language("canary", lang, cfg) == lang


def test_canary_auto_preserves_config_language():
    cfg = _config(canary="de")
    assert effective_language("canary", "auto", cfg) == "de"


def test_canary_invalid_treated_as_auto():
    cfg = _config(canary="ru")
    assert effective_language("canary", "xx", cfg) == "ru"
    assert effective_language("canary", "", cfg) == "ru"
    assert effective_language("canary", None, cfg) == "ru"


def test_cohere_en_de_override():
    cfg = _config(cohere="fr")
    assert effective_language("cohere", "en", cfg) == "en"
    assert effective_language("cohere", "de", cfg) == "de"


def test_cohere_auto_preserves_config_language_including_fr():
    cfg = _config(cohere="fr")
    assert effective_language("cohere", "auto", cfg) == "fr"


def test_cohere_ru_uk_fallback_to_config_language():
    cfg = _config(cohere="de")
    assert effective_language("cohere", "ru", cfg) == "de"
    assert effective_language("cohere", "uk", cfg) == "de"
    kwargs = build_language_load_kwargs("cohere", "ru", cfg)
    assert kwargs == {"language": "de"}


def test_cohere_invalid_treated_as_auto():
    cfg = _config(cohere="fr")
    assert effective_language("cohere", "zz", cfg) == "fr"
    assert effective_language("cohere", None, cfg) == "fr"


def test_other_models_effective_auto_and_empty_kwargs():
    cfg = _config(canary="de", cohere="fr")
    for model in ("parakeet", "parakeet_speakers", "qwen", "granite",
                  "ark_asr_small", "moonshine", "parakeet_redux", "api_endpoint"):
        assert effective_language(model, "de", cfg) == "auto"
        assert build_language_load_kwargs(model, "de", cfg) == {}


def test_canary_load_kwargs():
    cfg = _config(canary="fr")
    assert build_language_load_kwargs("canary", "uk", cfg) == {"language": "uk"}
    assert build_language_load_kwargs("canary", "auto", cfg) == {"language": "fr"}


def test_config_missing_attributes_use_default_en():
    empty = SimpleNamespace()
    assert effective_language("canary", "auto", empty) == "en"
    assert effective_language("cohere", "auto", empty) == "en"
    assert effective_language("cohere", "ru", empty) == "en"
    assert effective_language("canary", "xx", None) == "en"
    bad = SimpleNamespace(model=SimpleNamespace(canary=None, cohere=SimpleNamespace()))
    assert effective_language("canary", "auto", bad) == "en"
    assert effective_language("cohere", "auto", bad) == "en"


def test_module_imports_without_heavy_or_api_server_dependencies():
    code = (
        "import sys; import src.model_languages as m; "
        "assert 'fastapi' not in sys.modules; "
        "assert 'torch' not in sys.modules; "
        "assert 'src.api_server' not in sys.modules; "
        "assert 'parakeet' in m.MODEL_LANGUAGE_INFO"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
