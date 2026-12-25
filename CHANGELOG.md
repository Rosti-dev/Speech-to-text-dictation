# Changelog

## [Unreleased]

### Added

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
