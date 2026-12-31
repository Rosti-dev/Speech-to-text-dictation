# VoxNote for iOS

Native iOS client for the same self-hosted host the Android app talks to.

**Status: source complete, awaiting the first macOS/Xcode build (not yet built).**
This project was written on a Windows machine where no Swift toolchain
exists, so nothing here has been through `swiftc` yet. The iOS app is not
part of a published release yet; it will be added once the first build on a
Mac produces a signed IPA. Treat that first build as a review step, not a
formality. The
design, the protocol and the reliability rules are the same ones the Android
client already runs, and the Android implementation is the reference for
behaviour.

**iOS feature freeze (2026-12-28):** Android changes are no longer ported to
iOS one by one. Every Android release is listed in
[`android_app/CHANGELOG.md`](../android_app/CHANGELOG.md); iOS catches up
separately using the checklist in [`PORT_BACKLOG.md`](PORT_BACKLOG.md) when
the first Mac build happens.

---

## 1. What you get

| Feature | State |
| --- | --- |
| Pair with a host (HTTPS, matching code + host Allow, pairing v3) | implemented in source (needs Mac build) |
| Dictation, transcript copied to the clipboard | implemented |
| Destination choice: This phone / Host computer (gated by host remote-typing approval) / Notes | implemented |
| Parked recordings: send to Phone, Computer or Notes, per item or multi-select | implemented |
| Notes tab: local notes with optional headline, edit/delete/clear, voice notes and Markdown share/export | implemented |
| Pause other audio while recording (Settings toggle) | implemented |
| Meeting recorder, cut into segments, screen-off capable | implemented |
| Durable job queue with offline retry | implemented |
| History with meeting grouping | implemented |
| Named host profiles (add, switch, remove) | implemented |
| App language: English, Deutsch, Русский, Українська | implemented |
| Call recording, call notes, call audio and call diagnostics | **not possible on iOS**, see section 7 |
| Floating microphone bubble over other apps | **not available on iOS**, see section 7 |
| Custom keyboard extension | **not implemented**, see section 7 |

---

## 2. Build

