# VoxNote API

Remote HTTP API for VoxNote. The safe default is local-only (`127.0.0.1`). For LAN access the recommended path is **PIN-based device pairing** from the desktop tray; `API_KEY` is retained as an advanced/headless fallback.

## Two surfaces, one server

When hosted by the desktop tray the app starts **two** Uvicorn servers, each on its own port:

| Surface | Bind | Default port | Purpose |
|---|---|---|---|
| Public | `api_host.host` (user-configurable; defaults to `127.0.0.1`) | `9000` | Transcription (`/asr`, `/v1/audio/transcriptions`), job status/cancel (`/asr/jobs/{request_id}`, `/asr/jobs/{request_id}/cancel`), pairing bootstrap (`/pair/start`, `/pair/complete`), health (`/health`). LAN-reachable when configured. |
| Admin | Always `127.0.0.1` (forced) | `9001` (`api_host.admin_port`) | Paired-device listing, per-device remote-typing approval, revocation (`/pair/devices`), model switching (`/model/switch`). Loopback-only by design. |

Splitting admin onto a loopback-only port means a LAN attacker who reaches `9000` cannot enumerate or revoke paired devices, or silently switch the host's model. The standalone CLI fallback (`python -m src.api_server` or `uvicorn src.api_server:app`) exposes both routers on a single combined app for backwards compatibility.

## Quick Start

```bash
python run.py --api
```

Server runs at `http://127.0.0.1:9000` (public surface). Loopback callers do not need credentials, which keeps local development simple.

For LAN access, you have two options:

