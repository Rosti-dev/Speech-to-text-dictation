"""Tests for TranscriptionService output-destination propagation.

These tests cover the fix for: toggling "Remote client output
destination" to ``"host"`` on the client did not propagate to the
adapter after a model unload/reload cycle. The adapter's
``_output_destination`` silently reverted to ``"client"`` and the
``X-SpeechRecognitionSystem-Output-Destination`` header was never
sent, so the host never pasted the text.

Root cause: ``_toggle_remote_client_output`` calls
``_force_unload_client_model`` (which unloads the adapter) BEFORE
``update_api_endpoint_output_destination``.  When the user later
records, ``_ensure_loaded`` constructs a fresh adapter via
``get_adapter()`` and calls ``load(**self._load_kwargs)`` -- but
``_load_kwargs`` still had the OLD ``output_destination`` value, so
the new adapter never learned about the toggle.

Fix: ``update_api_endpoint_output_destination`` also writes the
new value into ``self._load_kwargs`` so that any future
``_ensure_loaded`` reload sees it.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True)
def _restore_model_registry():
    """The fake adapter must not leak into the global registry.

    These tests clear ``MODEL_REGISTRY`` and register only a fake
    ``api_endpoint``.  Without restoring it, a later test that asks
    "which local model can I fall back to?" finds an empty registry and
    picks ``api_endpoint`` -- a false failure in an unrelated file.
    """
    from src.models import service as svc_module

    original = dict(svc_module.MODEL_REGISTRY)
    try:
        yield
    finally:
        svc_module.MODEL_REGISTRY.clear()
        svc_module.MODEL_REGISTRY.update(original)


# ---------------------------------------------------------------------------
# _load_kwargs propagation
# ---------------------------------------------------------------------------


def _make_service_with_adapter():
    """Build a TranscriptionService with a fake api_endpoint adapter
    that records every output_destination it ever sees, so the test
    can assert on the post-reload behavior.
    """
    from src.models import service as svc_module
    from src.models.service import TranscriptionService

    # Reset module-level registry so test ordering does not matter.
    svc_module.MODEL_REGISTRY.clear()

    # Register a fake ``api_endpoint`` adapter that exposes the same
    # public surface as the real one: load(**kwargs), transcribe(),
    # update_output_destination(), and an ``is_loaded`` property.
    seen: dict = {"load_kwargs": [], "output_destination_via_updater": []}

    class FakeAdapter:
        def __init__(self) -> None:
            self._loaded = False
            self._output_destination = "client"

        def load(self, device: str = "auto", **kwargs) -> None:
            seen["load_kwargs"].append(dict(kwargs))
            # Honor output_destination kwarg the way the real adapter does
            self._output_destination = str(
                kwargs.get("output_destination")
                or kwargs.get("remote_output_destination")
                or "client"
            ).strip().lower() or "client"
            self._loaded = True

        def transcribe(self, audio):  # pragma: no cover -- not used here
            return ""

        def update_output_destination(self, value: str) -> None:
            self._output_destination = str(value).strip().lower() or "client"
            seen["output_destination_via_updater"].append(self._output_destination)

        def unload(self) -> None:
            self._loaded = False

        @property
        def is_loaded(self) -> bool:
            return self._loaded

    svc_module.MODEL_REGISTRY["api_endpoint"] = FakeAdapter

    service = TranscriptionService(
        model_name="api_endpoint",
        device="auto",
        url="https://127.0.0.1",
        port=9000,
        token="test-token",
        output_destination="client",  # initial state
    )
    return service, seen


def test_update_api_endpoint_output_destination_persists_to_load_kwargs():
    """The fix: after toggling to ``host`` on an already-loaded
    adapter, ``_load_kwargs`` must also reflect the new value so
    that a subsequent unload+reload cycle (via ``_ensure_loaded``)
    gives the fresh adapter the right destination.
    """
    service, seen = _make_service_with_adapter()

    # Bring up the adapter with output_destination='client'.
    service._ensure_loaded()
    assert seen["load_kwargs"][0]["output_destination"] == "client"
    assert service._load_kwargs["output_destination"] == "client"

    # Simulate what _toggle_remote_client_output does: unload the
    # adapter, then call update_api_endpoint_output_destination('host').
    service._adapter.unload()
    # Note: service._adapter is still the SAME instance (not None)
    # after unload, matching what the real flow looks like.
    assert service._adapter is not None

    ok = service.update_api_endpoint_output_destination("host")
    assert ok is True

    # The live adapter was told.
    assert seen["output_destination_via_updater"] == ["host"]

    # The CRITICAL assertion: _load_kwargs now has 'host' too, so a
    # future _ensure_loaded() that builds a brand-new adapter will
    # see the right value.
    assert service._load_kwargs.get("output_destination") == "host"


def test_update_api_endpoint_output_destination_propagates_after_reload():
    """End-to-end: after toggle -> unload -> reload (the path that
    was broken in the user's bug report), the NEW adapter's
    output_destination must be 'host', not the stale 'client'.
    """
    service, seen = _make_service_with_adapter()

    # First load: client
    service._ensure_loaded()
    assert seen["load_kwargs"][-1]["output_destination"] == "client"

    # Simulate the full toggle: unload, update, then the user
    # records again, which triggers _ensure_loaded() and creates a
    # fresh adapter.
    service._adapter.unload()
    service.update_api_endpoint_output_destination("host")

    # Force a fresh adapter (the way _ensure_loaded does it when
    # the current one is not loaded). The TranscriptionService uses
    # the same registry lookup.
    from src.models import service as svc_module
    fresh = svc_module.MODEL_REGISTRY["api_endpoint"]()
    service._adapter = fresh
    # And trigger its load with the (hopefully updated) _load_kwargs.
    service._adapter.load(device="auto", **service._load_kwargs)

    # The fresh adapter MUST have received 'host' via the load kwargs,
    # not the stale 'client'.
    last_kwargs = seen["load_kwargs"][-1]
    assert last_kwargs.get("output_destination") == "host", (
        f"After toggle+reload the new adapter got "
        f"output_destination={last_kwargs.get('output_destination')!r} "
        f"but should be 'host' (this is the bug the user reported)"
    )


def test_update_api_endpoint_output_destination_returns_false_when_not_loaded():
    """If the model name is not api_endpoint, the call is a no-op."""
    from src.models.service import TranscriptionService

    service = TranscriptionService(model_name="parakeet")
    assert service.update_api_endpoint_output_destination("host") is False


def test_update_api_endpoint_output_destination_strips_remote_alias():
    """``remote_output_destination`` (legacy alias) must not survive
    in _load_kwargs after the update -- only ``output_destination``.
    Otherwise the adapter's load() will see the legacy key and the
    caller cannot tell which one the adapter used.
    """
    service, seen = _make_service_with_adapter()
    service._load_kwargs = {
        "url": "https://127.0.0.1",
        "port": 9000,
        "remote_output_destination": "client",  # legacy alias
    }
    service._ensure_loaded()
    service._adapter.unload()
    service.update_api_endpoint_output_destination("host")
    assert "remote_output_destination" not in service._load_kwargs
    assert service._load_kwargs["output_destination"] == "host"


def test_update_destination_persists_before_the_first_load():
    """Toggling Remote Mode while the adapter is NOT loaded (fresh
    start, idle auto-unload, lost host connection) must still be
    honored by the first load. The old code returned early without
    touching ``_load_kwargs``, so the adapter was built with a stale
    "client" destination while the app suppressed its own paste --
    the first dictation of the session went nowhere."""
    service, seen = _make_service_with_adapter()
    assert service._adapter is None

    ok = service.update_api_endpoint_output_destination("host")

    assert ok is True
    service._ensure_loaded()
    assert seen["load_kwargs"][0]["output_destination"] == "host"
    assert service._load_kwargs["output_destination"] == "host"


# ---------------------------------------------------------------------------
# Startup ordering: the Remote Mode pref must be restored before the
# api_endpoint load kwargs are built
# ---------------------------------------------------------------------------


def _make_bare_app_for_kwargs(monkeypatch, persisted: dict):
    from src.main import Application

    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            api_endpoint=SimpleNamespace(
                url="https://127.0.0.1",
                port=9000,
                token="",
                timeout_seconds=120,
            )
        )
    )
    app._load_persisted = lambda key, default: persisted.get(key, default)
    app._load_api_endpoint_fallback_urls = lambda: []
    return app


def test_api_endpoint_kwargs_reads_persisted_destination_before_attribute_exists(
    monkeypatch,
):
    """``__init__`` builds the load kwargs before the
    ``_remote_client_output_destination`` attribute is set; a persisted
    Remote Mode ON must not silently degrade to "client" there."""
    app = _make_bare_app_for_kwargs(
        monkeypatch,
        {
            "remote_client_output_destination": "host",
            "api_endpoint_port": "9000",
        },
    )

    kwargs = app._api_endpoint_kwargs()

    assert kwargs["output_destination"] == "host"


def test_api_endpoint_kwargs_prefers_live_attribute(monkeypatch):
    app = _make_bare_app_for_kwargs(
        monkeypatch,
        {
            "remote_client_output_destination": "host",
            "api_endpoint_port": "9000",
        },
    )
    app._remote_client_output_destination = "client"

    kwargs = app._api_endpoint_kwargs()

    assert kwargs["output_destination"] == "client"


# ---------------------------------------------------------------------------
# Tray state: api_listening
# ---------------------------------------------------------------------------


def test_api_listening_state_registered_in_tray_palette():
    """The new ``api_listening`` state must be in the tray's
    STATE_COLORS, STATE_LABELS, and STATE_PULSE so the icon, tooltip,
    and pulse animation all reflect it.
    """
    from src.tray.tray import (
        API_LISTENING_PULSE,
        STATE_COLORS,
        STATE_LABELS,
        STATE_PULSE,
    )

    assert "api_listening" in STATE_COLORS
    assert "api_listening" in STATE_LABELS
    assert "api_listening" in STATE_PULSE
    # The pulse must include at least two distinct colors so the
    # animation is visible at-a-glance.
    assert len(API_LISTENING_PULSE) >= 2
    assert len(set(API_LISTENING_PULSE)) >= 2


def test_api_listening_label_mentions_host():
    """The tooltip for the new state must say it's transcribing
    *via* the host so the user knows the audio is leaving the
    machine (not a local model).
    """
    from src.tray.tray import STATE_LABELS

    assert "host" in STATE_LABELS["api_listening"].lower()
