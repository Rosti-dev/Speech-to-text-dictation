# VoxNote API

Remote HTTPS API for VoxNote. The public surface is **HTTPS-only** (TLS >= 1.2, self-signed host identity pinned by clients; no plaintext HTTP fallback). The safe default is local-only (`127.0.0.1`). For LAN access the recommended path is **pairing v3** (matching code + host Allow) from the desktop tray; the hidden legacy PIN fallback and `API_KEY` remain as advanced/headless fallbacks.

## Two surfaces, one server

When hosted by the desktop tray the app starts **two** Uvicorn servers, each on its own port:

| Surface | Bind | Default port | Purpose |
|---|---|---|---|
| Public (HTTPS) | `api_host.host` (user-configurable; defaults to `127.0.0.1`) | `9000` | Transcription (`/asr`, `/v1/audio/transcriptions`), job status/cancel (`/asr/jobs/{request_id}`, `/asr/jobs/{request_id}/cancel`), client helpers (`/client/text`, `/client/key`, `/client/logs`), pairing (`/pair/begin`, `/pair/complete`, `/pair/me`), health (`/health`, includes `host_id`). LAN-reachable when configured. |
| Admin (loopback HTTP) | Always `127.0.0.1` (forced) | `9001` (`api_host.admin_port`) | Pairing mode (`GET`/`POST /pair/mode`), legacy admin pairing session control (`POST /pair/start`, `GET /pair/session/{id}`, `POST /pair/session/{id}/decision`), paired-device listing/approval/revocation (`/pair/devices`), model switching (`/model/switch`). Loopback-only by design. |

Splitting admin onto a loopback-only port means a LAN attacker who reaches `9000` cannot start pairing sessions, read pairing codes, enumerate/revoke paired devices, or silently switch the host's model. The standalone CLI fallback (`python run.py --api`) serves both routers on one combined **HTTPS** port; its admin routes remain protected by `_is_admin_request` (loopback or `API_KEY`). Direct `uvicorn src.api_server:app` without SSL flags is unsupported for LAN because the public API is HTTPS-only. TestClient / in-process tests still exercise the combined app directly.

## Quick Start

```bash
python run.py --api
```

The public surface runs at `https://127.0.0.1:9000` with the host's persistent self-signed identity certificate; loopback callers do not need credentials, which keeps local development simple. The host identity lives at `%LOCALAPPDATA%\speechrecognition\host_identity.bin` (DPAPI-encrypted) on Windows or `$XDG_DATA_HOME/speechrecognition/host_identity.json` (mode 0600) on POSIX; `SRS_HOST_IDENTITY_PATH` overrides it for tests/tools. Never commit or copy the identity key. The admin surface stays loopback HTTP on `127.0.0.1:9001`.

For LAN access, you have two options:

1. **Recommended:** run the tray app on the host PC and turn on **Pairing mode** via the tray **Pairing Mode** submenu, or open **Pair New Device...**. Both open the modeless **Pairing Mode** window (titled `Pairing Mode - VoxNote`) and turn on **Host API Server** automatically if needed; a tray preset enables pairing mode for the chosen duration (5/15/60 minutes or until turned off), while **Pair New Device...** turns it on for 15 minutes if it was off. The preset-enabled window stays on when closed (mode was enabled from the tray). On each phone/laptop, click **Connect to Host...** (or Android **Pair with host**), enter the `https://` host address shown in the Pairing Mode window, pick the role (Guest default / Owner), and tap **Pair**. The client's `POST /pair/begin` creates a pairing request (the host no longer pre-creates a session and there is no **Start** click); a pairing-request popup on the host shows the matching code. Compare the codes on both screens, tap **Codes match** on the phone, then click **Allow** on the host. The client calls `GET /pair/me` before saving the token, pinned certificate and `host_id` (`.selected_api_endpoint_token`, `.selected_api_endpoint_cert`, `.selected_api_endpoint_host_id`). No `API_KEY` and no edits to `config.yaml` are required. See [Device pairing](#device-pairing) and [Pairing mode](#pairing-mode) below.
2. **Advanced / headless:** set `API_KEY` and bind a LAN address. Useful when there is no tray (server, CI, container).

```bash
# Windows
set API_KEY=your-strong-token
python run.py --api --host YOUR_LAN_IP --port 9000

# Linux/Mac
export API_KEY=your-strong-token
python run.py --api --host YOUR_LAN_IP --port 9000
```

> **TLS note:** the public API is HTTPS-only. The `curl` examples for the public surface pass `-k` because the host uses a self-signed identity certificate; only use `-k` for local testing. Real clients must pin/verify the host certificate (the desktop client pins the cert PEM and `host_id`), never fall back to plaintext HTTP. Admin examples use loopback HTTP at `http://127.0.0.1:9001`.

## Public surface endpoints

### GET /health

API liveness and cached inference/queue status. This endpoint never runs an
inference probe. Local model weights are published as loaded only after a
synthetic warm-up inference (and CUDA synchronization) succeeds.

