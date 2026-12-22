# Security Policy

## Supported versions

Only the current `main` branch and the latest release receive fixes.
Current release: 1.0.0 (v1.0).

## Reporting a vulnerability

Please use GitHub's **Security → Report a vulnerability** (private security
advisory) on this repository. Do **not** open a public issue for a security
problem. Include reproduction steps, affected component, and impact. You
should receive an acknowledgement; there is no formal SLA for this
personal project.

## In scope

- The in-process API host (`src/api_server.py`, `src/host/server.py`).
- Pairing v3 (matching code + host Allow, hidden legacy PIN fallback),
  host identity/TLS (`src/host_identity.py`, `src/host_pin.py`) and
  paired-token storage (`src/pairing.py`).
- Local transcript/history storage and permission handling.
- The auto-update path (`src/autoupdate.py`) and its supply-chain implications.
- Credential handling in the Android client (`android_app/`).

## Out of scope

- Vulnerabilities in upstream model weights or third-party packages — report
  those to their maintainers.
- Abuse of an API host that an operator deliberately exposed to an untrusted
  network. See the deployment guidance below.
- Feature requests and non-security bugs.

## Deployment guidance

- The API host defaults to loopback-only (`127.0.0.1`). Keep it there unless
  you need remote clients.
- The public API is HTTPS-only; clients pin the host's self-signed identity
  certificate and `host_id`. There is no cleartext HTTP fallback. Clients
  with a missing/mismatched pin or a persisted `http://` URL fail closed and
  must Forget host and re-pair. Losing/replacing the host identity file
  changes `host_id` and forces every client to re-pair.
- For LAN clients, use the tray's **Pair New Device...** flow (method 3:
  matching code + host Allow). Avoid a static `API_KEY` on a shared/networked
  host. The hidden legacy PIN fallback is accepted only while a session is
  still in state `created` and never after a method 3 claim.
- Every paired client calls `GET /pair/me` right after pairing; unconfirmed
  devices are auto-revoked 15 minutes after pairing. Pairing store v1/v2
  files are refused and old tokens are invalid.
- Host-side paste (`output=host` on `/asr`, and `/client/text`) is **remote
  typing**. Roles set the default: **Guest** devices are transcription-only
  and **Owner** devices are allowed remote output by default, subject to the
  host-wide master switch `api_host.allow_remote_host_output` (which is the
  master switch for API-key/headless clients too). The host operator can
  override any device from **Settings → Host API (This Machine) → Manage
  paired devices...**. When on, the device can type into the host's focused
  window, including password fields, terminals and admin prompts.
- The admin surface (pairing session control/start, device management, model
  switching) is bound to `127.0.0.1` by design. Do not expose it.
- Do not put the host directly on the public internet. If public access is
  ever needed, front it with an authenticated tunnel/proxy. Keep local plans
  and incident notes out of git (they are local-only and ignored).
- Never commit tokens, keystores, or local `.selected_*` state files.
