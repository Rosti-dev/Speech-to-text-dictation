# iOS port backlog (Android is the reference)

Decision (2026-12-28): nobody is using the iOS app yet and it has never been
compiled (no macOS/Xcode build so far). We therefore **stop porting every
Android change to iOS immediately**. Android ships first and is the reference
implementation; every Android release is documented in
`android_app/CHANGELOG.md`. When iOS development resumes (first Mac build),
work through this file top to bottom and tick items off.

Items already ported before the freeze: pairing v3 (pinned HTTPS, matching
code + host Allow, `/pair/me`), the iOS install guide, and the filler
settings wording (Android vc8 wording applied to the four
`Localizable.strings` files).

## Pending Android changes to port to iOS

### Pairing (Android vc7; host pairing mode, commit 721e61d)

- [ ] Pairing screen: Guest / Owner choice; send `role` in `POST /pair/begin`
      (default `guest`); the host-granted `role` in the response is
      authoritative for the matching code.
- [ ] New error messages: `pair_mode_off` ("The PC is not in pairing mode. Turn
      on Pairing mode on the PC and try again."), `pair_role_not_allowed`
      (owner requests need "Allow Owner (PC output) requests" on the host),
      `pair_busy` (more than 4 pending requests).
- [ ] Copy: the phone initiates now; instructions describe enabling pairing
      mode on the PC first. "Cancelled or replaced" wording for
      `pair_cancelled`.

### Settings / wording (Android vc6, vc8)

- [ ] Filler description: list only äh, ähm, uh, uhm, hmm; say "um" (as in
      "um 8 Uhr") and "er" are never touched. Already applied to
      `Localizable.strings`; keep it when the Settings copy is rebuilt.
- [ ] Transcript cards: text area scrolls inside a capped height (Android
      vc6); check the SwiftUI equivalent does not clip long transcripts.

### Dictation recovery (Android vc11)

- [ ] Parked dictations retry automatically (fast `/health` probe while a
      recording is visible, short retry loop, `Retry-After` respected), the
      transcript is inserted into the same field if it is still open,
      otherwise saved to History with a "Dictation ready" notification, and a
      background job retries short recordings after the app/IME is gone.
- [ ] Diagnostics: log tailing must not use a list index into a capped ring
      buffer (Android vc11 switched to monotonic sequence numbers).

### Updater (Android vc3, vc5, vc7, vc8)

Android side-loads APKs and updates itself from GitHub Releases. iOS
distribution is App Store / TestFlight, so most of this is **not applicable**;
only the informational parts could port if the app ever reports its version:

- [ ] Not applicable: PackageInstaller silent update, `InstallGate`, update
      notifications, "Updated to version 1.0 (N)" notice.
- [ ] Optional: show the current version + host compatibility note in
      Settings (Android shows `1.0 (N)`).

### Host API client (Android vc2..vc8; mostly shared already)

- [ ] Verify the iOS client still matches the host contract after the host
      hardening pass (commit 591ac7d: pre-body auth, body/timeout caps,
      rate limits, docs off) and pairing-mode errors above. No client-side
      protocol change was made by the hardening itself.

### Explicitly Android-only (do not port; see ios/README.md section 7)

- Call recording, call notes, call audio retention, call diagnostics.
- Floating microphone bubble (overlay, drag-to-dismiss, half-hide,
  bubble <-> keyboard handoff, main-screen toggle, long-press shortcut).
- The custom VoxNote keyboard extension (iOS cannot do the same; see the
  share-extension / URL-scheme flow in ios/README.md).
- The "keep keyboard open while dictating" behaviour (Android IME
  `requestShowSelf` trick; no iOS equivalent).
- Android Auto drive dictation ("Dictate to Notes" media item; CarPlay has
  its own templates and no dictation category).

## When iOS development resumes

1. Build on a Mac with Xcode (README section 2) and fix the first compile
   errors; the source has never been compiled.
2. Work through the checkboxes above; mirror the Android behaviour and
   strings (EN/DE/RU/UK, no em/en dashes).
3. Record the iOS result in `ios/README.md` and note the time of the last
   parity check here.
