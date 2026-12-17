# Contributing to VoxNote

Thanks for your interest. VoxNote is primarily a personal, local-first dictation
system with an optional in-process API host for laptop/phone clients. Keep
changes focused and avoid expanding the network surface unless it is explicitly
in scope.

## Development setup

- Python 3.12 in a project venv at `venv/` (Python 3.10–3.12 is supported;
  `install.sh` validates the range).
- On Windows, the quickest setup is
  `powershell -ExecutionPolicy Bypass -File .\install.ps1` (options: `-Cpu`,
  `-SkipModels`, `-SkipDeps`, `-SkipShortcut`, `-StartMenu`, `-Portable`,
  `-NoPause`). On Linux/macOS, run `./install.sh`. Both create `venv/` and
  install the dependencies; the Windows script also downloads the core models
  unless `-SkipModels` is passed.
- Install dependencies from `requirements.txt` and, for API hosting,
  `requirements-api.txt`. Model weights are downloaded on first use and are
  **not** stored in this repository.
- The model cache can be moved off the source drive by setting
  `SRS_MODEL_CACHE` to a directory on a faster disk. Local settings live in
  the per-user config directory, not in the repo.
- Release artifacts are built with `pip install -r requirements-dev.txt`
  followed by `venv\Scripts\python.exe scripts\build_release.py all`; the
  builder requires a clean committed git tree.
- Never commit local state: `.selected_*` files, `.paired_api_clients.json`,
  tokens, keystores, or downloaded models. See `.gitignore`.

## Tests

- Run targeted test files while the desktop app is running; the full suite can
  starve live transcription.
- Some tests import heavy dependencies (torch/NeMo). Use an interpreter that
  has the project's test dependencies installed.
- Prefer pure-Python/fake-adapter tests that do not load real models.

## Code style

- Follow the surrounding style: type hints, `from __future__ import
  annotations`, clear docstrings for non-obvious behaviour.
- Do not swallow broad exceptions. Log at the level that matches the real
  severity; the tray changes colour on warnings/errors.
- Keep the API host's default bind local-only (`127.0.0.1`). PIN pairing is the
  supported way to grant LAN clients access.

## Git workflow

- Work on a feature branch. Do not rewrite or force-push `main`.
- Use the GitHub noreply commit identity; never commit a personal email.
- Add or update tests for behaviour changes, especially around model loading,
  pairing, and the API host lifecycle.
- Open a pull request describing what changed and how you tested it.

## Scope reminders

- The working desktop install must keep working after every change.
- Call recording, public internet exposure, and cloud services are separate,
  unimplemented programs; see `docs/api.md` for the supported API surface. Do
  not add them opportunistically.
- Keep local planning and incident notes out of git (for example,
  `docs/PLANNING_*.md` is ignored).
