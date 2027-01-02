# VoxNote for Android: changelog (by versionCode)

The app keeps `versionName = "1.0"` for every build; only `versionCode`
increases. The newest signed APK is always `dist\VoxNote-1.0.apk` (mirrored to
the user's network drive `S:\VoxNote-1.0.apk`); older builds stay in
`dist\archive\VoxNote-1.0-vc<N>.apk`.

iOS is intentionally not rebuilt for every Android change (see
`ios/PORT_BACKLOG.md`): Android is the reference implementation and the iOS
source catches up separately.

## 13 (2027-01-02)

- **"Editor changed" fix hardened**: the editor epoch alone cannot tell two
  logical fields apart inside one View (Compose and WebView reuse the same
  fieldId across restartInput). Delivery and recovered-text insertion now
  also compare the field's EditorInfo fingerprint (package, field,
  inputType, imeOptions, privateImeOptions) captured when the dictation
  started, and password / visible-password targets are never auto-filled; a
  mismatch goes to History as before ("Editor changed - ..."). Same-field
  restarts still insert, and the debug log records both fingerprints when a
  delivery is blocked.
- **Android Auto listing fixed**: the manifest now declares the
  `com.google.android.gms.car.application` metadata with
  `res/xml/automotive_app_desc.xml` (`<uses name="media"/>`), which Android
  Auto requires before it lists a sideloaded media app. The media session
  advertises play/pause/stop transport actions and handles steering-wheel
  and headset media buttons. Drive dictation now waits briefly for the
  stored host, refuses with "Pair VoxNote with the host first" when
  unpaired, checks the microphone permission, and needs while-in-use
  eligibility before recording (Android 14+ cannot start a microphone
  foreground service from the background): with Android Auto in front,
  enable VoxNote's floating microphone bubble or open VoxNote on the phone,
  otherwise the car shows "Open VoxNote or turn on the floating mic, then
  try again" and nothing is recorded. The car surface now stops a capture
  when the service is destroyed; parked jobs show "Saved - will retry".

## 12 (2027-01-02)

- **"Editor changed" false positive fixed**: keyboard delivery no longer
  compares the `InputConnection` object. Apps that restart input (Compose,
  WebView, React Native and others) hand the IME a new connection object for
  the same field, which made the old identity check drop the transcript into
  History with "Editor changed - transcript saved to History". A new editor
  epoch (package + field id, bumped only on a real field/app change,
  `onFinishInput`, or a non-restarting `onStartInput`) now decides;
  same-field restarts still insert, and delivery and recovered-text
  insertion always commit through the live `currentInputConnection`. The
  blocked-delivery status is localized and a debug log line records the
  epochs when a delivery is really blocked.
- **Android Auto (drive dictation)**: VoxNote registers an Android Auto
  media-browser service (`VoxNoteMediaService`) with one playable item,
  "Dictate to Notes", and a media session. Choose it in Android Auto's media
  sources (Android Auto developer setting "Unknown sources") to start
  recording; choose it again or press pause/stop to stop and transcribe. The
  transcript is saved as a note and never typed into a field; the car screen
  shows "Recording...", "Transcribing...", then "Saved to Notes: ..." (or
  "Host unreachable - will retry", which the pending queue retries in the
  background). Drive dictation takes the microphone foreground anchor like
  the other capture paths and refuses to start while another recording or
  call is active.
- Docs: README Android Auto section; iOS backlog marks drive dictation as
  Android-only.

## 11 (2026-12-31)

- **Automatic recovery of parked dictations**: a recording that could not be
  uploaded because the host was briefly unreachable is now retried
  automatically instead of waiting for a lost one-shot reconnect. While the
  keyboard is open the health probe stays at 3 s even after failures, the
  pipeline sweep worker retries every 2 s (1 s while the final upload still
  holds the queue lock) and respects saved `Retry-After` values. When the
  retry succeeds and the same field (same `InputConnection`, same session)
  is still open, the transcript is inserted into that field; otherwise it is
  saved to History and a "Dictation ready" notification shows the text (tap
  opens History). A debounced JobScheduler job retries short recordings in
  the background when neither the keyboard nor the app is live, so leaving
  the keyboard or the app no longer strands the audio.
- **Diagnostics log shipping fixed**: `LogShipper` tracked a list index into
  the 200-entry `DebugLog` ring buffer; once the buffer wrapped at 200
  entries it stopped shipping for the rest of the process, which is why no
  phone logs reached the host after Dec 30 16:29. Entries now carry a
  monotonic sequence number (the shipper follows the sequence, not the
  index), the unsent queue is capped at 1000, and an HTTP 429 waits for the
  host's `Retry-After`.