```bash
curl -k https://localhost:9000/health
```

Response:
```json
{
  "status": "ok",
  "model": "parakeet",
  "model_loaded": true,
  "model_ready": true,
  "host_id": "3f2a...64-hex",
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
curl -k -X POST https://localhost:9000/asr \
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
curl -k -X POST https://localhost:9000/v1/audio/transcriptions \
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
curl -k -H "Authorization: Bearer $TOKEN" \
  https://localhost:9000/asr/jobs/chunk-0001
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
curl -k -X POST -H "Authorization: Bearer $TOKEN" \
  https://localhost:9000/asr/jobs/chunk-0001/cancel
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
curl -k -X POST https://localhost:9000/client/key \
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
curl -k -X POST https://YOUR_HOST_IP:9000/client/logs \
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
| device_id | string | Yes | Used as the jsonl filename stem (sanitized to `[A-Za-z0-9-]`). For a paired-device bearer the server ignores this field and files the entry under the authenticated device id (older Android clients derived a local id from the token hash); API-key/loopback callers keep supplying their own id. |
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

## Device pairing (pairing v3, public HTTPS surface)

Pairing gives a phone/laptop access without typing or pasting secrets. The primary flow is **method 3: matching code + host Allow**:

- **Host identity:** the host keeps a persistent ECDSA P-256 self-signed X.509 certificate. `host_id` (and `spki_sha256`) is the lowercase hex SHA-256 of the DER SubjectPublicKeyInfo (SPKI), 64 hex characters, and is advertised on `GET /health`. Losing or replacing the identity file changes `host_id` and forces every client to Forget host and re-pair.
- **Roles:** `guest` (default; transcribe only, `scopes: ["transcribe"]`) and `owner` (transcribe + remote host output allowed by default, `scopes: ["transcribe", "remote_output"]` while the per-device flag is true). The client requests a role in `POST /pair/begin` (`"role": "guest"` default, or `"owner"`); the host operator sees the wanted role and clicks **Allow** to grant it. `owner` requests require host pairing mode's **Allow Owner (PC output) requests** (`allow_owner`) to be on, otherwise `403 pair_role_not_allowed`. Admin `PATCH /pair/devices/{id}` can override the per-device flag after pairing. Legacy host-origin sessions (`POST /pair/start`) still have a host-chosen role.
- **SAS matching code:** 12 base32 characters shown as `XXXX-XXXX-XXXX` (60 bits, monospace on both screens). Both sides derive it from the session id, role, nonces, ephemeral P-256 SPKI keys and the host certificate SPKI. The client must compute it locally from the certificate it observed on the TLS connection; a code sent by the server is never trusted.
- **Bearer token:** long-lived; returned by `/pair/complete` only after the client confirms the code AND the host operator clicks Allow. Only the SHA-256 hash is stored on the host in `.paired_api_clients.json` (store version 3, gitignored; legacy v1/v2 stores are refused wholesale, never rewritten on read, and old tokens are invalid).
- **`/pair/me` confirmation:** every paired client must call `GET /pair/me` immediately after pairing (the desktop client does this before persisting anything). Devices start unconfirmed (`confirmed_at: null`); devices still unconfirmed 15 minutes after pairing are auto-revoked on the next bearer lookup, so `/health` and protected endpoints reject them.

Phone-origin pairing requests may be multiple concurrently: up to `MAX_PENDING_PAIRING_REQUESTS = 4` live phone-origin sessions (`claimed`/`phone_confirmed`/`approved`), each with its own session id, claim token, matching code and host UI entry. A legacy host-origin session created by admin `POST /pair/start` still exists at most one at a time and is replaced when a new one is started. Every session/request TTL is 120 seconds from creation. Terminal sessions are retained in memory for ~5 minutes after expiry/finish so clients receive `pair_expired`/`pair_cancelled`/`pair_denied`, and a repeated approved poll returns the same token response.

### Pairing mode

Host **Pairing mode** is the in-memory gate for client-initiated pairing. It is **OFF at app start**, **never persisted**, and auto-expires after the chosen duration. Turning it on is what allows `POST /pair/begin` to create a phone-origin pairing request; when it is off or expired the host creates no state and shows no window/popup/notification (debug log only).

Admin routes (admin listener: loopback or `API_KEY`):

#### GET /pair/mode

Returns the current pairing-mode status:

```json
{
  "enabled": true,
  "expires_at": 1798284000.0,
  "expires_in": 847,
  "indefinite": false,
  "pending_requests": 1,
  "allow_owner": false
}
```

| Field | Type | Meaning |
|---|---|---|
| `enabled` | bool | Pairing mode is currently on (and not expired). |
| `expires_at` | float \| null | Unix timestamp when mode auto-expires; `null` when indefinite or off. |
| `expires_in` | int \| null | Seconds left; `null` = until turned off (indefinite), `0` = off. |
| `indefinite` | bool | Mode is on until turned off (no TTL). |
| `pending_requests` | int | Live sessions currently in `created`, `claimed` or `phone_confirmed`. |
| `allow_owner` | bool | Owner (PC output) requests are allowed; defaults `false` at startup and persists while the app runs, even while mode is off. |

#### POST /pair/mode

Admin only. Body: `{"enabled": bool, "ttl_seconds": int|null, "allow_owner": bool}` (`ttl_seconds` and `allow_owner` optional).

- `enabled: true` with `ttl_seconds` omitted/`null`/`0` = on until turned off (`indefinite: true`).
- `ttl_seconds` otherwise must be an integer `1..7200`; anything else returns `400 pair_invalid_claim` with message `ttl_seconds must be 1..7200 or null`.
- `enabled: false` turns mode off (`ttl_seconds` ignored; an optional `allow_owner` is still applied).
- `allow_owner` is optional; it defaults to `false` at startup and persists while the app runs, even while mode is off.
- Returns the `GET /pair/mode` status object.

```bash
curl -X POST http://127.0.0.1:9001/pair/mode \
  -H "Content-Type: application/json" \
  -d '{"enabled": true, "ttl_seconds": 900, "allow_owner": true}'
