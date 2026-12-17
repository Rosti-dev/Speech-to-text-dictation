"""Smoke test that exercises the full pairing flow end-to-end.

This is a single-shot script (not a pytest) used for local verification.
It demonstrates the entire flow:

    1. /health is public.
    2. /pair/start returns a PIN (admin path; runs from loopback here,
       which is the canonical host-tray path).
    3. /pair/complete mints a bearer token using PIN-only (no session
       id is required from the client; the host locates the unique
       active session by PIN hash).
    4. /pair/devices lists paired devices (admin path).
    5. /asr accepts the paired bearer.
    6. DELETE /pair/devices/{id} revokes a device.
    7. The on-disk store contains only the token hash, not the plaintext.

Note: the security boundary for the PIN-mint step is enforced by the
``_is_admin_request`` gate. The FastAPI ``TestClient`` uses host name
``testclient`` which is treated as loopback, so this script implicitly
exercises the host tray's admin path. A real LAN attacker calling
``/pair/start`` from a non-loopback address is rejected with ``403``.
The PIN-only ``/pair/complete`` path is intentionally remote-accessible
so a fresh laptop can bootstrap; brute force is contained by per-session
attempts (and aggregated across active sessions on the PIN-only path).
"""

import io
import sys
import tempfile
import wave
from pathlib import Path
from unittest.mock import MagicMock

# Make ``src`` importable when this script is run directly with
# ``python tests/smoke_pairing.py``. Python puts the script's directory
# (``tests/``) on ``sys.path``, not the repo root, so we add the parent
# directory before importing anything from the project.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fastapi.testclient import TestClient

from src import api_server


def _wav_bytes() -> bytes:
    """A tiny valid WAV file (50 ms of silence at 16 kHz mono)."""
    import numpy as np

    audio = np.zeros(800, dtype=np.float32)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(audio.tobytes())
    return buf.getvalue()


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / ".paired_api_clients.json"
        api_server.set_pairing_storage_path(store)
        api_server.set_api_key(None)

        svc = MagicMock()
        svc.model_name = "parakeet"
        svc.is_model_loaded = True
        svc.available_models = ["parakeet", "moonshine"]
        svc.transcribe.return_value = "mock transcript"
        api_server.set_external_service(svc)

        with TestClient(api_server.app) as client:
            r = client.get("/health")
            print(f"/health: {r.status_code} status={r.json()['status']}")

            r = client.post("/pair/start", json={"name_hint": "demo"})
            start = r.json()
            print(
                f"/pair/start: {r.status_code} pin={start['pin']} "
                f"ttl={start['expires_in']}s"
            )

            r = client.post(
                "/pair/complete",
                json={
                    "pin": start["pin"],
                    "device_name": "Demo Laptop",
                },
            )
            complete = r.json()
            print(
                f"/pair/complete (PIN-only): {r.status_code} "
                f"device_id={complete['device_id'][:8]}... "
                f"token_len={len(complete['token'])}"
            )

            r = client.get("/pair/devices")
            devices = r.json()
            print(
                f"/pair/devices: {r.status_code} count={len(devices)} "
                f"first.name={devices[0]['name']}"
            )

            r = client.post(
                "/asr",
                files={"file": ("a.wav", _wav_bytes(), "audio/wav")},
                headers={"Authorization": f"Bearer {complete['token']}"},
            )
            print(
                f"/asr with paired token: {r.status_code} "
                f"text={r.json().get('text', '')!r}"
            )

            r = client.delete(f"/pair/devices/{complete['device_id']}")
            print(
                f"DELETE /pair/devices/{{id}}: {r.status_code} "
                f"revoked={r.json()['revoked']}"
            )

            r = client.get("/pair/devices")
            d = r.json()[0]
            print(
                f"After revoke: revoked={d['revoked']} "
                f"revoked_at_set={d['revoked_at'] is not None}"
            )

        on_disk = store.read_text(encoding="utf-8")
        assert complete["token"] not in on_disk, (
            "Plaintext token must not be on disk!"
        )
        assert "token_hash" in on_disk
        print("On-disk store: plaintext token absent, only token_hash present.")

        api_server.set_external_service(None)
        api_server.set_pairing_storage_path(None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