1. **Recommended:** run the tray app on the host PC, enable **Host API Server**, then click **Pair New Device...** to mint a one-shot PIN. On each laptop, click **Connect to Host...** and enter the host endpoint and PIN. The laptop receives a long-lived bearer token automatically and stores it in `.selected_api_endpoint_token`. No `API_KEY` and no edits to `config.yaml` are required. See [Device pairing](#device-pairing) below.
2. **Advanced / headless:** set `API_KEY` and bind a LAN address. Useful when there is no tray (server, CI, container).

```bash
# Windows
set API_KEY=your-strong-token
python run.py --api --host YOUR_LAN_IP --port 9000

# Linux/Mac
export API_KEY=your-strong-token
python run.py --api --host YOUR_LAN_IP --port 9000
```

## Public surface endpoints

### GET /health

API liveness and cached inference/queue status. This endpoint never runs an
inference probe. Local model weights are published as loaded only after a
synthetic warm-up inference (and CUDA synchronization) succeeds.

```bash
curl http://localhost:9000/health
```

Response:
```json
{
  "status": "ok",
  "model": "parakeet",
  "model_loaded": true,
  "model_ready": true,
  "inference": {"ready": true, "phase": "ready", "busy_seconds": 0.0, "degraded": false},
  "queue": {"accepting": true, "active": 0, "running": 0, "queued": 0, "oldest_age_seconds": 0.0},
  "available_models": ["parakeet", "canary", "cohere", "qwen", "granite", "moonshine"],
  "max_upload_bytes": 2147483648,
  "max_audio_seconds": 21600
}
```

`max_upload_bytes` and `max_audio_seconds` advertise the effective upload and
decoded-audio safety caps after applying `api_host.max_upload_mb` /
`api_host.max_audio_minutes` overrides (the defaults above are 2 GiB and 6 h).
They are additive fields; clients can use them to validate or chunk recordings
before uploading.

### GET /ready

Same status payload as `/health` (including the cap fields), with **200** when
inference is ready and **503** while loading, warming up, unloading, failed,
stalled or stopping. Normal short busy work can still be ready to accept a
bounded queued request. Check `model_ready`, not merely `status: "ok"` or the
continued presence of loaded weights.

Warm-up output is discarded: no clipboard, paste, history, network upload, or
accuracy claim. It runs once per local model load. It does not guarantee that
a later idle/resume or driver failure cannot stall inference.

### POST /asr

Transcribe audio. Compatible with Whisper ASR Webservice format.

```bash
curl -X POST http://localhost:9000/asr \
  -F "file=@recording.wav" \
  -F "language=de" \
  -F "model=cohere"
```

Response:
```json
{
  "text": "Hallo, wie geht es Ihnen?",
  "language": "de",
  "model": "cohere",
  "duration": 3.45,
  "processing_time": 0.82
}
```

**Parameters:**
| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| file | file | Yes | Audio file (WAV, MP3, OGG, FLAC) |
| language | string | No | Language hint for **standalone** deployments (cohere/canary require one). **Ignored while hosted by the desktop app** -- no error, the field is dropped. The host owns the model language via the tray, because you may switch languages between utterances and a client-pinned language would stop the model transcribing the others. |
| model | string | No | Model to use. Defaults to server's active model |

Long recordings are supported: an upload larger than 8 MiB is streamed to a temp file on disk instead of being buffered in RAM, then transcribed in 30-minute windows that are joined into a single transcript (one paste / one response). The absolute safety caps are 2 GiB per upload and 6 h of decoded audio; `api_host.max_upload_mb` and `api_host.max_audio_minutes` (config.yaml) override those caps when set to a positive value.

**Optional headers:**

| Header | Values | Description |
|--------|--------|-------------|
| `X-SpeechRecognitionSystem-Output-Destination` | `host` | Paste the transcript into the host's active desktop window. Omit (or any other value) to keep it client-side. |
| `X-SpeechRecognitionSystem-Request-Id` | any short string | Stable id for one logical chunk, reused when the client retries the **same** audio. The host returns the first result instead of transcribing/pasting twice. |
| `X-SpeechRecognitionSystem-Text-Filters` | `on`, `true`, `1`, `yes` | Run the host's text post-processing pipeline (thinking-sound removal) over the transcript before returning/pasting it. German words are preserved unconditionally, without language detection: bare `er` (pronoun "he") and bare `um` (`um 8 Uhr`, `um zu`, `um die Ecke`) are never stripped -- only unambiguous hesitation spellings such as `umm` are removed. |
| `X-SpeechRecognitionSystem-Preview` | `on`, `true`, `1`, `yes` | `/asr` only: best-effort display-only inference on the already ready model. Never paste, load or switch models/languages, even with output targeting `host`. Maximum 8 s audio / 512 KiB upload. Skip with `503` if the API queue or native service is busy; no preview backlog. |

`/health` advertises `preview_supported` and `text_delivery_supported`. Desktop
API clients only enable recording preview when the host explicitly advertises
preview support, preventing extra unbounded work against older hosts.
`text_delivery_supported` / `remote_output_allowed` report `false` for
no-bearer callers; a valid paired-device bearer sees `true` only when both
the host-wide master switch and that device's approval are enabled, and an
invalid or revoked bearer token gets `401`.

When output targets `host`, the desktop host's enabled thinking-sound filter
also applies before paste/history, even if a legacy client omits the filter
header. The response contains that same cleaned text. For client-only output,
the host's own checkbox does not force filtering: explicit client opt-in still
controls that response. Matching is case-insensitive (`uh`, `Uh`, `UH`).

Desktop API clients forward their filter preference in this header before
host delivery. Request ID **and filter mode** are frozen per retry group and
stored in pending-audio JSON metadata for recovery. Old sidecars without a
filter field retain the old no-header scope, avoiding a new job solely because
the client was upgraded or its settings changed. Settings changes apply to
new recordings; they cannot retract previously pasted text/cached results.

**Retry safety within the running host:** active jobs never expire or get
evicted. Retries attach to the same owner; a duplicate wait timeout never
starts another inference. Completed responses have a bounded cache: 10 minutes
for explicit IDs, 3 minutes for legacy byte hashes, measured from completion.
Cache capacity is 128 results/active entries; only finished entries can be
evicted. A returned duplicate has `"duplicate": true` and skips inference/paste.

Use a new request ID for each genuine recording, even if the bytes match an
earlier dictation. Reuse its ID across retries/re-encoding/outbox recovery.
Paired-device identity survives LAN/VPN source-IP changes for both dedupe and
host paste/history continuity (`device:<id>` stays one session; legacy
`admin:<ip>` principals normalize to `admin`); output destination, endpoint and
text-filter mode remain separate scopes. Legacy clients can retry identical
upload bytes without an ID. Receipts are **not durable across a host process
restart**; this is not an exactly-once desktop-paste transaction.

**Bounded queue and transient replies:** both transcription endpoints share a
single FIFO worker, with defaults of **64 unique running/queued jobs total** and
**32 per authenticated client**. Configure `api_host.max_pending_jobs` and
`api_host.max_pending_jobs_per_client` (1–128). Admission happens before audio
decoding; waiting retries do not block model/AnyIO workers.

The larger backlog does **not** increase inference concurrency: at most one API
job runs, with up to 63 waiting. Queued uploads are not decoded until their
turn; they still consume raw-upload memory/disk space. Keep the queue bounded
and configure upload caps if many large recordings may arrive together.

If a response is not ready within 25 seconds, the server returns **503**, with
`Retry-After: 2` and `detail.code: "asr_pending"`. **Accepted work continues**;
retry the same ID to retrieve its result. `queue_full` means the new work was
not admitted; `model_not_ready` means the hosted model cannot accept new work.
`host_stopping` means admission is paused or the process is shutting down;
retain the recording and retry the same ID when the host returns.
Do not interpret these replies as transcript text or discard the recording.
HTTP disconnect/cancellation does not cancel accepted native model work, and
spilled uploads remain job-owned until completion.

Stalled inference is reported after a conservative deadline (at least 90 s,
longer for long audio). A single thread dump is recorded in
`%LOCALAPPDATA%\speechrecognition\logs\inference-stalls.log`. It does **not**
reset the GPU, unload an active adapter or automatically restart the app.

**Stopping and restarting:** toggling hosting OFF pauses admission while
already accepted jobs continue on their original service, without loading a
standalone replacement. Live HTTP worker references are retained; starting
hosting again is refused while the previous HTTP workers are still stopping.
Accepted jobs also prevent idle model unload across inference-segment gaps.
Toggling hosting does not unload/reload the model or clear accepted owners.

On full app quit the service fences new inference/loading first. Jobs that
have not started are rejected with `host_stopping`, release their upload, and
must be retried from the client's retained recording. Running native work is
not cancelled/unlocked/unloaded; results returning after quit are suppressed
before host-paste. An already-started clipboard/paste action is not a
cancellable transaction, and this does not promise crash-proof delivery.
The process keeps its single-instance guard until exit. Full app exit skips
the extra explicit model-unload/cache-flush pass; OS/CUDA context teardown
still occurs at exit. This is a mitigation, not proof of a GPU/driver fix.
Normal model switch/idle unload still work and now log unload phases and slow
loading/unloading thread diagnostics too.

Android integration notes: see [README - Android app (VoxNote)](../README.md#android-app-voxnote) and [android_app/BUILD.md](../android_app/BUILD.md).

### POST /client/text

Deliver **already recognized text** to the host desktop, without ASR inference
or model switching. Uses the same client authorization as `/asr`. Multipart or
URL-encoded form fields: `text` (max 200,000 characters), optional `model`
(history label, max 128 characters). A nonempty
`X-SpeechRecognitionSystem-Request-Id` header (max 128 characters) is required;
reuse it for retries. The host's enabled filler preference applies before paste.

Success: `{"status":"ok","text":"...","duplicate":false}`. Repeating the same
client/ID returns the first acknowledged result, without another paste.
Admission/stop/pending errors use structured `503` and `Retry-After`, like `/asr`.
Clipboard verification/paste failure is not acknowledged as success. Receipts
are bounded/in-memory (10-minute completion TTL, max 128): this is **not** an
exactly-once guarantee across host restart/cache eviction.

Desktop local-model Remote delivery saves `pending_text_*.json` atomically
before transmission. IDs, text, model label and target URL survive client
restart; tokens are not written to these files. Files are deleted only after
acknowledgment, and never silently redirected to a newly configured host.

### POST /v1/audio/transcriptions

OpenAI API-compatible endpoint.

Uses the same admission, retry-ID header and transient 503 semantics as `/asr`.

```bash
curl -X POST http://localhost:9000/v1/audio/transcriptions \
  -F "file=@recording.wav" \
  -F "language=de" \
  -F "response_format=json"
```

Response (text format, default):
```
Hallo, wie geht es Ihnen?
```

Response (json format):
```json
{
  "text": "Hallo, wie geht es Ihnen?",
  "language": "de",
  "duration": 3.45
}
```

> **Hosted mode:** when the API is served in-process by the desktop tray app, model switching is owned by the host. Any per-request `?model=` override on `/asr` or `/v1/audio/transcriptions` is rejected with HTTP `409`. Clients always transcribe through the model currently selected on the host's tray. The `language` form field is **ignored** as well (silently, for compatibility): the host's tray-selected language owns the model, so a client that sends a language hint -- or switches between languages mid-session -- can never pin or reload it. Standalone (`python -m src.api_server`) callers can override both per-request.

### GET /asr/jobs/{request_id}

Inspect the status of an explicit-ID transcription job submitted to `/asr` or
`/v1/audio/transcriptions`. Authentication matches `/asr` (paired-device
bearer, `API_KEY` bearer, or loopback). A paired device can only inspect its
own jobs; an unknown ID and another device's job both return **404** so job
existence is not leaked. Admin callers (`API_KEY` bearer or loopback) may
inspect any device's job.

The `request_id` path segment must be the explicit
`X-SpeechRecognitionSystem-Request-Id` header value (1-128 characters, longer
or blank values return **400**). Jobs submitted without that header (content
hash dedupe) have no lookup ID and return **404**. `/client/text` jobs are not
covered by this endpoint.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  http://localhost:9000/asr/jobs/chunk-0001
```

Response:
```json
{
  "request_id": "chunk-0001",
  "status": "queued",
  "cancellable": true
}
```

`status` is one of `queued`, `running`, `done`, `failed`, `cancelled` (if
several internal scopes share one ID, the reported status priority is
`running > queued > done > failed > cancelled`). `cancellable` is `true` only
while the job is `queued`; it is `false` for `running` and terminal states.
When `done`, the response includes a copy of the normal `/asr` result payload
under `payload`. For `failed`/`cancelled`, it includes
`error: {"code": ..., "message": ...}` (a user-cancelled job reports
`job_cancelled`).

Active jobs and completed results are retained in memory (completed results
use the same bounded 128-entry cache and 10-minute explicit-ID TTL as retry
dedupe). Failed and cancelled status is retained as a bounded in-memory
tombstone for **10 minutes** (max 128 entries); after expiry or a host restart
the ID returns **404**. Receipts are not durable.

### POST /asr/jobs/{request_id}/cancel

Attempt to cancel a still-queued explicit-ID transcription job. Same
authentication and ownership scoping as `GET /asr/jobs/{request_id}` (wrong
owner or unknown ID returns **404**; admin may target any device; a known
tombstone reports its terminal status with **200**). Path ID rules are the
same (1-128 characters, explicit header ID only; content-hash/no-header jobs
and `/client/text` are not cancellable through this endpoint).

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  http://localhost:9000/asr/jobs/chunk-0001/cancel
```

Response:
```json
{
  "request_id": "chunk-0001",
  "status": "cancelled",
  "cancellable": false
}
```

Cancellation is **queued-only**: it removes work that has not started yet and
never interrupts a running native inference call. If the job is already
running, the response reports `status: "running"` with HTTP **200** and the
inference continues normally. An already finished job reports `done`;
`failed`/`cancelled` report their terminal status. A cancelled queued job fails
its waiting request(s) with HTTP **409** and
`detail: {"code": "job_cancelled", "message": "Job was cancelled by the client."}`
(the job's upload is released and it is not pasted/transcribed; duplicate
waiters receive the same cancelled error and no double paste occurs). Process
shutdown cancellation keeps its existing retryable `503 host_stopping`
behavior. Cancelling before queue submission is recorded as a pending cancel
and honoured as soon as the queue future exists.

### POST /client/key

Remote-keyboard mode: the Android keyboard forwards its space, backspace and
enter keys here while the dictation target is the PC, so they drive the
active desktop window instead of the phone's editor. Authentication matches
`/asr` (paired bearer, `API_KEY` bearer, or loopback). The caller must also
pass the remote-output permission check (same as `/client/text`): paired
devices need both the host-wide master switch (`api_host.allow_remote_host_output`)
and their per-device `allow_remote_host_output` approval; denied callers get
`403` with `detail.code = "remote_output_disabled"` before key validation and
before any key is pressed. API-key/loopback callers follow the master switch.

```bash
curl -X POST http://localhost:9000/client/key \
  -H "Authorization: Bearer <token>" \
  -F "key=backspace"
```

Accepted keys: `space`, `backspace`, `enter`. Response:

```json
{"status": "ok", "key": "backspace"}
```

Key presses are user actions and are deliberately **not** deduplicated
(unlike `/asr`): every call presses the key exactly once. Unknown names are
rejected with HTTP 400.

### POST /client/logs

Receive debug-log lines and per-transcription quality reports from a paired
phone client. Authentication matches `/asr` (paired-device bearer, `API_KEY`
bearer, or loopback). The request body is capped at 64 KiB and each client IP
is rate-limited to 10 calls per minute.

```bash
curl -X POST http://YOUR_HOST_IP:9000/client/logs \
  -H "Authorization: Bearer $TOKEN" \
  -F "device_id=phone-1" \
  -F "device_name=Pixel" \
  -F "level=INFO" \
  -F "message=paired ok" \
  -F "detail=token cached" \
  -F "app_version=1.0" \
  -F "received_at=1750000000.0" \
  -F "metrics={\"language\":\"en\",\"audio_ms\":1234,\"transcribe_ms\":234,\"text_length\":56,\"text_preview\":\"first 80 chars\",\"model\":\"parakeet\",\"chunk_index\":1}"
```

Fields:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| device_id | string | Yes | Paired device id, used as the jsonl filename stem (sanitized to `[A-Za-z0-9-]`). For a paired-device bearer it must equal the authenticated device id (mismatch is rejected with 400); API-key/loopback callers keep supplying their own id. |
| device_name | string | Yes | Cosmetic label. |
| level | string | Yes | One of `INFO`, `WARN`, `ERROR`, `ASR`, `COPY`, `HEALTH`, `PAIR`, `REC`, `APP`. |
| message | string | Yes | Short message. |
| detail | string | No | Multi-line detail. |
| app_version | string | Yes | App version string. |
| received_at | float | No | Client clock seconds since epoch (best-effort; ignored if implausible). |
| metrics | string | No | JSON object of quality metrics; written to `<id>.quality.jsonl`. Fields are schema-validated; `text_preview` is stored only for owner devices (API-key/loopback or remote-output-approved paired devices) and omitted for guests. |

Response on success:

```json
{ "status": "ok", "lines": 2 }
```

Logs are appended as JSON lines under `logs/phone_clients/<device_id>.jsonl`
and quality metrics under `logs/phone_clients/<device_id>.quality.jsonl`. The
dev helper `python -m src.phone_logs` prints them grouped by device.

## Device pairing (public surface)

Pairing is the recommended way to give a laptop access to the host's API without typing or pasting secrets. The flow uses two credentials:

- **PIN** (bootstrap, single-use, ~2 min TTL, ~5 attempts, 12 hex chars). Shown by the host tray.
- **Bearer token** (long-lived). Minted by the host, returned to the client exactly once, stored locally on the client. Only the SHA-256 hash is persisted on the host (`.paired_api_clients.json`, gitignored).

The desktop tray drives the flow end to end: **Pair New Device...** on the host, **Connect to Host...** on the laptop. The endpoints below are documented for completeness; most users never call them by hand.

### POST /pair/start

Mint a fresh PIN. **Host / admin only:** loopback callers and callers presenting the `API_KEY` bearer token are allowed; remote LAN clients are rejected with `403`. This prevents an attacker on the LAN from minting their own PIN. Also per-IP rate-limited at 5 mints per 60s (returns `429` with a `Retry-After` header).

```bash
# Called by the host tray automatically; equivalent curl from the host:
curl -X POST http://127.0.0.1:9000/pair/start \
  -H "Content-Type: application/json" \
  -d '{"name_hint": "alice-laptop"}'
```

Response:
```json
{
  "session_id": "9f1c...e2",
  "pin": "A3F1B9E02C7D",
  "expires_at": 1717612345.0,
  "expires_in": 120,
  "max_attempts": 5
}
```

The `pin` field is returned once and never re-disclosed. `name_hint` is cosmetic. `session_id` is also returned for API backwards compatibility and is not part of the tray UX; the host tray only displays the PIN.

### POST /pair/complete

Submit the PIN and receive a long-lived bearer token. Remote-accessible on purpose so the new client can call it directly. Without a valid active PIN the endpoint rejects every request.

```bash
curl -X POST http://YOUR_HOST_IP:9000/pair/complete \
  -H "Content-Type: application/json" \
  -d '{"pin": "A3F1B9E02C7D", "device_name": "alice-laptop"}'
```

Response:
```json
{
  "device_id": "ab12...",
  "token": "Q1cT...long-url-safe-token",
  "name": "alice-laptop"
}
```

The client must store `token` locally (the desktop client writes it to `.selected_api_endpoint_token` automatically) and present it on every subsequent request as `Authorization: Bearer <token>`. The server only keeps the SHA-256 hash of the token. Direct API clients may still include `session_id` for backwards compatibility, but the tray pairing flow uses the PIN-only payload above.

## Admin surface endpoints (loopback only)

These endpoints are bound to `127.0.0.1:admin_port` (default `9001`). Only processes on the host machine can reach them.

### GET /pair/devices

List paired devices. **Admin only** (`API_KEY` bearer or loopback). Token hashes are never returned.

```bash
curl -H "Authorization: Bearer $API_KEY" http://127.0.0.1:9001/pair/devices
```

### PATCH /pair/devices/{device_id}

Approve or deny remote typing (host-side paste) for one paired device. **Admin only**. New devices start denied. Remote output for a paired device requires **both** the host-wide master switch (`api_host.allow_remote_host_output`) and this per-device approval; the device's next `GET /health` immediately reflects the combined result via `remote_output_allowed` and `text_delivery_supported`.

```bash
curl -X PATCH -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"allow_remote_host_output": true}' \
  http://127.0.0.1:9001/pair/devices/ab12...
```

Response:
```json
{
  "status": "ok",
  "device_id": "ab12...",
  "allow_remote_host_output": true
}
```

### DELETE /pair/devices/{device_id}

Revoke a paired device. **Admin only**. Subsequent requests from the revoked device's token are rejected as unauthenticated.

```bash
curl -X DELETE -H "Authorization: Bearer $API_KEY" \
  http://127.0.0.1:9001/pair/devices/ab12...
```

### POST /model/switch

Switch the active model on the server. **Admin only** (`API_KEY` bearer or loopback); paired-device tokens are rejected with `403`, including on the combined standalone `src.api_server:app` deployment.

```bash
curl -X POST http://127.0.0.1:9001/model/switch \
  -H "Content-Type: application/json" \
  -d '{"model": "cohere", "language": "de", "device": "auto"}'
```

Response:
```json
{
  "status": "ok",
  "model": "cohere",
  "language": "de"
}
```

> **Hosted mode:** when the API is served in-process by the desktop tray app, model switching is owned by the host. `POST /model/switch` is rejected with HTTP `409`. Clients always transcribe through the model currently selected on the host's tray. Standalone (`python -m src.api_server`) callers are unaffected.

## Model Reference

| Model | Params | Languages | VRAM | Speed | Best For |
|-------|--------|-----------|------|-------|----------|
| cohere | 2B | 14 | ~8GB | Fast | Maximum accuracy |
| canary | 1B | 25 | ~4GB | Fast | European languages |
| parakeet | 0.6B | English only | ~2GB | Ultra-fast | Real-time dictation |
| qwen | 0.6B | 52 | ~2GB | Fast | Broad language coverage |
| granite | ~2B | 6 | ~8GB | Fast | Enterprise quality |
| moonshine | ~150M | English only | ~0.5GB | Fast | CPU-only, low resource |

## Authentication

Public surface (`/health`, `/asr`, `/v1/audio/transcriptions`, `/asr/jobs/{request_id}`, `/asr/jobs/{request_id}/cancel`, `/client/text`, `/pair/start`, `/pair/complete`) accepts any of the following:

1. A **paired-device bearer token**. This is the normal LAN path. Tokens are minted by [device pairing](#device-pairing) from the tray and presented as `Authorization: Bearer <token>`.
2. The **`API_KEY` bearer token**, when one is configured. This is the advanced / headless fallback for hosts without a tray UI.
3. An **unauthenticated loopback caller**, when no `API_KEY` is set. This keeps local development frictionless.

Admin surface (`/pair/devices`, `/model/switch`) requires admin access: loopback caller, or `API_KEY` bearer.

`GET /health` is public. With a valid paired-device bearer, `remote_output_allowed` and `text_delivery_supported` require **both** the host-wide master switch (`api_host.allow_remote_host_output`) and that device's approval flag. A valid `API_KEY` bearer sees the host-wide flag. No-bearer callers receive the model/capability payload with both fields `false`. An invalid or revoked bearer token gets `401` (so clients can detect a lost/revoked pairing instead of seeing a healthy host).

Non-loopback callers without a paired token and without a matching `API_KEY` are rejected with `401`.

`/health` is always public so monitoring scripts can poll it without credentials. `/pair/start` requires admin access (loopback or `API_KEY`) and is per-IP rate-limited at 5 mints per 60s; `/pair/complete` is intentionally remote-accessible so the laptop can finish pairing, but it refuses to mint a token without a valid active PIN.

To set `API_KEY` (only needed for headless / admin use):

```bash
# Windows
set API_KEY=your-secret-key

# Linux/Mac
export API_KEY=your-secret-key
```

Then include the header in requests:

```bash
curl -H "Authorization: Bearer your-secret-key" http://localhost:9000/health
```

Never commit `API_KEY` or any paired token to `config.yaml`. The on-disk pairing store (`.paired_api_clients.json`) and the client-side token file (`.selected_api_endpoint_token`) are gitignored.

## Android Keyboard Integration

Use with a custom Android keyboard or other LAN client:

1. On the host PC, enable **Host API Server** in the tray and click **Pair New Device...** to mint a PIN.
2. In the Android client, set the server URL to `http://YOUR_PC_IP:9000`, select the model and language, then submit the PIN to `POST /pair/complete` once. Persist the returned token and send it as `Authorization: Bearer <token>` on every subsequent `/asr` request.
3. Press the microphone button to record and transcribe. The transcription uses whichever model is currently selected on the host's tray.

## Firewall

On Windows, allow inbound TCP connections on the public port (default `9000`) for private networks. The admin port (default `9001`) does not need a firewall rule because it binds to loopback only:

```powershell
New-NetFirewallRule -DisplayName "VoxNote API" -Direction Inbound -LocalPort 9000 -Protocol TCP -Action Allow -Profile Private
```
