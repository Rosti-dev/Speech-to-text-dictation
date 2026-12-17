"""Persisted "load model on startup" preference."""

from __future__ import annotations

from src.user_prefs import (
    UserPrefs,
    _from_dict,
    _to_dict,
    load_user_prefs,
    update_pref,
)


def test_default_is_on():
    assert UserPrefs().load_model_on_startup is True
    assert UserPrefs().model.load_on_startup is True


def test_roundtrips_through_dict():
    prefs = UserPrefs()
    prefs.load_model_on_startup = False

    restored = _from_dict(_to_dict(prefs))

    assert restored.load_model_on_startup is False


def test_update_pref_persists_to_disk(tmp_path):
    target = tmp_path / "user_prefs.json"
    update_pref(path=target, load_model_on_startup=False)

    assert load_user_prefs(path=target).load_model_on_startup is False

    update_pref(path=target, load_model_on_startup=True)
    assert load_user_prefs(path=target).load_model_on_startup is True