- **Update notifications name the build and install in one tap**: with the
  rolling `v1.0` release the tag never changes, so ready notifications and
  the Ready row now show the build label ("1.0 (11)") instead of "v1.0".
  The notification has an Install action that opens the app and starts the
  system installer confirmation, and Settings > Updates shows "Update
  available: build 11 (release v1.0)" and "Release v1.0, you are on
  1.0 (10)". On-open checks now run at most every 15 minutes (conditional
  ETag request; the daily job stays at 24 h), so a freshly replaced release
  asset is noticed the next time the app is opened.
- Docs: README and `ios/README.md` now describe the rolling `v1.0` release
  (not a pre-release) and the `VoxNote-1.0-vc<N>.apk` asset name; the stale
  local release script that would have moved the tag and marked the release
  prerelease is retired.

## 10 (2026-12-30)

- **Log shipping under pairing v3**: `POST /client/logs` now sends the
  host-issued paired device id (stored at pairing time) instead of a local
  token-hash id. Fixes the every-minute HTTP 400 retry loop and lets phone
  debug logs land on the host again. The host also files paired-device logs
  under the authenticated device id when an older client sends a local id.

## 9 (2026-12-29)

- **Call recording mute guard**: while an automatic call recording runs
  (Settings > Record calls), each poll reads
  `AudioManager.activeRecordingConfigurations`; if any active recording
  client is reported silenced for two consecutive polls (the call app lost
  its microphone, or our own capture is being silenced), the call recording
  is aborted and discarded immediately and a toast says "Call recording
  stopped: it would mute your call." The call is never muted by VoxNote.
- **"Last updated: <date>" line** under the Version row in Settings (from
  the OS package update time), alongside `1.0 (N)`.
- **Route-alias sanitizing**: host-advertised `/health` addresses used as
  pending-job route aliases are filtered to safe IPv4 unicast literals
  (loopback, link-local, unspecified, multicast, reserved and the
  172.16.0.0/12 virtual/Docker ranges are dropped), with unit tests.

## 8 (42f82d2, 2026-12-27)

Fixes from the vc6/vc7 audits plus the keyboard and bubble requests.

- **Keyboard stays open while a keyboard dictation is recording**: when the
  app merely hides the keyboard (tap outside / scroll), the keyboard asks the
  system to show itself again (3 throttled attempts) and the 1.2 s grace
  finalize is cancelled so the dictation continues. Never for the keyboard's
  own hide key, the meeting button, or when the app ends input (then the
  recording finalizes to History as before). No setting.
- **Long-press the main record button** toggles the floating mic (toast +
  haptic, permission walk when needed).
- **Bubble and keyboard mic share one dictation** (`DictationCoordinator`):
  tapping one while the other is recording stops that same recording instead
  of "another recording is already active". Meetings and calls still win.
- **Bubble can rest half-hidden** on the left or right screen edge; drag it
  back out, or to the bottom edge (red X) to turn it off.
- **Copies outside the app** (opt-in, Settings > "Copies outside the app"):
  transcripts, notes and call notes are mirrored as plain text into
  `Documents/VoxNote/{Transcripts,Notes,Calls}` through MediaStore (no
  permission needed). Edits update the same file, deletes remove it,
  "Copy everything now" re-syncs. Off by default; turning it off stops writes
  and leaves existing copies. `TranscriptEntry` gained an optional `source`
  used for the "Kind:" header line.
- **Filler settings wording**: the description no longer lists "um" among the
  removed fillers (the filter already protected bare "um" and "er"; only
  äh, ähm, uh, uhm, hmm are removed).