```

#### Pairing-mode rules

- **TTL and cap:** every request has a 120s TTL. The pending-request cap is `MAX_PENDING_PAIRING_REQUESTS = 4` live phone-origin sessions (`claimed`/`phone_confirmed`/`approved`); a begin beyond the cap returns `429 pair_busy`. A new request from the same source IP + same device name replaces that device's existing still-`claimed` request. The per-IP `/pair/begin` rate limit of 10/min is unchanged and is charged for all attempts, including attempts made while mode is off.
- **OFF guarantee:** when mode is off or expired and no host-origin session is being claimed, `POST /pair/begin` returns `409 pair_mode_off` and creates **no** session/state; the host shows no window, popup or notification (debug log only).
- **Cancellation and expiry:** turning mode off or mode expiry cancels pending **phone-origin** sessions in `created`/`claimed`/`phone_confirmed` (the phone poll receives `403 pair_cancelled`). Already-approved sessions and host-origin (`POST /pair/start`) sessions are **not** cancelled and complete normally. Mode off blocks new phone-initiated begins with `pair_mode_off`. Expiry ordering: a session past its own `expires_at` is reported as expired first (`410 pair_expired`) before mode cancellation applies.
- **Legacy/admin flow:** admin `POST /pair/start` (role `guest`|`owner`) remains for tools, legacy and headless use. If a host-origin live session exists, `/pair/begin` claims it whether pairing mode is on or off; its host-chosen role wins and the response `role` is authoritative for the SAS code. Other live host-origin states return `409 pair_session_claimed`.

#### Host UI behavior

- **Tray:** a **Pairing Mode** submenu with Off / On for 5 minutes / On for 15 minutes / On for 60 minutes / On until turned off (checked marker on the active preset), a status line, and an **Allow Owner (PC output) requests** checkbox. A check mark is derived from the status when the mode was enabled through the admin API (`POST /pair/mode`) and no tray preset was stored: it maps 5/15/60 minutes and indefinite to their presets; unknown TTLs check no preset while the status line still shows the countdown. When enabling succeeds from the tray, the main loop also opens (or raises) the Pairing Mode window, showing the endpoint rows, instructions and live requests, with `turn_off_on_close=False` (closing it keeps the mode on; an already-open window has that flag cleared). Enabling pairing mode from the tray or the Pair New Device window first ensures **Host API Server** is on (auto-starts it and persists `api_host_enabled=true`, same as before); if hosting fails to start, pairing mode stays off, the existing host-start error dialog is shown, and no window is requested. Turning **Host API Server** off also turns pairing mode off.
- **Pair New Device...** opens a modeless **Pairing Mode** window (titled `Pairing Mode - VoxNote`). It turns pairing mode on for 15 minutes if it was off (closing the window then turns mode off); if mode was already on (tray/admin), closing keeps it on. The window shows the countdown, `https://` endpoint rows (LAN + Tailscale, copy buttons), the **Allow Owner (PC output) requests** checkbox, a **Turn off pairing mode** button, and a live list of active requests with device/platform/source IP, wanted role, matching code, countdown, and **Allow** (enabled only after the phone taps **Codes match**) / **Deny**. It no longer pre-creates a guest session and has no host-side role radio; the role comes from the client request. The desktop **Connect to Host** hint points at this window (open **Pair New Device...** in the host's tray). When a `403 pair_role_not_allowed` is returned for an Owner request, the desktop client keeps the host message verbatim and appends a hint to choose Guest or enable **Allow Owner (PC output) requests** in the host's Pairing Mode tray menu.
- **Request popup:** when a new request is pending (`claimed`, then `phone_confirmed`) and not already seen, a modeless topmost window **Pairing request: \<device\>** pops up (bell, focus), showing device/platform/IP, the wanted role (Guest - transcription only / Owner device - PC output), the 12-character matching code, the countdown, and **Allow** (only when `phone_confirmed`) / **Deny**. It appears even if the Pairing Mode window is closed or minimized. Closing a pending popup with X acts as **Deny** (cancels that request); an already-approved popup closes freely and the phone finishes; popups close automatically on terminal state or expiry.
- Multiple concurrent requests (up to 4) are listed and popped up individually, each with its own matching code.