Requirements: macOS with Xcode 15 or later, and
[XcodeGen](https://github.com/yonaskolb/XcodeGen) (`brew install xcodegen`).

`project.yml` is the source of truth for the project. The generated
`VoxNote.xcodeproj` is not committed, so there is nothing to merge by hand.

### First build, tests, archive and IPA export

1. Generate the Xcode project:

   ```bash
   cd ios
   xcodegen generate
   open VoxNote.xcodeproj
   ```

2. Pick your team under Signing & Capabilities for the **VoxNote** target
   (or set `DEVELOPMENT_TEAM` in `project.yml` / via an `xcodebuild`
   override). The simulator has no usable microphone, so it is only good for
   the screens; test audio features on a device.

3. Run the simulator tests:

   ```bash
   xcodebuild test -project VoxNote.xcodeproj -scheme VoxNote \
       -destination 'platform=iOS Simulator,name=iPhone 15'
   ```

4. Archive a device build:

   ```bash
   xcodebuild archive -project VoxNote.xcodeproj -scheme VoxNote \
       -destination 'generic/platform=iOS' \
       -archivePath build/VoxNote.xcarchive
   ```

5. Export the IPA. Either open the archive in Xcode Organizer
   (**Window > Organizer**, select the archive, **Distribute App**), or
   generate an `ExportOptions.plist` from Organizer
   (**Distribute App > Custom > Export**) and use the command line:

   ```bash
   xcodebuild -exportArchive -archivePath build/VoxNote.xcarchive \
       -exportPath build/ipa -exportOptionsPlist ExportOptions.plist
   ```

Until the archive and export steps above have run on a Mac and produced a
signed IPA, the iOS client stays out of the published release (the rolling
`v1.0` release carries the Android APK).

### Static checks

No Swift toolchain exists on the machine this was written on, so there is a
checker that catches the mistakes that do not need a compiler:

```bash
python ios/tools/check_project.py
```

It verifies balanced braces in every Swift file, that every `L10n.t("key")`
used by a view exists in the English strings, that the four `.strings` files
have identical key sets, that no em or en dash slipped into user-visible text,
that exactly one `@main` exists, that the retry decision comes from
`RetryPolicy` and nowhere else, and that every type a view names is actually
defined somewhere. It also checks that `project.yml` and `Info.plist` declare
what the app needs (microphone, local network, background audio).

It is not a compiler. It will not catch a type error in an expression, and it
does not check member names. It also does not validate the asset catalog
(`Assets.xcassets`, including the app icon); Xcode validates that during the
first build. Treat it as a smoke test, not as a substitute for `xcodebuild`.

---

## 3. Installing on an iPhone (process)

An unsigned IPA cannot be installed like an Android APK. iOS only installs
apps that are signed by Apple for the specific device (or distributed
through TestFlight/App Store review), so a Mac with Xcode is required at least
once to build and sign the app.

Steps on macOS:

1. Install Xcode 15 or later and XcodeGen: `brew install xcodegen`.
2. In `ios/`, generate the project: `xcodegen generate`, then
   `open VoxNote.xcodeproj`.
3. Select the **VoxNote** target, open Signing & Capabilities and pick your
   Team (a free Apple ID personal team or a paid developer team). Change the
   bundle identifier if the default `com.voxnote.app` is taken by your team.
4. Connect the iPhone, select it as the run destination and press Run. On a
   first install with a free account, enable **Developer Mode** on the phone
   (Settings > Privacy & Security > Developer Mode, iOS 16+) and trust the
   developer certificate (Settings > General > VPN & Device Management).
5. To produce an IPA for another install method, archive the app
   (Product > Archive or `xcodebuild archive` as in section 2) and use
   Organizer > Distribute App or `xcodebuild -exportArchive` to export it.

Distribution options:

- **Free Apple ID personal team:** install directly from Xcode or re-sign an
  exported IPA. The signature expires after 7 days, so the app must be
  reinstalled weekly; Developer Mode and the developer trust step are
  required.
- **Paid Apple Developer Program ($99/year):** Ad Hoc distribution (register
  each device's UDID, installs last 1 year), TestFlight (90-day builds,
  invite testers; external beta testers need a short Apple beta review), or
  App Store submission and review.
- **Third-party sideloading tools (AltStore, Sideloadly, and similar):**
  these still need an IPA that was built and signed on a Mac first; they
  only re-sign it with an Apple ID on the user's computer. A free Apple ID
  still expires after 7 days, a paid one lasts 1 year.

Networking and pairing: the iPhone must be able to reach the host on the LAN
or a VPN such as Tailscale, and the host operator pairs each device from the
tray with **Pair New Device...** (pick Guest or Owner, start, compare the
matching code on both screens, tap **Codes match** on the phone, click
**Allow** on the host). There is no PIN entry on the phone.

---

## 4. The host contract

Base URL `https://<host>:9000` (pairing v3: HTTPS only, never plain HTTP).
The host keeps a persistent self-signed ECDSA P-256 certificate; the client
pins it by the lowercase hex SHA-256 of its DER SubjectPublicKeyInfo
(`host_id`, 64 chars, also returned as `spki_sha256` by `/pair/me`) and
enforces its validity window. A changed or expired certificate fails closed
with a forget-and-re-pair error. Every call except `/pair/begin` and the
`/pair/complete` poll carries `Authorization: Bearer <token>`.

| Route | Purpose |
| --- | --- |
| `GET /health` | `{status, model, model_loaded, model_ready, addresses[], queue{...}, host_id, remote_output_allowed}`. Send the device bearer to get this device's answer; no bearer returns `remote_output_allowed: false`, an invalid or revoked bearer returns 401. `host_id` must match the pinned identity. |
| `POST /pair/begin` | `{device_name, platform: "ios", phone_nonce, phone_eph_pub}` -> `{session_id, claim_token, role, host_id, host_nonce, host_eph_pub}`. Bootstrap TLS accepts the self-signed certificate once while recording it; no credentials are sent. The matching code is derived locally from the observed certificate, never trusted from the server. |
| `POST /pair/complete` | SAS mode: `{session_id, claim_token}` polled once per second -> `{status: "pending"}` or `{status: "approved", device_id, token, name, role, host_id}` after the host operator clicks Allow. |
| `GET /pair/me` | Confirms the new device and returns `{device_id, name, role, scopes, host_id, spki_sha256, remote_output_allowed}`. Called before anything is saved; if it fails, the token and pin are not persisted. |
| `POST /asr` | multipart `file` -> `{text, language, model, duration, processing_time, duplicate}` |

Pairing v3 (matching code + host Allow): both sides compute the 12-character
code `XXXX-XXXX-XXXX` from the session id, role, nonces, ephemeral P-256 SPKI
keys and the host certificate SPKI. The phone user taps **Codes match**, then
the host operator clicks **Allow**. Roles are `guest` (transcribe only) and
`owner` (transcribe plus remote host output by default). The iOS client has
no PIN field and no QR scanner; legacy profiles from the old HTTP/PIN era
(no pinned certificate or an `http://` host) are discarded on upgrade.

Headers on `/asr`:

- `X-SpeechRecognitionSystem-Request-Id` - the idempotency key. Reuse it on
  every retry of the same audio, otherwise the host transcribes twice.
- `X-SpeechRecognitionSystem-Output-Destination: host` - paste on the PC.
- `X-SpeechRecognitionSystem-Text-Filters: on` - server-side filler cleanup.

No `language` field is sent. The host auto-detects, and a fixed code would
mislead when the user switches language mid-session.

The host is owned by another session. Do not edit `src/` in the repository
root from here.

---

## 5. How the parts fit together

```
App/AppState.swift        the single observable state the screens read
App/VoxNoteApp.swift      entry point
Core/APIClient.swift      every network call, HTTPS pinning, timeout profiles
Core/HostTLS.swift        DER/X.509 pinning, SAS code, host URL parsing
Core/DurableJobStore.swift    audio + sidecar queue, retries, upload lock
Core/TranscriptStore.swift    history JSONL + dedupe receipts
Core/NotesStore.swift         local notes JSONL + Markdown export
Core/SettingsStore.swift      host profiles, pinned certificates, Keychain tokens
Core/RetryPolicy.swift        backoff and Retry-After handling
Core/L10n.swift               runtime language switching
Audio/AudioRecorder.swift     AVAudioRecorder wrapper, mono 16 kHz AAC
Audio/MeetingRecorder.swift   segmented meeting capture
Models/Models.swift           wire, job and note models
UI/                           the SwiftUI screens (Dictation, Meeting, Notes, History, Settings)
```

The rules that make it reliable, and that the Android client also follows:

1. **One durable job per recording.** The request id is generated *before*
   recording starts and is sent on every attempt. That is what makes a retry
   safe: the host recognises the duplicate and returns the first result.
2. **A meeting is cut into segments** (1 to 30 minutes, default 5). Each
   segment is its own job and is uploaded independently. A failure costs one
   segment, not the meeting.
3. **Capture never waits for the host.** If the host is away, the audio is
   parked and retried later. Recording is never blocked by health.
4. **The route is frozen per job.** A job remembers its host and its pairing
   identity. It is never uploaded to a different host.
5. **An empty transcript is a confirmed "no speech"**, not a failure. The job
   completes and is never retried.
6. **Sidecars are written atomically.** A crash leaves either the old file or
   the new one, never a half written job.

---

## 6. What is different from Android, and why

| Topic | Android | iOS | Why |
| --- | --- | --- | --- |
| Pairing | pairing v3: HTTPS, pinned host certificate, matching code + host Allow | same pairing v3 flow, no PIN UI | same host contract |
| Container | OGG/Opus | m4a/AAC | AVFoundation cannot write OGG. The host decodes by content and already accepts m4a. |
| Timeout choice | by `source` | by `source` | same rule |
| Foreground anchor | microphone foreground service | `audio` background mode + active `AVAudioSession` | iOS has no foreground service |
| Token storage | EncryptedSharedPreferences | Keychain | iOS equivalent |
| Language switch | `LocaleManager` or context wrap | custom bundle lookup (`L10n`) | lets the language change without a restart |
| Durable store | JSON sidecars in `filesDir` | JSON sidecars in Application Support | same shape |
| Remote typing gate | `/health` per-device `remote_output_allowed` | same `/health` field with the device bearer; remembered grant while offline | same host contract |
| Pause media while recording | transient audio focus | `AVAudioSession` interrupt vs `.mixWithOthers` | iOS session model |
| Notes | JSONL in `filesDir`, Markdown export to Downloads | JSONL in Application Support, Markdown ShareLink export | platform sharing differs |

---

## 7. Deliberately not implemented

### Legacy PIN pairing

The iOS client has no PIN entry field and no hidden PIN fallback. Pairing v3
(matching code + host Allow over pinned HTTPS) is the only pairing flow here;
the host's hidden PIN fallback exists only for headless setups.

### Call recording and call notes

iOS gives no public API for third-party native-call audio. There is no
workaround that a shipping app may use. Do not attempt it, and do not show a
recording that only captures the microphone side and could be mistaken for a
full call recording. The Android call recording, call notes (Calls tab),
call audio retention and call diagnostics features are therefore Android-only.

### Floating microphone bubble

iOS does not allow an app to draw a draggable control over other apps. The
Android floating microphone bubble has no equivalent here; use the share
extension / app switch flow instead.

### The custom keyboard extension

A keyboard extension can record only with Full Access, and recording from an
extension is unreliable across iOS versions. The recommended design:

1. The keyboard shows a microphone button.
2. It opens the containing app with a custom URL scheme.
3. The app records, transcribes and puts the text on the pasteboard.
4. The user pastes.

That is one extra app switch, but it is dependable. Before building it, run
the spike in section 8 and only skip the app switch if the extension can
record reliably on the oldest iOS version you support.

Note that iOS keyboards cannot switch to another keyboard programmatically,
so the Android "switch keyboard" button has no iOS equivalent; show the globe
hint instead.

### Speaker labels

Speaker diarization is a host-side feature (sherpa-onnx, CPU only, about 44 MB
on disk, no Hugging Face token). Until the host returns segments, the iOS
client shows one flat transcript.

---

## 8. The spike to run first

Before building anything else, on a real device:

1. Start a meeting recording, lock the screen, wait two minutes, unlock.
   Does it still record? (Expect: yes, while the app is not terminated.)
2. Put the phone in airplane mode mid-recording, stop it. Does the audio
   stay on the phone and get sent later?
3. Make a phone call while recording. Does the app survive the audio session
   interruption and keep recording afterwards?

If (1) fails, the background audio mode is not configured and everything
else is blocked on it.

---

## 9. Working agreements

- Keep the iOS project in `ios/`. Never mix it with `android_app/`.
- The host API lives in `src/` at the repository root; keep changes to the
  iOS client scoped to `ios/`.
- Test on a real device early. The simulator is not a microphone.
