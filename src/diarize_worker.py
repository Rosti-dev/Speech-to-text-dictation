"""Isolated speaker-diarization worker.

IMPORTANT import order: NeMo/Sortformer must be imported before torch or
soundfile on this Windows environment. Importing the Sortformer modules
after CUDA has been initialized causes a heap-corruption crash
(``0xC0000374``). This module is the only place that imports the
diarization model; the desktop app talks to it over stdin/stdout.

Protocol: one JSON object per line.
  ready:    {"ready": true, "model": ..., "device": ...}
  request:  {"id": 1, "cmd": "diarize", "wav": "C:\\...\\clip.wav"}
  response: {"id": 1, "ok": true, "segments": ["start end speaker_N", ...]}
  error:    {"id": 1, "ok": false, "error": "..."}
  quit:     {"cmd": "quit"}
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import traceback

# Model cache env vars must be set before NeMo/torch import.
from src.model_cache import configure_model_cache

configure_model_cache()

# NeMo must come before torch/soundfile in this environment. Redirect
# stdout for the imports too: an import-time banner on the protocol channel
# would corrupt the first {"ready": ...} line.
with contextlib.redirect_stdout(sys.stderr):
    from nemo.collections.asr.models import SortformerEncLabelModel  # noqa: E402

    import numpy as np  # noqa: E402
    import soundfile as sf  # noqa: E402
    import torch  # noqa: E402

DEFAULT_MODEL = "nvidia/diar_streaming_sortformer_4spk-v2.1"

# Keep a handle to the real stdout. ``main()`` redirects ``sys.stdout`` to
# stderr while the model loads, because NeMo / Hugging Face may print
# progress there; a stray write would otherwise corrupt the JSON protocol
# and make the parent time out (or read a bogus "ready" line).
_PROTOCOL_STDOUT = sys.stdout or sys.__stdout__


def send(payload: dict) -> None:
    if _PROTOCOL_STDOUT is None:  # pragma: no cover - launched with python.exe
        return
    _PROTOCOL_STDOUT.write(json.dumps(payload) + "\n")
    _PROTOCOL_STDOUT.flush()


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def main() -> int:
    model_id = os.environ.get("SRS_DIARIZATION_MODEL", DEFAULT_MODEL)
    log(f"Loading diarization model: {model_id}")
    try:
        model = SortformerEncLabelModel.from_pretrained(model_id)
        model.eval()
        device = "cuda" if torch.cuda.is_available() else "cpu"
        if device == "cuda":
            try:
                model = model.to("cuda")
            except Exception:
                log("CUDA move failed; falling back to CPU\n" + traceback.format_exc())
                device = "cpu"
        log(f"Diarization model ready on {device}")
        send({"ready": True, "model": model_id, "device": device})
    except BaseException as exc:  # noqa: BLE001 - report to the parent
        send(
            {
                "ready": False,
                "model": model_id,
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        log(traceback.format_exc())
        return 1

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            send({"ok": False, "error": f"invalid request JSON: {exc}"})
            continue

        command = str(request.get("cmd") or "")
        request_id = request.get("id")
        if command == "quit":
            send({"id": request_id, "ok": True})
            break
        if command != "diarize":
            send({"id": request_id, "ok": False, "error": f"unknown cmd: {command}"})
            continue

        try:
            wav_path = ""
            wav_path = str(request.get("wav") or "")
            audio, sample_rate = sf.read(wav_path, dtype="float32")
            if sample_rate != 16000:
                import librosa

                audio = librosa.resample(
                    np.asarray(audio, dtype=np.float32),
                    orig_sr=sample_rate,
                    target_sr=16000,
                )
            audio = np.asarray(audio, dtype=np.float32).reshape(-1)
            # Keep model progress bars/logs off the JSON stdout channel.
            with contextlib.redirect_stdout(sys.stderr):
                with torch.inference_mode():
                    output = model.diarize(
                        audio=[audio],
                        sample_rate=16000,
                        batch_size=1,
                        verbose=False,
                    )
            segments = output[0] if output else []
            send({"id": request_id, "ok": True, "segments": segments})
        except BaseException as exc:  # noqa: BLE001 - keep worker alive
            send(
                {
                    "id": request_id,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            log(traceback.format_exc())
        finally:
            # The parent normally removes the clip, but it may be killed or
            # time out while this process still holds the file open. Cleaning
            # up here prevents multi-megabyte WAVs accumulating in %TEMP%.
            if wav_path:
                try:
                    os.unlink(wav_path)
                except OSError:
                    pass

    return 0


if __name__ == "__main__":
    # Keep every accidental print (model download/load progress, library
    # banners) on stderr so stdout stays a clean one-JSON-object-per-line
    # channel. ``send()`` writes through the saved _PROTOCOL_STDOUT handle.
    with contextlib.redirect_stdout(sys.stderr):
        raise SystemExit(main())