### SAS code formula (exact, language-neutral)

All binary values on the wire are canonical base64url **without padding** (`-` `_`, no `=`). `session_id` is 32 lowercase hex chars; nonces are 16 random bytes; ephemeral public keys are DER SubjectPublicKeyInfo (P-256) bytes.

```
b64(x) = base64url_no_padding(x)
material = "voxnote-pair-v1\n"
         + session_id + "\n"
         + role + "\n"                 # "guest" or "owner"
         + b64(phone_nonce) + "\n"
         + b64(host_nonce) + "\n"
         + b64(phone_eph_spki_der) + "\n"
         + b64(host_eph_spki_der) + "\n"
         + b64(host_spki_der)          # certificate SubjectPublicKeyInfo DER
digest = SHA-256(UTF-8(material))
code_chars = base32_rfc4648_uppercase(digest[0:8])[:12]   # A-Z, 2-7
code = code_chars[0:4] + "-" + code_chars[4:8] + "-" + code_chars[8:12]
```

The nonce/ephemeral strings are hashed verbatim as transmitted on the wire; padded or non-canonical input is rejected with 400 `pair_invalid_claim`.

### POST /pair/begin

Public (no auth). Binds one requester's ephemeral ECDH claim to a pairing session or creates a phone-origin pairing request. Per-IP rate limit 10/min -> `429` (plain string `detail`, charged for all attempts including mode-off).

Resolution order:

1. If a host-origin live session exists (admin `POST /pair/start`), a `created` session is claimed; its host-chosen `role` wins (a requested role is ignored and the response `role` is authoritative for the SAS code). Other live host-origin states -> `409 pair_session_claimed`. This legacy flow works whether pairing mode is on or off.
2. Else if pairing mode is OFF/expired -> `409 pair_mode_off` with `detail: {"code":"pair_mode_off","message":"Pairing mode is off on the host. Turn on Pairing mode on the PC first."}`. No session or state is created; the host shows no window, popup or notification.
3. Else (pairing mode ON, no host-origin session) -> creates a phone-origin request in state `claimed` (own `session_id`, `claim_token`, SAS code, 120s TTL). `role: "owner"` requires `allow_owner` on the host, else `403 pair_role_not_allowed`. At the pending-request cap (4 live phone-origin sessions) -> `429 pair_busy`. A new request from the same source IP + same device name replaces that device's existing still-`claimed` request.

Request:
```json
{"device_name": "Pixel", "platform": "android", "phone_nonce": "<b64url 16B>", "phone_eph_pub": "<b64url SPKI DER>", "role": "guest"}
```
`device_name` is non-empty, max 64 chars; `platform` is one of `android`, `ios`, `windows`, `macos`, `linux`, `unknown`. The key must be an EC P-256 DER SPKI. `role` is optional: `"guest"` (default) or `"owner"`; an invalid value returns `400 pair_invalid_claim` with message `Invalid pairing role`.

```bash
curl -k -X POST https://YOUR_HOST_IP:9000/pair/begin \
  -H "Content-Type: application/json" \
  -d '{"device_name":"Pixel","platform":"android","phone_nonce":"...","phone_eph_pub":"...","role":"guest"}'
```

Response 200:
```json
{
  "session_id": "<32 hex>",
  "claim_token": "<b64url 32B>",
  "role": "guest",
  "host_id": "<64 hex>",
  "host_nonce": "<b64url 16B>",
  "host_eph_pub": "<b64url SPKI DER>"
}
```
`role` is the granted role (used to compute the SAS code). The client compares the returned `host_id` with the SHA-256 SPKI hash of the certificate it observed on the TLS connection and rejects a mismatch (`pair_host_id_mismatch`). Errors: `409 pair_no_session` (legacy host-origin flow when no session exists; with pairing mode off, phone-origin begins get `pair_mode_off`), `409 pair_session_claimed` (host-origin session already claimed), `409 pair_mode_off`, `403 pair_role_not_allowed`, `429 pair_busy`, `410 pair_expired`, `400 pair_invalid_claim`.

Phone flow: the phone enters only `https://host:9000` (+ optional device name), chooses Guest/Owner role and taps **Pair**; the host popup shows the code and wanted role; after comparing, the phone taps **Codes match** (its first `POST /pair/complete` poll sets `phone_confirmed`); the host clicks **Allow**; the next poll returns the token; the phone calls `GET /pair/me`.

### POST /pair/complete (two modes, no auth)

Bodies on `/pair/begin` and `/pair/complete` are parsed manually as JSON objects; malformed/non-object input returns structured `detail: {"code": ..., "message": ...}` (legacy PIN errors keep string `detail`).

