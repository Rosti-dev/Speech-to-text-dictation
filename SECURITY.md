# Security Policy

## Supported versions

Only the current `main` branch and the latest release receive fixes.
Current release: 1.0 (`v1.0`).

## Reporting a vulnerability

Please use GitHub's **Security → Report a vulnerability** (private security
advisory) on this repository. Do **not** open a public issue for a security
problem. Include reproduction steps, affected component, and impact. You
should receive an acknowledgement; there is no formal SLA for this
personal project.

## In scope

- The in-process API host (`src/api_server.py`, `src/host/server.py`).
- PIN-based device pairing and paired-token storage (`src/pairing.py`).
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
- For LAN clients, use the tray's **Pair New Device...** flow. Avoid a static
  `API_KEY` on a shared/networked host.
- Host-side paste (`output=host` on `/asr`, and `/client/text`) is **remote
  typing** and is approved **per paired device**. New devices start denied;
  approve each one from **Settings → Host API (This Machine) → Manage paired
  devices...**. Existing devices inherit the old blanket setting once during
  the v1→v2 pairing-store migration. `api_host.allow_remote_host_output` is
  only the master switch for API-key/headless clients. When on, the device
  can type into the host's focused window, including password fields,
  terminals and admin prompts.
- The admin surface (paired-device management, model switching) is bound to
  `127.0.0.1` by design. Do not expose it.
- Do not put the host directly on the public internet. If public access is
  ever needed, front it with an authenticated tunnel/proxy. Keep local plans
  and incident notes out of git (they are local-only and ignored).
- Never commit tokens, keystores, or local `.selected_*` state files.