- Audit fixes (vc6/vc7):
  - Recording anchor: claims are only taken when a recording can actually
    start, released on busy/refused paths, never cleared for other callers,
    `promote()` failure drops only the triggering claim, anchor is retried
    when VoxNote becomes visible during a meeting/call, and the anchor no
    longer stays stuck after "another recording is already active".
  - Floating bubble: dictation no longer refuses to record when the
    accessibility service is off (falls back to History as documented);
    enable/disable write is non-cancellable and re-checked so a quick toggle
    cannot start the bubble with the preference off; pointer-up and rotation
    handling for the drag gesture; toast when a running recording is
    discarded on turn-off.
  - Updater: commit gate and foreground retry serialized (no gate release
    mid-commit); "committed" state persisted right after the gate; pending
    installer session abandoned and re-committed on foreground so the system
    confirm dialog is re-launched while visible (no more "waiting for your
    confirmation" dead end); retry leaves `awaiting_user` cleanly when the
    recorder is busy; 30 s backstop emits an aborted event instead of a stuck
    "Installing"; per-download APK filenames so a background download cannot
    overwrite a ready APK mid-install; daily check keeps looking for newer
    releases past a cancelled/blocked ready record; expired pending records
    get full cleanup; `NeedPermission` after restoring a ready record works;
    consistent "1.0 (N)" version label; "Updated to version 1.0 (N)" clears
    the stale "update available" line; `MY_PACKAGE_REPLACED` receiver uses
    `goAsync`; auto-check reschedule re-reads the stored setting.
  - Repo field: default comparison is case-insensitive; a custom repo is not
    overwritten when the field is focused before the first load.
  - Pairing copy describes the pairing-mode flow (phone initiates); the dead
    `pair_no_session` mapping and string were removed.
  - `isCaptureBusyForUpdate` counts the bubble only while it is actually
    recording, so an enabled idle bubble no longer blocks update installs.
  - Background-install hook fires only when the last activity stopped (not on
    rotation).

## 7 (48ac45a, 2026-12-27)

- **Pairing mode (host 721e61d)**: pairing screen has a Guest / Owner choice;
  `POST /pair/begin` sends `role`; the host-granted role is used for the
  matching code. New messages for `pair_mode_off`
  ("The PC is not in pairing mode..."), `pair_role_not_allowed`, `pair_busy`.
- **Updater v2**:
  - Always shows "Last checked: ..." and the last result; the found update
    and download survive app restarts ("Update <tag> is downloaded and
    verified" + Install now).
  - Crash-safe records (synchronous SharedPreferences + pure
    `UpdateStatePolicy`): pending install, ready APK (sha256 + versionCode +
    signer re-verified), blocked version after a cancelled system dialog,
    one-time "Updated to version 1.0 (N) / Previously 1.0 (M)" notice.
  - Silent self-update where Android allows it
    (`REQUEST_INSTALL_PACKAGES`, `UPDATE_PACKAGES_WITHOUT_USER_ACTION`,
    `SessionParams.USER_ACTION_NOT_REQUIRED` on API 31+,
    `setAppPackageName`/`setPackageSource` on API 33+); vc6 -> vc7 is the
    last update that shows the system dialog.
  - Background confirmation: if the system wants user action while VoxNote is
    not visible, a notification opens MainActivity (never the raw installer
    intent from background) and the install is re-committed while visible.
  - Install safety gate (`InstallGate`): atomic with `AudioRecorder.start`;
    blocks while any capture is active (app, IME, bubble, meeting including
    Finishing, call, recording anchor); auto-install only when VoxNote is in
    the background and nothing records; "Install now" disabled while
    recording; one-off wake job with backoff.
  - Daily JobScheduler check (24 h period, network constraint, persisted,
    23 h tolerance) + wake job + `MY_PACKAGE_REPLACED` receiver; auto-install
    switch is off by default (opt-in until the silent path has been seen
    working on a release); auto-check + background download + "Update ready"
    notification are on by default.

## 6 (3aa41ce, 2026-12-26)

- **Crash fix** `ForegroundServiceDidNotStartInTimeException`: the recording
  anchor service now answers every `startForegroundService()` with
  `startForeground()` first (minimal notification) before reconciling caller
  claims; a stop is a claim release and never calls `stopService`; the IME's
  `stopService` fallback was removed; on Android 14+ the meeting anchor is
  only requested when VoxNote is while-in-use eligible
  (`canStartMicForegroundNow`).
- Floating mic: main-screen switch (shared controller with Settings),
  drag down to the bottom edge (red X) to turn it off, accessibility check +
  better insertion (appends when the cursor is unknown, logs reason codes).
- Transcript cards scroll inside their capped box (file transcript and live
  transcript).
- Settings > Updates: repository field pre-filled with
  `Rosti-dev/Speech-to-text-dictation`; saving the default stores "default".

## 5 (8f4331e, 2026-12-26)

- Custom GitHub update source: "Repository" field (`owner/name` or URL,
  default `Rosti-dev/Speech-to-text-dictation`) and an optional token for
  private repos (stored encrypted, sent only to `api.github.com`, stripped on
  redirects; private assets via the API asset URL). "Open latest release on
  GitHub". Cache keyed by repo + authorized; 401/404/403 handling.

## 4 (8357654, 2026-12-25)

- Release APK signs with v1 + v2 + v3 schemes and uses legacy JNI packaging
  (`useLegacyPackaging = true`) for OEM installer compatibility; verified on a
  clean Android 14 emulator (fresh install and upgrades from vc1..vc3).

## 3 (cfd18dd, 2026-12-22)

- In-app update check from GitHub Releases: semver release selection, ETag
  cache, rate-limit backoff, SHA-256 / signer / versionCode verification,
  PackageInstaller hand-off, Settings > Updates.

## 2 (56cd91e, 2026-12-22)

- Pairing v3 (method 3): HTTPS-only with SPKI-pinned host certificate,
  matching code shown on both screens + "Codes match" on the phone + Allow on
  the host, `/pair/me` before persisting, legacy profiles discarded, `/health`
  host_id and 401 handling. Live compatibility test against the host
  (`LiveHostCompatTest`, opt-in via `VOXNOTE_LIVE_HOST`).

## 1 (6d8a0c6, 2026-12-17)

- First public VoxNote 1.0 Android release: dictation (app + custom VoxNote
  keyboard), meeting recorder, notes, history, call recording/notes,
  multi-select copy/share/export, excluded callers, PIN pairing (superseded
  by pairing v3 in vc2).