**Mode A (method 3):** body `{"session_id": "...", "claim_token": "<b64url 32B>"}`.

- Wrong/missing `claim_token` -> `403 pair_invalid_claim` (constant-time compare, does not reveal session existence).
- The first valid call sets `phone_confirmed=true` and state `phone_confirmed` (requires state `claimed`; otherwise `409 pair_not_claimed` / `pair_invalid_claim`).
- While the host operator has not decided: `200 {"status": "pending", "session_id": "...", "role": "guest"}` (`role` is the granted role: `guest` or `owner`). Clients poll about every 0.75-1s (up to ~120s despite slight clock skew; the host rejects after expiry).
- Operator denied -> `403 pair_denied`. Session cancelled -> `403 pair_cancelled`. Expired -> `410 pair_expired`.
- Operator allowed -> device created once, session `consumed`, response `200`:
```json
{
  "status": "approved",
  "device_id": "<32 hex>",
  "token": "<b64url 32B>",
  "name": "Pixel",
  "role": "guest",
  "host_id": "<64 hex>"
}
```
Repeating the poll with the same `claim_token` after `consumed` returns the same response (token retained until the session is purged, ~5 min after expiry) so a lost response does not force a re-pair.

**Mode B (hidden legacy PIN fallback):** body `{"pin": "...", "device_name": "..."}` (+ optional `session_id`), accepted **only while the shared session is still in state `created`** (never claimed by method 3; a claimed session rejects PIN completion with `409 pair_invalid_claim`). It works over HTTPS only and adds `role` and `host_id` to the existing response shape:
```json
{"device_id": "...", "token": "...", "name": "alice-laptop", "role": "guest", "host_id": "<64 hex>"}
```
The legacy PIN is never displayed by the method 3 host UI and is kept only for headless setups. The hidden PIN fallback only applies to host-origin `created` sessions from `POST /pair/start`; phone-origin requests created by `/pair/begin` in pairing mode are never in state `created` (they start `claimed`).

### GET /pair/me (paired device bearer only)

Requires a paired-device bearer token (API_KEY/loopback callers get `403 {"detail":{"code":"device_token_required",...}}`; invalid/revoked tokens get 401). Response 200:
```json
{
  "device_id": "...",
  "name": "Pixel",
  "role": "guest",
  "scopes": ["transcribe"],
  "host_id": "<64 hex>",
  "spki_sha256": "<64 hex>",
  "remote_output_allowed": false
}
```
`scopes` is `["transcribe"]` plus `"remote_output"` when the per-device `allow_remote_host_output` flag is true (an owner device defaults true). `remote_output_allowed` reflects only the per-device flag; the host-wide master switch AND is reflected by `/health`. The first successful call sets and persists `confirmed_at`; a client must not persist a token/PIN if this call fails.

### Pairing error codes

| HTTP | detail.code | Meaning |
|---|---|---|
| 409 | `pair_no_session` | No active session to claim (legacy host-origin flow; session finished/cancelled). |
| 409 | `pair_session_claimed` | Host-origin session already claimed by another client (or in another live state). |
| 409 | `pair_mode_off` | Pairing mode is off/expired on the host; no session or state is created (`"Pairing mode is off on the host. Turn on Pairing mode on the PC first."`). |
| 403 | `pair_role_not_allowed` | Client requested `role: "owner"` while host `allow_owner` is off (`"Owner (PC output) pairing is disabled on the host. Turn on 'Allow Owner requests' on the PC or choose Guest."`). |
| 429 | `pair_busy` | Pending-request cap (4 live phone-origin sessions) reached (`"Too many pairing requests are pending. Try again shortly."`). The per-IP rate limiter also returns 429 but with a plain string `detail`. |
| 410 | `pair_expired` | Session TTL elapsed (checked before pairing-mode cancellation). |
| 400 / 403 | `pair_invalid_claim` | Invalid begin payload (400, including invalid `role`: `"Invalid pairing role"`), invalid `POST /pair/mode` TTL (400, `"ttl_seconds must be 1..7200 or null"`), or wrong/missing claim token/claimed-session PIN use (403). |
| 409 | `pair_not_claimed` | `/pair/complete` SAS poll on a `created` (unclaimed) session. |
| 409 | `pair_not_confirmed` | Host tried to Allow before the client confirmed the code. |
| 403 | `pair_denied` | Host operator denied the request. |
| 403 | `pair_cancelled` | Session was cancelled/restarted, or cancelled because pairing mode turned off/expired (phone-origin pending sessions only). |
| 403 | `device_token_required` | `/pair/me` called with API_KEY or loopback instead of a device bearer. |

### Client pin files (desktop)

