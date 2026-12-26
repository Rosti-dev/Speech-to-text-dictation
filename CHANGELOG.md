# Changelog

## [Unreleased]

### Added

- Host **Pairing mode** for device pairing: in-memory, off at app start, never persisted, with tray submenu durations (5/15/60 minutes or until turned off), a modeless Pair New Device window, and admin `GET`/`POST /pair/mode`. Clients now request their own role (`guest`/`owner`) in `POST /pair/begin`; owner requests are gated by the host's **Allow Owner (PC output) requests** (`allow_owner`) setting. New pairing errors: `pair_mode_off` (409), `pair_role_not_allowed` (403), `pair_busy` (429, 4 pending requests), invalid role (400). A topmost **Pairing request** popup shows device, wanted role, matching code and Allow/Deny; closing it denies a pending request. Fixed the pairing role bug so the SAS code and stored device role follow the role granted by the host.
- Native macOS (Apple Silicon, macOS 12+) desktop support: `install_macos.sh` (creates `~/Applications/VoxNote.app`), `start.command`, `requirements-macos.txt` (Qwen via transformers by default, optional experimental NeMo/Parakeet), a macOS source zip in `scripts/build_release.py`, a manual `macos-smoke` GitHub Actions workflow, and Darwin test isolation in `tests/conftest.py`.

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
