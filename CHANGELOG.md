# Changelog

## [Unreleased]

### Added

- Host **Pairing mode** for device pairing: in-memory, off at app start, never persisted, with tray submenu durations (5/15/60 minutes or until turned off), a modeless Pair New Device window, and admin `GET`/`POST /pair/mode`. Clients now request their own role (`guest`/`owner`) in `POST /pair/begin`; owner requests are gated by the host's **Allow Owner (PC output) requests** (`allow_owner`) setting. New pairing errors: `pair_mode_off` (409), `pair_role_not_allowed` (403), `pair_busy` (429, 4 pending requests), invalid role (400). A topmost **Pairing request** popup shows device, wanted role, matching code and Allow/Deny; closing it denies a pending request. Fixed the pairing role bug so the SAS code and stored device role follow the role granted by the host.
- Native macOS (Apple Silicon, macOS 12+) desktop support: `install_macos.sh` (creates `~/Applications/VoxNote.app`), `start.command`, `requirements-macos.txt` (Qwen via transformers by default, optional experimental NeMo/Parakeet), a macOS source zip in `scripts/build_release.py`, a manual `macos-smoke` GitHub Actions workflow, and Darwin test isolation in `tests/conftest.py`.
- **Destructive reset moved out of the tray menu**: "Reset all preferences..." is no longer in the tray Settings submenu; it lives only as a confirmed action in the Settings window footer (left side, opposite Close).
- **Last update applied** is now recorded on first launch of each new build and shown with an absolute local timestamp and build label in tray Settings, the tray tooltip, and a new Settings > About VoxNote section (`Version`, `Last update applied`). Pull timestamps (`autoupdate_last_update_at`) remain separate from when the new code actually took effect.

### Fixed

- **Client endpoint fallback reliability**: the entered primary is probed first, then saved alternates, then learned Tailscale routes; each probe runs once per round with no sleeps (2s/4s retries only on the primary when nothing answers), and failures name the entered primary. Loopback, link-local, multicast/unspecified, `localhost`, numeric shorthand and the whole `172.16.0.0/12` span are rejected/dropped, persisted junk is rewritten, and `/health` learning is Tailscale-only, stored under host-and-port-scoped keys, cleared on re-pair or host/port change, and suppressed when removed in the UI. Legacy clients could accumulate stale LAN/virtual-adapter addresses (for example `192.168.1.204`) because older hosts advertised `gethostbyname_ex()` results; those entries survive only in old persisted lists and can be removed once in the UI. Saving now rejects unsafe alternates (loopback/`172.16.0.0/12`/invalid port) instead of silently dropping them later, and endpoint state persistence is atomic and serialized so background refreshes can never wipe a saved alternate list.
- **Phone debug logs (`POST /client/logs`) work again under pairing v3**: the Android client (versionCode 10) stores and sends the host-issued paired device id instead of a local token hash, fixing the every-minute HTTP 400 retry loop; the host also files paired-device logs under the authenticated device id when an older client sends a local id, without allowing writes to another device's file.
- **Tray hosting menu stays in sync**: starting/stopping the Host API Server (startup restore, tray toggle, pairing auto-enable, bind change, watchdog) now rebuilds the tray menu so "Turn on.../Turn off" and the Endpoint line never go stale next to the icon; rebuilds triggered by background threads are deferred to the main loop so the native Win32 menu is never destroyed while the tray menu is open.
- **Reconnect/update-state hardening** found by the adversarial review of the save-and-reconnect crash: Save & reconnect no longer blocks the Tk main thread waiting for a possibly hung host probe (reconnect runs on a worker), a model switch invalidates and joins an in-flight load worker so a stale worker cannot publish readiness for the old endpoint or reset the new load's state, endpoint state files are written atomically and their read-modify-write sequences serialized, automatic GC is disabled before startup threads/Tk windows start (not only at the main loop), the tray icon lock is reentrant (no self-deadlock when logging an icon error), `check_host_alive` restores `is_loaded` after a failure-then-success probe, and learned Tailscale routes are only stored when the probing adapter matches the current primary/alternates.

## [1.0.0] - 2026-12-17

### Host/desktop

- Local-first system-tray dictation with batch and streaming modes.
- Dictation language choice and microphone, system-audio, or mixed audio input sources.
- Opt-in local recording archive with retention and size limits.
- Modernized settings dialog with immediate-save preferences and remote host configuration.
- Remote job API with bounded queueing, retry deduplication, job status/cancel, and remote text delivery.
- PIN-based device pairing, paired-device management, and per-device approval for host-side paste.
- Update reporting: installed builds without a `.git` checkout are identified as installer-managed and directed to GitHub Releases.
- VoxNote branding and version (`1.0.0`).

### Packaging

- Windows installer (`VoxNote-Setup-1.0.0.exe`).
- Windows portable zip (`VoxNote-1.0.0-portable.zip`).
- Linux `.deb` for headless API/server use (`voxnote_1.0.0_all.deb`).
- Source setup scripts (`install.ps1`, `install.sh`) and release builder (`scripts/build_release.py`).

### Android

- Signed VoxNote 1.0 APK (application ID `com.srs.android`).

### iOS

- Swift client source parity with the Android feature set; not yet compiled.
- V1 release held as a pre-release until the first macOS/Xcode build is completed.

### License

- Polyform NonCommercial License 1.0.0.