After pairing, the desktop client stores `.selected_api_endpoint_token` (bearer token), `.selected_api_endpoint_cert` (host certificate PEM) and `.selected_api_endpoint_host_id` (64-hex `host_id`), plus URL/port/fallbacks, under the project root; all are gitignored `.selected_*` files. Every request and health probe uses an SSLContext trusting only the pinned certificate (`check_hostname=False`, no system CA trust). Missing/invalid pin, certificate/id mismatch or any persisted `http://` URL fails closed with a "Forget host and re-pair" error; Disconnect from Host clears all three files together.

**Client fallback order:** the desktop client probes the entered primary first, then user alternates in order, then learned Tailscale routes. `/health` `addresses` only contribute Tailscale `100.64.0.0/10` IPv4 routes, stored in separate scoped keys (`.selected_api_endpoint_learned_*`) and valid only for the primary `host:port` they were learned on; removing a learned route in the UI marks it suppressed for that scope, and re-pairing or changing host/port clears old learned/suppressed state. Invalid fallbacks (`localhost`, loopback/link-local/multicast/unspecified/`172.16.0.0/12`, shorthand numeric IPs, `http://`, invalid ports) are rejected when saving and dropped with a warning from persisted lists; valid JSON lists are rewritten cleaned (corrupt/unreadable JSON is ignored without rewriting). A failed scan reports the entered primary.

## Admin surface endpoints (loopback only)

These endpoints are bound to `127.0.0.1:admin_port` (default `9001`). Only processes on the host machine can reach them.

### POST /pair/start

Start a fresh host-origin pairing session (state `created`), cancelling any previous live one. **Admin only** (loopback or `API_KEY` bearer); per-IP rate-limited at 5 mints per 60s (`429` + `Retry-After`). Body (optional): `{"role": "guest"|"owner", "name_hint": "..."}`; role defaults to `guest`.

