# VoxNote

A privacy-focused local dictation tool powered by modern ASR models. The desktop app runs from the system tray, records from your microphone, transcribes locally by default, and pastes the result into the active application. A companion Android client (in `android_app/`) adds a voice keyboard, floating microphone bubble, meeting capture and call notes; prebuilt APKs are on the [Releases page](https://github.com/Rosti-dev/Speech-to-text-dictation/releases).

> **Release status:** VoxNote 1.0 is published as one rolling GitHub release (tag `v1.0`). Every Android build replaces the APK asset on that release (`VoxNote-1.0-vc<versionCode>.apk`); the tag stays `v1.0`, and the in-app updater (Settings > Updates) offers the new build on its next check. The iOS client source is still pending its first macOS/Xcode build (see [ios/README.md](ios/README.md)).

## Features

- **Local-first transcription:** inference uses your selected local model or explicitly configured API backend. Local/Remote text delivery does not change models.
- **NVIDIA Parakeet v3 default:** fast multilingual transcription (25 European languages, auto-detect) with bounded chunking for long audio.
- **Batch and streaming modes:** use reliable batch transcription or opt into paste-as-you-go streaming from the tray.
- **System tray controls:** switch models, choose dictation language and audio input source (microphone, system audio, or a mic+system mix), enable streaming, host an HTTPS API server with matching-code device pairing, or connect this app to another host as a client. A top-level **Settings...** tray entry opens the settings dialog directly.
- **Clipboard integration:** text is pasted at the cursor and retained in local dictation history.
- **Safer public defaults:** local-only API bind, localhost API endpoint target, `INFO` logging, and transcript text scrubbed from logs.

Try Parakeet v3 in the browser here: <https://huggingface.co/spaces/nvidia/parakeet-tdt-0.6b-v3>

## Android app (VoxNote)

A native Android client for the same self-hosted host lives in `android_app/`. It targets Android 10+ and provides:

- a voice keyboard that can switch back to your previous keyboard in one tap;
- a draggable floating microphone bubble over other apps, which inserts the transcript into the focused field;
- long-form meeting capture that survives the screen turning off;
- call recording and call notes (Calls tab), with retained compressed audio, optional caller metadata, per-app enable/disable and local diagnostics for tuning WhatsApp/VoIP calls;
- excluded callers can be added from a past call in the Calls tab or by number in Settings; calls from excluded callers are discarded as soon as VoxNote recognizes them (the call screen text and call log are used for caller identification);
- a four-language UI (English, Deutsch, русский, український);
- durable offline retry for recordings when the host is unreachable;
- in-app update check (Settings > Updates) that reads GitHub Releases and installs newer signed APKs.

**Download and install:** get the latest signed APK from the [Releases page](https://github.com/Rosti-dev/Speech-to-text-dictation/releases) (the `VoxNote-1.0-vc<N>.apk` asset of the rolling `v1.0` release, for example `VoxNote-1.0-vc10.apk`), copy it to the phone and open it from the phone's file manager. Allow "Install unknown apps" for that file manager if Android asks. The APK is sideloaded and not distributed through Google Play. Settings > Updates in the app checks the same release and can install newer builds for you (a notification tells you when an update is downloaded and ready).

**Android Auto (dictate to Notes while driving):** VoxNote appears in Android Auto as a media source with one item, "Dictate to Notes". One-time setup: in the Android Auto phone app open Settings, tap **Version** repeatedly until developer mode is on, open the three-dot menu, **Developer settings**, and enable **Unknown sources**. Then in Android Auto open the media sources list, choose VoxNote and select "Dictate to Notes" to start recording; select it again (or press pause/stop or a steering-wheel/headset button) to stop. VoxNote transcribes through your host and saves a note; the car screen shows "Recording...", "Transcribing...", then "Saved to Notes: ...". On Android 14+ a microphone foreground service cannot start from the background, so drive dictation needs while-in-use eligibility: enable VoxNote's floating microphone bubble (Settings > Floating microphone) or open VoxNote on the phone before selecting the item; otherwise the car shows "Open VoxNote or turn on the floating mic, then try again" and nothing is recorded. The phone must be paired with the host first. Android Auto does not allow custom dictation apps to draw their own car screens, so this media item is the supported surface.

Quick start:

1. On the host PC, start the desktop app and turn on pairing mode: use the tray **Pairing Mode** submenu (5 / 15 / 60 minutes, or until turned off) or open **Pair New Device...**. Both open the same **Pairing Mode** window (titled `Pairing Mode - VoxNote`), turn Host API Server on automatically, and show the endpoint rows and live requests; a tray preset enables pairing mode for that duration while **Pair New Device...** enables it for 15 minutes if it was off. Show the `https://...` host address, then compare the matching code on both screens, tap **Codes match** on the phone, and click **Allow** on the host. See [Host PC setup](#host-pc-setup).
2. Open VoxNote, go to **Pair with host**, enter the host `https://` address (and optional device name), choose Guest or Owner, and tap **Pair**. Both screens now show the same matching code; tap **Codes match** when they match, then allow microphone and notification permissions.
3. Optional features:
   - **Voice keyboard:** Settings > Voice keyboard > open the system keyboard settings, enable **VoxNote**, then choose it as the active keyboard.
   - **Floating microphone bubble:** Settings > Floating mic button; grant "Display over other apps" and enable the VoxNote accessibility service.
   - **Call recording / automatic transcript insertion / call-screen caller labels:** Settings > Calls and floating mic insertion > enable **VoxNote call audio and text insertion**. Android silences other apps' microphones during calls unless this accessibility service is enabled, so call capture requires it. If the service is greyed out on a sideloaded install, open App info > three-dot menu > Allow restricted settings first.
   - **Caller names:** optional call-log and contacts access can be granted from Settings > Call recording. Call audio is compressed OGG/Opus, stored locally, auto-deleted after 30 days by default, and capped at 1 GB by default; both limits and current usage are in Settings > Call audio storage. Call transcripts stay on the phone under Notes > Calls and are never typed on the PC. The host still performs speech recognition.
   - **Call diagnostics:** local-only records for tuning WhatsApp/VoIP calls can be copied or exported from Settings > Call diagnostics; nothing is sent automatically.
4. To build from source, see [android_app/BUILD.md](android_app/BUILD.md).

Notes and limitations:

- The Android client is self-hosted/sideloaded. It uses an accessibility service (call-time microphone capture, floating-bubble text insertion and call-screen caller labels) and "display over other apps", so it is not intended for Google Play distribution.
- Call capture requires the VoxNote accessibility service enabled and the app process alive; if the app is force-stopped or the service is off, calls are not recorded.
- **iOS status:** an experimental iOS client (source only, not yet built) lives in `ios/`; its Swift source is complete but has not yet been compiled, and the first macOS/Xcode build is pending. The iOS client is not part of a published release yet; it will be added once the first Mac build produces a signed IPA. See [ios/README.md](ios/README.md).

## Requirements

- **Windows** is the tested target. macOS 12+ on Apple Silicon has a native desktop source install path (`install_macos.sh`, see [macOS (Apple Silicon)](#macos-apple-silicon)); it needs first-run verification on a real Mac, ships no signed/notarized `.app`, and Intel Macs are not supported. Linux packages/scripts provide headless API/server mode; the Linux desktop tray UI is Windows-first and less tested.
- Python 3.10–3.12 (Python 3.12 recommended; `install.ps1` installs 3.12 if needed, and `install.sh` validates 3.10–3.12).
- NVIDIA GPU with CUDA recommended; CPU fallback is available for smaller models.
- About **8 GB free disk** for the default install (app, dependencies and core models); downloading **all optional models adds ~12 GB**.
- The default installer fetches the core models - Moonshine Streaming Medium (~500 MB) and Parakeet v3 (~1.2 GB). Cohere Transcribe is gated on Hugging Face and needs `--token` when downloading it (`python scripts/download_models.py --models cohere --token <hf_token>`). The local model/cache folders are intentionally ignored by git.

## Installation

### Windows installer (recommended)

1. Download `VoxNote-Setup-1.0.0.exe` from the [Releases page](https://github.com/Rosti-dev/Speech-to-text-dictation/releases) and run it.
2. The installer:
   - installs Python 3.12 if needed (via winget or python.org);
   - creates a per-user virtual environment at `%LOCALAPPDATA%\Programs\VoxNote`;
   - installs the dependencies (CPU PyTorch, or CUDA PyTorch when an NVIDIA GPU is detected);
   - downloads the core models (Moonshine Streaming Medium ~500 MB and Parakeet v3 ~1.2 GB);
   - creates the `VoxNote.lnk` shortcut;
   - registers an uninstaller in Windows Apps & Features.

The installer needs an internet connection and about 8 GB of free disk space.

### Windows portable zip

1. Download `VoxNote-1.0.0-portable.zip` from the [Releases page](https://github.com/Rosti-dev/Speech-to-text-dictation/releases) and extract it anywhere.
2. From the extracted folder, run `install-portable.bat` (portable mode; same as `install.bat -Portable` or `powershell -ExecutionPolicy Bypass -File .\install.ps1 -Portable`).
3. Start VoxNote with `start.bat` or `launch.pyw`.

The portable setup installs into its own folder and does not create a registry entry or an Apps & Features uninstaller.

### Linux `.deb` (headless API/server)

```bash
sudo apt install ./voxnote_1.0.0_all.deb
voxnote-setup
voxnote --host 127.0.0.1 --port 9000
```

`voxnote-setup` runs once: it copies the app to `~/.local/share/voxnote/app`, creates a virtual environment and installs dependencies. `voxnote` then runs `run.py --api` with the arguments you pass (for example `--host 127.0.0.1 --port 9000`). The Linux desktop tray UI is Windows-first and less tested; the `.deb` is intended for a headless API host.

### macOS (Apple Silicon)

Native macOS desktop support is available from source for **Apple Silicon (arm64) Macs on macOS 12 or newer**. Intel Macs are not supported: `torch>=2.6` has no macOS x86_64 wheels. This path needs first-run verification on a real Mac and ships **no signed or notarized `.app`**.

Requirements:

- macOS 12+ on Apple Silicon.
- Python 3.10-3.12 with Tkinter (for example `brew install python@3.12 python-tk@3.12`, or Xcode Command Line Tools).
- `ffmpeg` is optional and only needed for transcribing media files (`brew install ffmpeg`).
- A virtual loopback audio device such as BlackHole or Loopback is optional and only needed for system-audio capture.

Install from the `VoxNote-<version>-macos-source.zip` release asset (extract it first) or from a git checkout:

```bash
chmod +x install_macos.sh start.command
./install_macos.sh
# or, to also install the experimental NeMo/Parakeet stack:
./install_macos.sh --with-parakeet
```

`install_macos.sh` checks for Apple Silicon and Python 3.10-3.12 with Tkinter, creates `venv/`, installs `requirements-macos.txt` plus `requirements-api.txt`, downloads the default Qwen model, and creates `~/Applications/VoxNote.app`. Start it with `open ~/Applications/VoxNote.app`, or run `./start.command` from the source folder as an alternative without the app wrapper.

- **First-run permissions:** grant **Microphone** access when prompted (dictation), **Accessibility** and **Input Monitoring** under System Settings > Privacy & Security (global hotkeys and paste), and allow the **Local Network**/firewall prompt if macOS asks.
- **Models:** the default working model on macOS is **Qwen** (`transformers`, CPU). **Parakeet** needs the optional NeMo stack (`./install_macos.sh --with-parakeet`); it is experimental on macOS and currently guarded to Windows, so Qwen is the default working model. If NeMo fails to install, setup continues with Qwen.
- **Hotkeys:** the default is `ctrl+alt+f9`; Command and Option combinations are supported, while the AltGr tap workaround is Windows-only. Use the **Hotkeys** dialog to capture the keys you press.
- **System audio:** capture needs a virtual loopback device such as BlackHole or Loopback; install it and select it as the system-audio input in the menu.
- **LAN / Tailscale host:** start the app and turn on pairing mode via the tray **Pairing Mode** submenu or **Pair New Device...** (both open the Pairing Mode window and turn **Host API Server** on automatically), then enter the Mac's LAN address or Tailscale `100.x` address on the phone, choose the role, tap **Pair**, compare the matching code, tap **Codes match** on the phone, and click **Allow** on the Mac.
- **Headless host:** from the source folder run:

```bash
API_KEY=your-strong-token venv/bin/python run.py --api --host 0.0.0.0 --port 9000
```

`API_KEY` is required when binding `--api` to a non-loopback host such as `0.0.0.0` (`127.0.0.1` stays local-only without it).

Status: source install path only; needs first-run verification on a real Mac; no signed/notarized `.app`; Intel Macs are not supported.

### From source

**One-command setup (Windows):**

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Options: `-Cpu` (force CPU PyTorch), `-SkipModels`, `-SkipDeps`, `-SkipShortcut`, `-StartMenu` (also create a per-user Start Menu shortcut), `-Portable`, `-NoPause`.

**One-command setup (Linux):**

```bash
./install.sh
```

`install.sh` validates Python 3.10-3.12 and creates the project `venv/`. To run the headless API on a server after setup:

```bash
venv/bin/python run.py --api --host 127.0.0.1 --port 9000
```

On macOS use the [macOS (Apple Silicon)](#macos-apple-silicon) install path (`./install_macos.sh`) instead; `install.sh` remains the Linux headless setup helper.

**Manual setup:**

```bash
git clone https://github.com/Rosti-dev/Speech-to-text-dictation.git
cd Speech-to-text-dictation
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
pip install -r requirements-api.txt   # only needed for API hosting / headless --api mode
```

For NVIDIA GPU support, install the PyTorch build matching your CUDA version. For CUDA 12.4:

```bash
pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu124
```

Without this, `pip install -r requirements.txt` resolves torch to the **CPU-only** wheel and parakeet silently runs on CPU instead of the GPU. The `cu124` index currently publishes up to torch 2.6.0+cu124, which satisfies the `>=2.6.0,<3.0` constraint.

## Building release artifacts

Install the dev dependencies, then build all release artifacts:

```bash
pip install -r requirements-dev.txt
venv\Scripts\python.exe scripts\build_release.py all
```

Outputs:

- `dist/VoxNote-Setup-1.0.0.exe` - Windows installer
- `dist/VoxNote-1.0.0-portable.zip` - Windows portable zip
- `dist/voxnote_1.0.0_all.deb` - Linux `.deb` (headless API/server)
- `dist/VoxNote-1.0.0-macos-source.zip` - macOS (Apple Silicon) source zip
- `dist/SHA256SUMS.txt` - checksums

The script requires a clean committed git tree and builds the PyInstaller executable in `build/pyinstaller-venv`.

Android builds are produced separately with Gradle (see [`android_app/BUILD.md`](android_app/BUILD.md)): `dist/VoxNote-1.0.apk` is the newest signed APK (mirrored to `S:\VoxNote-1.0.apk`), older builds stay in `dist/archive/VoxNote-1.0-vc<N>.apk`, and the rolling `v1.0` GitHub release is updated by editing the release and replacing its `VoxNote-1.0-vc<N>.apk` asset (see the release checklist in `android_app/BUILD.md`).

## Running

Single cross-platform entry point (recommended for shortcuts / pinned tiles / desktop launchers):

```bash
python launch.pyw
```

- **Windows**: The `.pyw` extension is registered by the Python launcher to invoke `pythonw.exe`, which has no console window. Double-clicking `launch.pyw` from Explorer, or invoking it from a `.lnk` shortcut, never flashes a terminal window.
- **Linux/macOS**: Make it executable once (`chmod +x launch.pyw`) and double-click or `./launch.pyw`. The shebang invokes Python 3 directly.

`launch.pyw` runs the app **in-process**: it imports `run.py` and calls its `main()` directly, so there is no detached subprocess, no second Python startup, and no console window. The `.pyw` extension already routes through `pythonw.exe` on Windows, which has no console attached. The `VoxNote.lnk` shortcut is created by `fix-shortcut.ps1`; it points at `pythonw.exe launch.pyw` so the launcher chain has no `.bat` step that could spawn a transient `cmd.exe`.

The bundled icon at `assets/srs.ico` is automatically applied to the `VoxNote.lnk` Desktop shortcut by `fix-shortcut.ps1`, so the entry shows the VoxNote artwork in the file manager. Run that script after moving the project or upgrading Windows:

```bash
powershell -ExecutionPolicy Bypass -File .\fix-shortcut.ps1
powershell -ExecutionPolicy Bypass -File .\fix-shortcut.ps1 -CreateInStartMenu   # also add a per-user Start Menu shortcut
```

For foreground / debug / advanced CLI use:

```bash
python run.py                  # foreground, import time visible
python run.py --background     # detached + CREATE_NEW_PROCESS_GROUP on Windows,
                               # returns immediately so a script / shell wrapper
                               # can launch and exit
python run.py --debug          # foreground + verbose tracing
python -m src.main             # direct module entrypoint
```

The `--background` flag is what `run.py` uses to fork-and-exit so the caller
gets control back in under a second. `launch.pyw` deliberately does NOT use
it (it imports in-process); use `--background` only when you want the same
"launch and forget" semantics from a different shell, e.g. a Scheduled Task
or a CI script that needs to start the API and continue.

The app appears in the system tray. Models are downloaded automatically on first use.

## Usage

1. Press the configured hotkey, default `Ctrl+Alt+F9`, to start recording (change it from tray -> **Hotkeys...** -> **Capture**).
2. Speak clearly into the selected microphone.
3. Press the hotkey again or wait for silence detection in batch mode.
4. The transcription is pasted into the active app and saved in local history.

### Batch vs streaming mode

- **Batch mode** is the default. Audio is recorded first, then transcribed and pasted once.
- **Streaming mode** is opt-in from the tray. The app waits for the model to load before opening the microphone, then pastes transcription chunks as you speak. Stopping streaming finalizes the remaining tail and saves the combined transcript to tray history.

Right-click the tray icon to enable or disable streaming. Normal batch mode remains available when streaming is off.

**Recording controls in the tray:** while recording, **Abort Recording
(discard)** stops the microphone and throws the buffered
audio away - no paste, no history entry, no offline outbox. It is the
non-destructive-to-your-workflow sibling of Stop. **Unload Model Until Next
Use** frees the model's RAM/VRAM; the next recording or API request loads the
same model again. While a model is loading the same entry becomes **Cancel
Model Load (stay unloaded)**, so a startup/warm-up load can be abandoned
without waiting for it to finish (a native `from_pretrained` call cannot be
interrupted mid-flight; the adapter is released at the next checkpoint).

**Startup loading:** Settings → General → **Load the model on startup**. Turn
it off to boot with no model in RAM/VRAM; the first use
loads it lazily. This is useful when a cold load would compete with a
remote-desktop/encoder workload immediately after boot.

**Floating controls:** enable the floating window from Settings → General
(**Show floating control window**). Local/Remote
changes **where text is pasted**, never the model: Local pastes here, Remote
delivers to the configured VoxNote host. Choose the model/backend separately. The
delivery target may be switched **while you are recording** (as long as
streaming mode is off) - the new target applies to the transcript that follows.
A streaming session or an in-flight transcription keeps its target until it
finishes. Locally recognized remote text is queued durably until the host
acknowledges it; the receiving host also needs the updated `/client/text`
endpoint.

The island uses its original compact **340×138** size. **X / Escape / Alt+F4
hide only this window**: recording, hotkeys and API service keep running. Reopen
it from the tray. **–** minimizes it to the taskbar: the island keeps its own
taskbar button, so one click brings it back (the tray toggle restores it too).
Leaving it enabled when quitting the app restores it on the next launch;
explicitly hiding/disabling it leaves the next launch hidden. Completed drags
save its position, with work-area clamping on restore. Its scrollbar appears
only when text overflows; selection and scrolling still work.

**Transcribing a file:** drop an audio or video file on the island (Windows
shell drag-and-drop), or use tray → **Transcribe audio file…**. Supported
containers: WAV, MP3, M4A, AAC, OGG/OGA, OPUS, FLAC, WMA, AIFF, AMR, M4B plus
MP4, M4V, **MKV** (OBS's default recording format), WEBM, MOV, AVI, WMV, FLV,
TS/M2TS/MTS, OGV and 3GP. Audio-only containers are decoded directly; video
containers are read with **ffmpeg**, which extracts the audio track (ffmpeg
must be installed and on `PATH` for those). The transcript is pasted where the
island is used, exactly like dictation. A long recording is streamed: the
client sends it in ten-minute blocks and joins the transcripts, so there is
**no length limit**, the client's memory stays flat and the host is never
blocked behind one enormous upload. A dropped file that cannot be used --
unsupported type, or the app is busy dictating -- says so in the island's
status line instead of failing silently.

The window shows hotkey/button recording state, a lightweight voice meter,
and a full scrollable/selectable transcript (Ctrl+C or right-click to copy a
passage). **Copy last** copies the completed transcript; **History** opens a
small read-only history reader. Ready/connected is cyan, listening green,
processing/waiting purple; loading/error states remain distinct. Dragging is
clamped to the nearest monitor's work area where supported.

**Desktop API wait status:** the floating window shows `Working… 3.2 s` while
your laptop waits for its host, `Waiting / retrying…` during retry backoff, and
`Done in 4.8 s` after a result. Elapsed time includes client queue/upload/response
wait and retries, not just server inference. The counter runs on the existing
UI pump, does not reset between retry attempts, and does not replace live
Listening or selectable transcript text. Display-only previews do not overwrite
the last real request's timing.

**Hotkeys:** tray → **Hotkeys…** displays the current bindings. Every row has a
type selector (**Toggle recording** or **Push-to-Talk hold**), plus **Capture**
(press the new combination), **Clear** and **Remove**; then press **OK**.
**Add Hotkey** appends a new row (default type Toggle); multiple Push-to-Talk
rows are supported, any row can be removed while at least one binding remains,
and at least one binding is required overall (up to 16 bindings total). Bindings
are saved to `.selected_hotkeys` using schema version 2
(`{"version": 2, "bindings": [{"combo": "ctrl+alt+f9", "type": "toggle"}, {"combo": "ctrl+space", "type": "ptt"}]}`);
existing version 1 files and legacy `.selected_hotkey1/2/3` and
`.selected_hotkey_ptt` files migrate once and are then deleted, and clearing a
row is saved even when the config default would have filled it. A binding requires
its **exact** modifiers: `Ctrl+Shift+Alt+Y` no longer fires a `Ctrl+Shift+Y`
binding (and `Ctrl+Shift+Alt+X` does not fire `Ctrl+Shift+X`), so
extra-modifier combinations stay free for other apps. Capture records the
physical key, so shifted symbols such as `Ctrl+Shift+<` stay bindable on layouts
where Shift changes the produced character; combinations that only resolve to a
phantom scan code (for example `Ctrl+Shift+>` on a German layout) are rejected
with a message instead of registering a binding that never fires. The dialog
warns when a key name matches more than one physical key on your layout (for
example `Ctrl+Shift+Y`, which also matches `Ctrl+Shift+Z` on German keyboards).
The health monitor now refreshes bindings without resetting the keyboard
library's hotkey table, and keeps monitoring after a forced re-register, so
hotkeys no longer go dead for minutes after startup. `Ctrl+Space` works as a
PTT chord, but Windows often uses it to switch input languages and many IDEs
use it for completion: rebind the Windows shortcut or choose another
combination, and do not run two dictation apps that both listen for it.
`Ctrl+Shift+Y` also opens the Bitwarden extension, so the default is now
**Ctrl+Alt+F9** (avoid `Ctrl+Shift+X`: VS Code uses it for the Extensions
view). Bare `AltGr` can be captured and works as a clean tap (holding it while
typing special characters does not toggle). These are suggestions, not
automatic changes to saved bindings. Bitwarden's shortcut can instead be
changed/cleared at `chrome://extensions/shortcuts` or
`edge://extensions/shortcuts` under **Activate the extension**.

Global bindings use a low-level keyboard hook and work in any focused normal
window (browser, editor, terminal, OpenCode). They can only be blocked by an
elevated (Administrator) foreground window, the UAC/secure desktop, or another
program that swallows the key. For the most reliable bindings across layouts
and apps use function-key chords (`Ctrl+Alt+F9`, `Ctrl+Shift+F10`) or
`Ctrl+Alt+<letter>`; avoid single-key symbols and browsers' own shortcuts.
On macOS the same function-key style bindings need Accessibility and Input
Monitoring permissions.

With streaming output **off**, a visible island still provides best-effort
display-only previews: short audio slices, at most one inference at a time,
skipped when busy, and no automatic partial paste/history/clipboard writes. Stop runs the
normal final batch transcription; preview wording can differ. Preview still
costs ASR work (it is not free). API-backed preview requires the host's updated
preview capability; older hosts retain normal batch delivery without extra
preview requests.

If your dictation cannot be transcribed at all - the host was unreachable when the app closed, or the model failed to load - it is kept in `transcripts/pending_*.wav` and delivered automatically on the next start (paste + history), with a **Resend pending dictation (N)** tray entry while anything is queued. A `.json` sidecar preserves the recording's request ID across retries and client restarts. The running host deduplicates that job; cached receipts are bounded and do not survive a host process restart, so arbitrary crash recovery is not an exactly-once paste guarantee.

## Configuration

**Desktop settings:** tray → **Settings...** (the single Settings entry in the
tray; there is no separate Settings submenu). The modernized Settings window is
a modeless, scrollable card layout with a sticky footer (**Reset all
preferences...** on the left, **Close** on the right; the destructive reset is
deliberately not offered in the tray menu). Changes save immediately; the
window stays open until you close it and does not pause recording supervision.
“Strip thinking sounds” removes standalone `uh`/`Uh`/`UH` before delivery,
including the final streaming tail and host-side API paste. German `er` and bare
`um` remain protected. Desktop API clients forward the option to the host; pending
audio retains its original filter mode across retries.

**Dictation Language:** choose `Auto (model detects)`, English, German, Russian
or Ukrainian from the **Dictation Language** settings section. Parakeet (and
Parakeet + Speakers) auto-detect 25 European languages including en/de/ru/uk, so
the hint does not pin or restrict them. Canary supports all four explicitly.
Cohere supports English/German in this selector; the tray's Cohere **Language**
submenu keeps Cohere's 14-language list. **API Endpoint** host owns the language
(a client-sent language is ignored). Changing the language reloads the active
model safely in the background: while recording, processing, streaming
finalization or host requests are active, the change is queued and applied once
idle, so no in-flight inference is interrupted. Cohere's tray language choice
updates the global dictation language when it is English/German, and resets the
global dictation language to Auto when a Cohere-only language (e.g. French) is
chosen (this cross-model change is logged).

**Audio Input:** the **Audio Input** settings section selects the input source
(`Microphone only`, `System audio only`, or `Microphone + system audio`), the
microphone device and the system-audio device. Source changes take effect on the
next take (batch or streaming start), so they can be changed while recording
without disturbing buffered audio; microphone changes hot-swap immediately
(except for a system-only source, where the microphone choice is just stored for
later). System audio capture on Windows requires an enabled **Stereo Mix** or a
virtual loopback input (e.g. **Realtek Stereomix** or **VB-Cable**). System-only
mode needs such a loopback input and raises a clear error when it is unavailable;
microphone + system mixes both inputs into a level-preserving combined signal
and falls back to microphone-only with a warning if system audio cannot be opened.
VAD/silence auto-stop behavior is unchanged: it watches the captured stream as
before, and system-inclusive sources (especially continuous system audio) may
need a manual stop. Stale saved microphone/system-device ids are cleared to the
default when devices disappear.

**Recording Archive:** the **Recording Archive** settings section controls an
optional, local-only archive, **off by default**. When enabled, local dictation
recordings are saved as PCM16 WAV under `PROJECT_ROOT/recordings` (the gitignored
`recordings/` folder next to the app), and valid remote uploads handled by the
host are preserved byte-for-byte with their original (sanitized) file extension
plus a JSON sidecar recording timestamp, source, model, request ID and original
filename. Defaults are **3 months** (90 days) retention and a **5 GB** (5120 MB)
size cap. Cleanup runs automatically at startup and after new recordings are
saved; enabling archiving or changing retention/size while enabled also prunes.
**Clean up now** prunes immediately even while archiving is disabled. Disabling
archiving never deletes existing files, and resetting preferences leaves archive
files intact. Cleanup deletes recordings older than the selected age first, then
removes the oldest recordings until total size is under the cap (the newest
recording is kept even if it alone exceeds the cap).

Archive policy: the **host** archives every valid non-preview `/asr` and
`/v1/audio/transcriptions` upload, including streaming chunks sent by API
Endpoint clients. A client archives locally only when its active model is not
**API Endpoint** - full local batch recordings and the full stopped streaming
recording (not individual streaming chunks) - so API Endpoint clients do not
double-archive. Aborted recordings and display-only previews are never archived;
decode failures and over-limit uploads are rejected before archiving, while
valid audio with an empty transcript is still archived.

Settings live in `config.yaml` (local, gitignored - copy it from `config.example.yaml` on a fresh clone). Keeping the real file untracked means the auto-updater's `git pull --ff-only` can never conflict with local settings. Public-safe defaults are local-only:

```yaml
app:
  log_level: "INFO"

model:
  active: "parakeet"
  auto_unload_minutes: 360
  api_endpoint:
    url: "https://127.0.0.1"
    port: 9000

api_host:
  enabled: false
  host: "127.0.0.1"
  port: 9000
```

The model unloads after 360 minutes of inactivity by default. Set `model.auto_unload_minutes: 0` to keep it loaded indefinitely. While **Host API Server** is enabled the model is kept loaded permanently, so a client that connects at any moment gets instant transcription instead of a multi-minute cold start; turning hosting off restores the regular idle-unload behavior.

**Updates:** with **Auto-update** enabled (Settings → Updates), the app checks silently every 30 minutes and pulls new commits. It never restarts on its own - the tray then shows **Restart to apply update**, which you click whenever it suits you. The launcher's startup check needs no restart because all modules are imported after the pull. Automatic updates require a git checkout; installed builds (Windows installer/portable and Linux `.deb`) are updated by installing a new release from GitHub Releases. **Settings → Updates** also has **Check for updates now** and a **Last checked** timestamp (independent of Auto-update). The tray tooltip and Settings > About VoxNote show **Last update applied** as a local timestamp plus build label; it is stamped on the first launch of each new build (autoupdate restart, git pull or installer update).

## API hosting

The tray can host a FastAPI server so other devices on your LAN can use this PC as a transcription backend. Hosting is **off by default** and binds to `127.0.0.1` by default. Use it when, for example, a laptop without a GPU wants to dictate through a desktop's larger model.

Local models are marked ready only after an internal synthetic inference warms
them up; its output is never delivered. API work uses a bounded FIFO queue,
with retries attached to their original job. `/health` reports liveness and
queue/inference state; `/ready` distinguishes warm-up or stalled inference.
Busy/pending work returns retryable 503 responses instead of growing an
unbounded backlog. See [API reliability and limits](docs/api.md#post-asr).

The recommended setup uses **pairing v3** (matching code + host Allow) from the tray. No manual API keys and no hand-edited config secrets. The public API is **HTTPS-only**: the host keeps a persistent self-signed identity certificate (ECDSA P-256; encrypted with DPAPI on Windows, mode 0600 on POSIX) and advertises its `host_id` (SHA-256 of the certificate public key). Clients pin the certificate and `host_id` instead of trusting a system CA.

### Host PC setup

1. Install and start the app the same way as for local dictation - preferably the silent **VoxNote** desktop shortcut (`VoxNote.lnk`, or double-click `launch.pyw`): both run consoleless via `pythonw.exe`. `start.bat` works too but always flashes a `cmd.exe` window, so avoid it for everyday starts.
2. Decide how the host should be reachable on the LAN. Either:
   - Right-click the tray icon, open **Host API Server** and pick the bind address (for example **All interfaces (0.0.0.0)** or a specific LAN IP; the choice persists). While hosting is on, the `Endpoint: ...` line and **Copy API Endpoint** also live inside this submenu, not at the top level; or
   - Set `api_host.host` in `config.yaml` to a LAN IP (for example `192.168.1.50`) instead of `127.0.0.1`, then restart, or
   - Start the app with `python run.py --api --host YOUR_LAN_IP --port 9000` for a headless host.

   The committed defaults keep the host on `127.0.0.1` so a fresh checkout does not broadcast to your LAN. Only widen the bind on networks you trust.
3. Turn on **Pairing mode** for the host. Either use the tray **Pairing Mode** submenu (**Turn off** / **On for 5 minutes** / **On for 15 minutes** / **On for 60 minutes** / **On until turned off**, plus the **Allow Owner (PC output) requests** checkbox), or right-click the tray icon and choose **Pair New Device...**. Both open the same modeless **Pairing Mode** window (titled `Pairing Mode - VoxNote`): **Pair New Device...** turns **Host API Server** on automatically if it was off (and keeps it on across restarts until you choose **Turn off**), turns pairing mode on for 15 minutes if it was off (closing the window then turns mode off; if pairing mode was already on from the tray or admin API, closing keeps it on), and shows the `https://` host endpoint(s) - LAN and Tailscale when available - with Copy buttons. Choosing a duration in the tray **Pairing Mode** submenu enables pairing mode for that duration and then opens the same window (mode already on, so closing the window keeps it on); the hub shows the endpoint rows, instructions and live requests. Turning **Host API Server** off (tray **Host API Server → Turn off**) also turns pairing mode off.
   - Pairing mode is in-memory, starts **off** at app launch, and never persists; it auto-expires after the chosen duration. The tray check mark follows the chosen preset; a mode enabled through the admin API (`POST /pair/mode`) shows its status line and checks a preset only when its TTL matches 5/15/60 minutes or indefinite.
   - The window lists active requests (device/platform/source IP, wanted role, matching code, countdown) with **Allow** and **Deny**, has a **Turn off pairing mode** button, and shows the **Allow Owner (PC output) requests** checkbox (default off; stays as set while the app runs).
4. On the phone, open VoxNote and choose **Pair with host**, enter the `https://` address shown on the host (and optional device name), choose the role (**Guest - transcription only** default, or **Owner device - PC output**), and tap **Pair**. Nothing is typed on either device except that address, and no PIN is shown or entered: both screens now show the same 12-character matching code (`XXXX-XXXX-XXXX`). A **Pairing request** popup on the host shows the device name/platform/source IP, the wanted role and the code (it pops even if the Pairing Mode window is closed or minimized). Compare the codes, tap **Codes match** on the phone, then click **Allow** on the host. **Allow** only becomes active after the phone taps **Codes match**. Never click **Allow** unless the codes match. Requests expire after about two minutes; closing a pending popup with X denies that request. When pairing mode is off (or has expired), no host window or popup appears and the phone gets `pair_mode_off`.
   - **Owner** requests need **Allow Owner (PC output) requests** enabled on the host; otherwise the phone shows an error asking you to enable it or choose Guest, and the desktop **Connect to Host** dialog appends a hint to choose Guest or enable **Allow Owner (PC output) requests** in the host's Pairing Mode tray menu (the host's `pair_role_not_allowed` message is kept as-is).
   - Up to 4 requests can be pending at once; each has its own code and host entry.

The desktop client ("Connect to Host...") follows the same matching-code flow: enter the `https://` address, click **Connect**, choose Guest or Owner in the dialog, compare the code, click **Codes match** on the client, then **Allow** on the host. The granted role is read back from the host.

The hidden legacy PIN fallback (`POST /pair/complete` with `pin`) is kept only for headless setups and is accepted only while a session is still in state `created` (host-origin sessions only, never claimed by method 3). Every paired client must call `GET /pair/me` right after pairing (the desktop client does this before saving the token); unconfirmed devices are auto-revoked 15 minutes after pairing.

### Laptop / client setup

1. Install and start the app on the laptop the same way.
2. Right-click the tray icon and choose **Connect to Host...**.
3. Fill in:
   - **Host URL (https://)** and **Port** (from the host dialog). A missing scheme defaults to `https://`; an explicit `http://` URL is rejected with a re-pair/use-https error at every client entrypoint, including persisted URLs.
   - **Alternate URL/IP** (optional; for example the host's Tailscale or WireGuard address). It is tried when the host URL is unreachable; explicit URLs must also be `https://`.
   - **Device name** (cosmetic label so the host can recognize this laptop later).
   - **Role**: **Guest - transcription only** (default) or **Owner device - PC output** (allows host-side paste by default, subject to the host-wide master switch and the host's **Allow Owner (PC output) requests** setting). The role is sent to the host in `POST /pair/begin`; there is no role selector on the host side.
4. Click **Connect**. The app performs a TLS bootstrap (no credentials sent yet), observes the host certificate, sends `POST /pair/begin` (with the chosen role) on that same connection, and shows the matching code computed locally from the observed certificate SPKI plus the handshake values. Compare it with the host screen; if both match, click **Codes match**. The app then polls `POST /pair/complete` until the host operator clicks **Allow**. On approval it calls `GET /pair/me` first (marks this device confirmed and reads its role/scopes); only if that succeeds does it save the bearer token (`.selected_api_endpoint_token`), pinned certificate (`.selected_api_endpoint_cert`) and `host_id` (`.selected_api_endpoint_host_id`), plus the URL/port/fallback routes, and switch the active model to **API Endpoint** automatically. The granted role (Guest or Owner) is shown in the dialog.

You can edit the alternate routes later from the tray's **API Endpoint** submenu (**Set API Endpoint...**, which shows the current target above it) or from **Settings → Remote Host (API Endpoint)**. The Settings window supports multiple fallbacks (Add/Remove) and a **Save & reconnect** button. The connection scan is deterministic: the entered primary is tried first, then your alternates in order, then learned Tailscale routes (the host's `/health` only teaches Tailscale `100.64.0.0/10` addresses, scoped to the current primary `host:port`; removing a learned route in the UI suppresses it for that scope, and re-pairing/changing host or port clears old learned/suppressed routes). Loopback, link-local, multicast, unspecified, `localhost` and `172.16.0.0/12` fallbacks are rejected with a warning, and unsafe persisted fallbacks are cleaned up; a failed scan reports the entered primary. Editing URL/port/fallbacks keeps the pinned certificate; changing to a different host identity requires Forget host and re-pair.

Pairing always saves the **entered** host as the configured primary; if the host only answered on an alternate during pairing, that winning route is stored as the first alternate and the completion message names it. Learned Tailscale routes are never used to prefill the pairing alternates, and if an existing install still has a Tailscale address saved as its primary, startup promotes a valid non-Tailscale alternate (or the config URL) to primary and keeps the Tailscale route as an alternate. While the client runs on a fallback route, the periodic liveness check probes the configured primary first and switches back as soon as it is ready again; a failing/loading primary never marks the fallback connection disconnected. Stale learned routes are cleared once the host explicitly advertises no Tailscale address, except a learned route that is currently serving the connection. Pin failures now report their real cause instead of a generic message: an older token-only pairing (`.selected_api_endpoint_token` without certificate/host_id) says the saved pairing is from an older build, while a corrupt certificate, missing file or cert/host_id mismatch each name the specific problem; re-pairing repairs it without restarting.

You do **not** need to invent or paste an API key. The token, pinned certificate and `host_id` are generated/saved by the pairing flow for you and are gitignored along with the rest of `.selected_*` state. **Migration note:** pairing store v1/v2 files are refused (old tokens are invalid) and clients that used plaintext `http://` must update and re-pair. Losing or replacing the host identity changes `host_id`, so every client must **Disconnect from Host** (Forget host) and re-pair.

### Remote Mode and host-side paste

By default the host only transcribes and returns text; the **client** pastes it locally. Remote Mode makes the **host** paste into whatever window is focused there - effectively remote typing. Roles set the default: **Guest** devices are transcription-only, **Owner** devices are allowed remote output by default (subject to the host-wide master switch `api_host.allow_remote_host_output`). The host operator can still override any device under **Settings → Host API (This Machine) → Manage paired devices...**. The **Paired Devices** dialog lists non-revoked devices newest-first in a scrollable window with a live summary (`N device(s): X allowed · Y blocked`). Each card shows the device name (bold), short ID (first 8 characters), paired and last-used times, an explicit **Allowed** (green) or **Blocked** (red) status badge, the **Allow remote typing on this host** checkbox, and a **Remove device...** button. Removing asks for confirmation, revokes the pairing token immediately via `DELETE /pair/devices/{device_id}` (the device must pair again), refreshes the list, and leaves the revoked entry recorded with `revoked=True` so existing tokens fail closed. Legacy v1/v2 device stores are not migrated (re-pair to get a v3 device); a paired client cannot approve itself. The config `api_host.allow_remote_host_output` is the host-wide master switch: paired devices also need their per-device flag, while API-key/headless clients follow the master switch.

### How transcription is routed once paired

API clients transcribe through whichever model is currently selected on the host's tray. The host owns the model: when the API is hosted in-process with the desktop app, `/model/switch` and per-request `?model=` overrides are rejected with `409`. To change the model used by your laptop, switch it on the host. The host also owns the language: a client-sent `language` form field is ignored while hosted (silently, for compatibility), so you can dictate German and English in the same session without a client pinning the model to one language.

### Advanced / headless fallback

For headless servers, CI runners, or automation that cannot use the tray, you can still set `API_KEY` and skip the pairing UI entirely:

```bash
# Windows
set API_KEY=your-strong-token
python run.py --api --host YOUR_LAN_IP --port 9000
```

```bash
# Linux/macOS
export API_KEY=your-strong-token
python run.py --api --host YOUR_LAN_IP --port 9000
```

With `API_KEY` set, the same value works as a bearer token for protected endpoints and as the admin credential for `/pair/start` (admin surface only). For normal LAN use from a laptop the tray's pairing flow is simpler and does not require typing secrets into `config.yaml`.

The public API is **HTTPS-only** (TLS >= 1.2, self-signed host identity pinned by clients); there is no plaintext HTTP fallback. `cryptography` is a core dependency (installed from `requirements.txt`; the Windows installer and Linux `.deb` already include it).

### Endpoints

The host tray runs two Uvicorn servers: a **public HTTPS** surface on the LAN-reachable port (default `9000`) and an **admin** surface bound to loopback HTTP only (default `9001`).

Public surface (HTTPS, LAN-reachable):
- `GET /health` (includes `host_id`)
- `POST /asr`
- `POST /v1/audio/transcriptions`
- `POST /pair/begin` (method 3 claim)
- `POST /pair/complete` (SAS poll; hidden legacy PIN fallback while state is `created`)
- `GET /pair/me` (paired device bearer; confirms the device)
- `/asr/jobs/{request_id}` and `/asr/jobs/{request_id}/cancel`
- `/client/text`, `/client/key`, `/client/logs`

Admin surface (loopback HTTP only):
- `GET /pair/mode` and `POST /pair/mode` (in-memory pairing mode: status, TTL up to 7200s or indefinite, `allow_owner`)
- `POST /pair/start` (legacy/admin/tools only; per-IP rate-limited at 5/minute)
- `GET /pair/session/{session_id}` and `POST /pair/session/{session_id}/decision`
- `GET /pair/devices`, `PATCH /pair/devices/{device_id}`, `DELETE /pair/devices/{device_id}`
- `POST /model/switch`

Splitting admin onto loopback means a LAN attacker who reaches `9000` cannot start sessions, read pairing codes, enumerate or revoke paired devices, or silently switch the host's model. The standalone CLI fallback (`python run.py --api`) serves both routers on one combined **HTTPS** port; its admin routes remain protected by `_is_admin_request` (loopback or `API_KEY`) - a documented deviation from the split loopback admin port. Direct `uvicorn src.api_server:app` without SSL flags is unsupported for LAN because the public API is HTTPS-only. See `docs/api.md` for the full reference.

Uploads are **unlimited by default** - a long single-session batch dictation from a PC client must never be rejected. `api_host.max_upload_mb` and `api_host.max_audio_minutes` in `config.yaml` add optional caps (`0` = unlimited); the decoded audio must still fit in the host's RAM. Local dictation and hosted requests share one model, so concurrent requests wait for each other.

### Firewall

LAN access still depends on your firewall. On Windows, allow inbound TCP on your chosen port for private networks, for example:

```powershell
New-NetFirewallRule -DisplayName "VoxNote API" -Direction Inbound -LocalPort 9000 -Protocol TCP -Action Allow -Profile Private
```

## Remote API endpoint client mode

The **API Endpoint** model is what the laptop uses to send audio to a host running this same API. The simplest way to configure it is the **Connect to Host...** pairing flow described above; that sets the URL, port, token, pinned certificate and host_id in one step and switches the active model for you.

If you only need to change the URL/port of an already-paired host (for example because the host's IP moved), use **API Endpoint → Set API Endpoint...** in the tray or **Settings → Remote Host (API Endpoint)**. Those fields accept only `https://` (bare hosts default to `https://`; explicit `http://` is rejected). The committed default points at `https://127.0.0.1:9000`, so a fresh checkout does not broadcast to a private LAN. Do not commit real tokens to `config.yaml`; the token and pinned host identity live in the local `.selected_api_endpoint_token`, `.selected_api_endpoint_cert` and `.selected_api_endpoint_host_id` files, which are gitignored. A persisted `http://` URL or a missing/mismatched pin is treated as unpaired (fail closed) until you Forget host and re-pair.

## Privacy notes

- Transcript text is no longer logged by default; logs record lengths/counts only.
- Dictation history is local plaintext on your machine.
- Failed transcription audio is saved under `transcripts/` for recovery and is gitignored.
- When the opt-in Recording Archive is enabled, original recordings (PCM16 WAV for local samples, original bytes/file for host uploads) and their JSON sidecars are stored under the gitignored `recordings/` folder.
- `last_recording.wav`, `.selected_*`, model caches, Hugging Face caches, and audio files are gitignored.
- Do not publish a working tree ZIP containing `venv/`, `models/`, `huggingface/`, `xet/`, `transcripts/`, `recordings/`, or local `.selected_*` files.

## Supported models

| Model | Languages | Best for |
| --- | --- | --- |
| Parakeet TDT 0.6B v3 | 25 European languages (auto-detect; incl. en/de/ru/uk) | Default, strong accuracy/speed balance |
| Moonshine | English | CPU-friendly local use |
| Canary 1B v2 | 25 European languages (explicit en/de/ru/uk supported) | Multilingual NVIDIA/NeMo use |
| Cohere Transcribe | 14 languages (dictation selector: en/de; tray keeps all 14) | High-accuracy gated model |
| Granite 4.0 1B Speech | EN/FR/DE/ES/PT/JA | Multilingual Transformers use |
| Qwen3-ASR 0.6B | 52 languages | Broad language coverage |
| ARK-ASR 0.6B | 19 languages (auto) | Efficient multilingual Transformers; CPU/GPU |
| Parakeet Redux 178 MB | 25 languages (auto) | Ternary Parakeet on Photon; **optional, see below** |

Model weights are downloaded at runtime from Hugging Face and are not redistributed by this project. Set `SRS_MODEL_CACHE` to a directory on a fast local SSD if the project itself lives on a slower drive; the 2+ GB NeMo/Hugging Face cache is then read from that directory while the source tree stays where it is.

### ARK-ASR (remote code)

`Edge0/ARK-ASR-0.6B` is an audio-capable Qwen decoder with a
Whisper-style encoder. It needs `trust_remote_code=True`, which runs the
modeling code shipped in the Hugging Face repository (the upstream
inference script does the same). It is prompted through the processor's
chat template and chunked at 29 seconds, just under the model's
30-second window. The 0.6B checkpoint uses roughly 4 GB of VRAM and is
the only ARK variant offered. The 3B variant was removed: its ~4B
parameters need roughly 10–11 GB of VRAM in FP16, it cannot load on an
8 GB card, and it was never validated on this host. ARK is not the
default; Parakeet v3 remains the recommended daily model.

### Parakeet Redux (optional)

`moondream/parakeet-redux` is a 1.58-bit ternary version of Parakeet v3:
the same architecture and 25 languages in **178 MB** instead of 1.2 GB,
running on Moondream's Photon runtime (`pip install moondream`) on CPU,
Apple silicon or CUDA. It is **not** the default and does not replace
Parakeet v3.

It is not installed here on purpose: `moondream` depends on `kestrel`,
which requires **torch>=2.8**, while this project's NeMo/Parakeet v3
environment is pinned to torch 2.6. Installing it into the same venv
would upgrade torch (and mismatch torchaudio), which is exactly the kind
of change that breaks Parakeet v3. The model is therefore registered but
**hidden from the tray menu** until the runtime exists:

```powershell
# only in an environment where torch>=2.8 is acceptable
pip install "moondream>=2.4"
```

With `moondream` installed, **Model → Parakeet Redux** appears
automatically; the default stays Parakeet v3. Without it, nothing changes.

## Troubleshooting

- **Model will not load:** confirm PyTorch/CUDA installation and available RAM/VRAM.
- **No audio detected:** choose the correct microphone from the tray.
- **Hotkey conflict:** change `hotkey.combo` in `config.yaml` or use the tray configuration.
- **Slow transcription:** try Parakeet, Moonshine, or GPU-enabled PyTorch.
- **API unreachable:** confirm host/port and firewall rules. From the laptop, also confirm that the host's tray still shows the **Host API Server** as enabled and that the endpoint matches what **Connect to Host...** was given. If you set `API_KEY` for headless use, the same value must be presented as the bearer token.
- **Pairing fails:** pairing requests expire after about two minutes (120s) and a claimed request is bound to one device, up to 4 pending requests at once. Check that **Pairing mode** is on on the host: use the tray **Pairing Mode** submenu (choosing a duration also opens the Pairing Mode window) or open **Pair New Device...**, which enables it for 15 minutes and turns it off again when the window is closed if it enabled it. Turning **Host API Server** off turns pairing mode off too. If the phone reports `pair_mode_off` ("Pairing mode is off on the host"), pairing mode is off or expired; turn it on and tap **Pair** again. A pairing-request popup appears on the host whenever pairing mode is on and a phone requests pairing, even if the Pairing Mode window is closed or minimized. For **Owner device - PC output** requests, enable **Allow Owner (PC output) requests** on the host (tray **Pairing Mode** submenu or the Pairing Mode window), otherwise the phone gets `pair_role_not_allowed` and should choose Guest or retry after you enable it; the desktop **Connect to Host** dialog adds that hint to the host error. If many requests are pending the phone gets `pair_busy`; wait a few seconds. Compare the matching code on both screens, and make sure the phone taps **Codes match** before the host clicks **Allow** (Allow is only enabled after that). If you changed the host identity or restored a different identity file, use **Disconnect from Host** on each client and re-pair. The hidden legacy PIN fallback is only for headless setups and is refused once the session has been claimed by the matching-code flow.

## License

This project is licensed under the **Polyform NonCommercial License 1.0.0**. See [LICENSE](LICENSE) for details.

Third-party models have their own licenses; check each model page before use.