This route remains for **tools, legacy and headless** use. The tray's **Pair New Device...** window no longer pre-creates a host session and has no host-side role radio; normal pairing is initiated by the client's `POST /pair/begin` while pairing mode is on. When a client claims this host-origin `created` session, the host-chosen role wins (the client's requested role is ignored) and the claim works whether pairing mode is on or off. Other live host-origin states reject a begin with `409 pair_session_claimed`.

```bash
curl -X POST http://127.0.0.1:9001/pair/start \
  -H "Content-Type: application/json" \
  -d '{"role": "guest", "name_hint": "alice-laptop"}'
```

Response:
```json
{
  "session_id": "9f1c...e2",
  "role": "guest",
  "pin": "A3F1B9E02C7D",
  "expires_at": 1717612345.0,
  "expires_in": 120,
  "max_attempts": 5
}
```
`pin` remains only for the hidden legacy fallback; the method 3 host dialog never displays or logs it. Session ids, claim tokens and codes are never logged (request-log middleware redacts `/pair/session/{id}` to `/pair/session/<redacted>`).

### GET /pair/session/{session_id}

**Admin only.** Returns the current session status:
```json
{
  "session_id": "...",
  "state": "claimed",
  "role": "guest",
  "device_name": "Pixel",
  "platform": "android",
  "source_ip": "192.0.2.7",
  "code": "ABCD-EFGH-JK23",
  "phone_confirmed": false,
  "expires_in": 83
}
```
`code` is `XXXX-XXXX-XXXX` once claimed, otherwise `null` (never shown before `claimed`). Unknown session -> `404`; expired -> `410`.

### POST /pair/session/{session_id}/decision

**Admin only.** Body `{"allow": true|false}`:
- deny -> state `denied`; phone poll receives `403 pair_denied`.
- allow requires `phone_confirmed` (else `409 pair_not_confirmed`) -> state `approved`; the next `/pair/complete` poll mints the device/token.

```bash
curl -X POST http://127.0.0.1:9001/pair/session/9f1c.../decision \
  -H "Content-Type: application/json" \
  -d '{"allow": true}'
```

### GET /pair/devices

List paired devices. **Admin only** (`API_KEY` bearer or loopback). Token hashes are never returned. Each device includes `device_id`, `name`, `role`, `platform`, `paired_at`, `last_used`, `confirmed_at`, `allow_remote_host_output`, `revoked`, `revoked_at` (never token material).

```bash
curl -H "Authorization: Bearer $API_KEY" http://127.0.0.1:9001/pair/devices
```

### PATCH /pair/devices/{device_id}

Approve or deny remote typing (host-side paste) for one paired device. **Admin only**. New devices default from their pairing role: `owner` sets the per-device flag `true`, `guest` sets it `false`; this endpoint can override either. Remote output for a paired device requires **both** the host-wide master switch (`api_host.allow_remote_host_output`) and this per-device flag; the device's next `GET /health` immediately reflects the combined result via `remote_output_allowed` and `text_delivery_supported`.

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

The public surface is **HTTPS-only** (`/health`, `/asr`, `/v1/audio/transcriptions`, `/asr/jobs/{request_id}`, `/asr/jobs/{request_id}/cancel`, `/client/text`, `/client/key`, `/client/logs`, `/pair/begin`, `/pair/complete`, `/pair/me`). Protected endpoints accept any of the following:

1. A **paired-device bearer token**. This is the normal LAN path. Tokens are minted by [device pairing](#device-pairing) and presented as `Authorization: Bearer <token>`. `/pair/me` requires this credential specifically.
2. The **`API_KEY` bearer token**, when one is configured. This is the advanced / headless fallback for hosts without a tray UI.
3. An **unauthenticated loopback caller**, when no `API_KEY` is set. This keeps local development frictionless.

Admin surface (`GET`/`POST /pair/mode`, `POST /pair/start`, `/pair/session/{id}`, `/pair/session/{id}/decision`, `/pair/devices`, `/model/switch`) requires admin access on the loopback admin port: loopback caller, or `API_KEY` bearer. On the standalone combined HTTPS fallback app those admin routes stay protected by the same loopback-or-`API_KEY` check.

`GET /health` is public and includes `host_id`. With a valid paired-device bearer, `remote_output_allowed` and `text_delivery_supported` require **both** the host-wide master switch (`api_host.allow_remote_host_output`) and that device's approval flag. A valid `API_KEY` bearer sees the host-wide flag. No-bearer callers receive the model/capability payload with both fields `false`. An invalid or revoked bearer token gets `401` (so clients can detect a lost/revoked pairing instead of seeing a healthy host). Unconfirmed devices older than 15 minutes are swept/revoked on every bearer lookup, including `/health`.

Non-loopback callers without a paired token and without a matching `API_KEY` are rejected with `401`.

`/health` is always public so monitoring scripts can poll it without credentials. Pairing mode (`GET`/`POST /pair/mode`) and `/pair/start` are on the admin router only (loopback or `API_KEY`; `/pair/start` is per-IP rate-limited at 5 mints per 60s). `/pair/begin` is public and per-IP rate-limited at 10/min (charged for all attempts, including while pairing mode is off); it creates a phone-origin pairing request only when pairing mode is on (else `409 pair_mode_off`), subject to `allow_owner` (`403 pair_role_not_allowed`) and the 4-request cap (`429 pair_busy`). `/pair/complete` is intentionally public so the client can finish pairing, but it only mints a token after both the client's "Codes match" and the host operator's Allow (or the hidden legacy PIN while a host-origin session is still `created`).

To set `API_KEY` (only needed for headless / admin use):

```bash
# Windows
set API_KEY=your-secret-key

# Linux/Mac
export API_KEY=your-secret-key
```

Then include the header in requests:

```bash
curl -k -H "Authorization: Bearer your-secret-key" https://localhost:9000/health
```

Never commit `API_KEY` or any paired token to `config.yaml`. The on-disk pairing store (`.paired_api_clients.json`) and the client-side token/pin files (`.selected_api_endpoint_token`, `.selected_api_endpoint_cert`, `.selected_api_endpoint_host_id`) are gitignored.

## HTTP hardening

The server installs an outermost pure-ASGI guard middleware (`VoxNoteGuardMiddleware`) on `public_app`, `admin_app` and the combined `app`. It runs before FastAPI routing, dependencies and body parsing.

### Request guards

- **Admin Host/Origin guard:** Admin routes (and the combined app's admin prefixes `/model/switch`, `/pair/start`, `/pair/session`, `/pair/devices`, `/pair/mode`) require `Host` to be exactly `127.0.0.1`, `localhost`, `::1` (or `testserver` for Starlette TestClient). If `Origin` is present it must be `http` or `https` with a loopback hostname matching the `Host` hostname and effective port (default ports 80/443). If `Sec-Fetch-Site` is present it must be `same-origin` or `none`. Malformed or unparseable headers fail closed with `403` JSON `{"detail":"Admin access is only available from the host machine."}`. A valid `Authorization: Bearer <API_KEY>` short-circuits these browser-header checks (headless/admin tools); the route-level admin check still applies.
- **Public loopback-source guard:** Requests whose TCP source is loopback (including TestClient) require the same Host/Origin/Sec-Fetch-Site checks on public paths. Failure returns `403` JSON `{"detail":"Loopback access is only available directly on the host machine."}`. Non-loopback LAN/Tailscale clients are unaffected. This closes browser DNS-rebinding and cross-port loopback CSRF against loopback-auth `/asr`, `/client/*`, `/health` and friends.
- **Pre-body auth:** `POST /asr`, `/v1/audio/transcriptions`, `/client/text`, `/client/key` and `/client/logs` run `_authorize_request` before any body is read, preserving the existing 401/403 detail strings and precedence. The resolved principal is cached in request state so the route does not validate the bearer token a second time.
- **Docs disabled:** `/docs`, `/redoc` and `/openapi.json` return `404` on all three apps.

### Body caps, timeouts and early rejects

| Request | Body cap | Idle timeout | Total deadline | Oversize response |
|---------|----------|--------------|----------------|-------------------|
| `POST /pair/begin`, `POST /pair/complete` | 16 KiB | 30 s | 30 s | `400` pair error `pair_invalid_claim` / `Request body is too large` |
| `POST /client/logs` | 64 KiB | 30 s | 30 s | `413` `{"detail":"Request body is too large"}` |
| `POST /client/key` | 64 KiB | 30 s | 30 s | `413` `{"detail":"Request body is too large"}` |
| `POST /client/text` | 4 MiB | 30 s | none | `413` `{"detail":"Request body is too large"}` |
| `POST /asr`, `POST /v1/audio/transcriptions` | `_max_upload_bytes() + 2 MiB` (evaluated per request) | 30 s | none | `413` `{"detail":"Request body is too large"}` |
| Other `POST`/`PUT`/`PATCH` (admin routes, `/model/switch`, `/pair/mode`, etc.) | 1 MiB | 30 s | 60 s | `413` `{"detail":"Request body is too large"}` |
| `GET`/`HEAD`/`DELETE`/`OPTIONS` | 64 KiB | 30 s | none | `413` `{"detail":"Request body is too large"}` |

An oversized `Content-Length` is rejected before the app or `receive()` is called. Chunked/absent `Content-Length` bodies are counted as they arrive, and the guard aborts at the cap without draining the rest of the upstream body. A stalled body read aborts with `408` `{"detail":"Request timed out"}` (including pairing endpoints). Route-level caps remain as extra defense.

### Rate limits

Guard-middleware limits apply to remote clients only (loopback and TestClient callers are exempt):

| Endpoint | Limit | Over-limit response |
|----------|-------|---------------------|
| `POST /pair/complete` | 180 requests / 60 s | `429` `{"detail":"Too many requests. Retry in N seconds."}` + `Retry-After` |
| `GET /health` | 120 requests / 60 s | same |
| `GET /ready` | 120 requests / 60 s | same |

Existing route-level limits are unchanged: `POST /pair/start` 5/min, `POST /pair/begin` 10/min, `POST /client/logs` 10/min.

### Other notes

- `GET /health` caches only its LAN address list (`addresses`) for 30 s. `remote_output_allowed`, `text_delivery_supported` and invalid-bearer `401` semantics are evaluated per request.
- Pairing INFO/WARNING logs sanitize control characters and truncate device names/platforms before formatting one log line.
- Deployment guidance is unchanged: LAN/Tailscale only, HTTPS-only public surface, loopback-only admin surface. The guard is not a WAF; it adds no token-expiry change and no guest quotas.

## Android Keyboard Integration

Use with a custom Android keyboard or other LAN client:

1. On the host PC, turn on pairing mode: use the tray **Pairing Mode** submenu (On for 5 / 15 / 60 minutes, or On until turned off) or click **Pair New Device...** in the tray. Both open the modeless **Pairing Mode** window (titled `Pairing Mode - VoxNote`) and turn on **Host API Server** automatically if needed; a tray preset enables pairing mode for the chosen duration and closing the window keeps it on, while **Pair New Device...** enables pairing mode for 15 minutes if it was off (closing the window then turns mode off). Turning **Host API Server** off also turns pairing mode off. There is no host-created session and no host-side role radio; the client's request creates the session. For Owner (PC output) requests, also enable **Allow Owner (PC output) requests**; a desktop client rejected with `pair_role_not_allowed` keeps the host error and appends a hint to choose Guest or enable that option.
2. In the Android client, enter the host `https://YOUR_PC_IP:9000` address (optional device name), choose the role (Guest default / Owner) and tap **Pair**. The client generates a P-256 ephemeral key + nonce, calls `POST /pair/begin` with `{"device_name","platform","phone_nonce","phone_eph_pub","role"}`, validates the returned `host_id` against the TLS certificate SPKI, and computes the matching code locally with the formula above using the granted `role`. The host shows a pairing-request popup (or lists the request in the Pairing Mode window) with the code and wanted role; show the code in monospace. When the user taps **Codes match**, poll `POST /pair/complete` with `{session_id, claim_token}` until the host operator clicks Allow. On `approved`, call `GET /pair/me` with the new token to confirm the device (unconfirmed devices expire after 15 minutes), pin the host certificate/`host_id`, persist the token, and send `Authorization: Bearer <token>` on subsequent `/asr` requests. Phone-origin requests need pairing mode on (`409 pair_mode_off` otherwise), `allow_owner` for Owner (`403 pair_role_not_allowed`), expire after 120s, and are limited to 4 concurrent requests (`429 pair_busy`).
3. Press the microphone button to record and transcribe. The transcription uses whichever model is currently selected on the host's tray.

The hidden legacy PIN fallback (`POST /pair/complete` with `pin`) is only for headless/older flows while the session is still in state `created`; it is refused after a method 3 claim.

## Firewall

On Windows, allow inbound TCP connections on the public port (default `9000`) for private networks. The admin port (default `9001`) does not need a firewall rule because it binds to loopback only:

```powershell
New-NetFirewallRule -DisplayName "VoxNote API" -Direction Inbound -LocalPort 9000 -Protocol TCP -Action Allow -Profile Private
```
