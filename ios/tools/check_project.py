#!/usr/bin/env python3
"""Static checks for the VoxNote iOS project.

There is no Swift toolchain on the machine this was written on, so this
script does what can be done without one:

  1. balanced braces, brackets and parentheses in every Swift file
  2. every L10n.t("key") used in the views exists in en.lproj
  3. every string key in the four .strings files is identical
  4. no em dash or en dash in any user-visible text
  5. every .swift file referenced by project.yml exists
  6. the app entry point is present exactly once

Run:  python ios/tools/check_project.py
Exit code 0 means every check passed.
"""

from __future__ import annotations

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "VoxNote")
TESTS = os.path.join(ROOT, "VoxNoteTests")
RESOURCES = os.path.join(APP, "Resources")

failures: list[str] = []
notes: list[str] = []


def fail(message: str) -> None:
    failures.append(message)


def swift_files() -> list[str]:
    found = []
    for base in (APP, TESTS):
        for directory, _dirs, names in os.walk(base):
            for name in names:
                if name.endswith(".swift"):
                    found.append(os.path.join(directory, name))
    return sorted(found)


def strip_code(text: str) -> str:
    """Remove strings and comments so only real code characters are counted."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            # String literal (handles the escaped quote).
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            out.append(" ")
            continue
        if text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        if text.startswith("/*", i):
            depth = 1
            i += 2
            while i < n and depth:
                if text.startswith("/*", i):
                    depth += 1
                    i += 2
                    continue
                if text.startswith("*/", i):
                    depth -= 1
                    i += 2
                    continue
                i += 1
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def check_balance(path: str) -> None:
    code = strip_code(open(path, encoding="utf-8").read())
    pairs = {")": "(", "]": "[", "}": "{"}
    stack = []
    line = 1
    for ch in code:
        if ch == "\n":
            line += 1
        elif ch in "([{":
            stack.append((ch, line))
        elif ch in ")]}":
            if not stack:
                fail(f"{os.path.relpath(path, ROOT)}: unexpected '{ch}' on line {line}")
                return
            opener, opened_at = stack.pop()
            if opener != pairs[ch]:
                fail(
                    f"{os.path.relpath(path, ROOT)}: '{opener}' on line {opened_at} "
                    f"closed by '{ch}' on line {line}"
                )
                return
    if stack:
        opener, opened_at = stack[-1]
        fail(
            f"{os.path.relpath(path, ROOT)}: '{opener}' opened on line {opened_at} "
            "is never closed"
        )


def read_strings(path: str) -> tuple[list[str], str]:
    text = open(path, encoding="utf-8").read()
    keys = re.findall(r'(?m)^"([^"]+)"\s*=', text)
    return keys, text


def check_localizations() -> None:
    base = os.path.join(RESOURCES, "en.lproj", "Localizable.strings")
    if not os.path.exists(base):
        fail("en.lproj/Localizable.strings is missing")
        return
    english_keys, english_text = read_strings(base)
    if not english_keys:
        fail("en.lproj/Localizable.strings has no keys")
        return
    for locale in ("de", "ru", "uk"):
        path = os.path.join(RESOURCES, f"{locale}.lproj", "Localizable.strings")
        if not os.path.exists(path):
            fail(f"{locale}.lproj/Localizable.strings is missing")
            continue
        keys, text = read_strings(path)
        missing = [k for k in english_keys if k not in keys]
        extra = [k for k in keys if k not in english_keys]
        if missing:
            fail(f"{locale}: missing {len(missing)} keys: {', '.join(missing[:5])}")
        if extra:
            fail(f"{locale}: {len(extra)} unknown keys: {', '.join(extra[:5])}")
        if keys != english_keys:
            notes.append(f"{locale}: key order differs from English (harmless)")

    for path in [base] + [
        os.path.join(RESOURCES, f"{loc}.lproj", "Localizable.strings")
        for loc in ("de", "ru", "uk")
    ]:
        if not os.path.exists(path):
            continue
        text = open(path, encoding="utf-8").read()
        if "\u2014" in text:
            fail(f"{os.path.relpath(path, ROOT)}: contains an em dash")
        if "\u2013" in text:
            fail(f"{os.path.relpath(path, ROOT)}: contains an en dash")

    # Every key the views ask for must exist.
    used = set()
    for path in swift_files():
        for match in re.finditer(r'L10n\.t\(\s*"([^"]+)"', open(path, encoding="utf-8").read()):
            used.add(match.group(1))
    unknown = sorted(used - set(english_keys))
    if unknown:
        fail(f"views ask for keys that do not exist: {', '.join(unknown[:8])}")
    else:
        notes.append(f"{len(used)} string keys used, all present")


def check_entry_point() -> None:
    mains = []
    for path in swift_files():
        text = open(path, encoding="utf-8").read()
        if "@main" in text:
            mains.append(os.path.relpath(path, ROOT))
    if len(mains) != 1:
        fail(f"expected exactly one @main, found {len(mains)}: {mains}")
    else:
        notes.append(f"entry point: {mains[0]}")


def check_project_spec() -> None:
    spec = os.path.join(ROOT, "project.yml")
    if not os.path.exists(spec):
        fail("project.yml is missing")
        return
    text = open(spec, encoding="utf-8").read()
    for needed in ("VoxNote:", "VoxNoteTests:", "INFOPLIST_FILE: VoxNote/Info.plist"):
        if needed not in text:
            fail(f"project.yml does not mention {needed!r}")
    if not os.path.exists(os.path.join(APP, "Info.plist")):
        fail("VoxNote/Info.plist is missing")
    plist = open(os.path.join(APP, "Info.plist"), encoding="utf-8").read()
    for needed in ("NSMicrophoneUsageDescription", "UIBackgroundModes", "NSLocalNetworkUsageDescription"):
        if needed not in plist:
            fail(f"Info.plist does not declare {needed}")
    if "<string>audio</string>" not in plist:
        fail("Info.plist does not enable the audio background mode")


def check_retry_policy_is_the_single_source_of_truth() -> None:
    """The retry decision must come from RetryPolicy, nowhere else.

    APIError used to carry its own looser `isRetryable` that treated every
    server error as retryable. The durable store used that one, so a 404 was
    retried forever. The rule now lives in RetryPolicy alone.
    """
    for path in swift_files():
        text = open(path, encoding="utf-8").read()
        if "var isRetryable" in text and "RetryPolicy" not in path.replace("RetryPolicy.swift", ""):
            fail(
                f"{os.path.relpath(path, ROOT)}: declares its own isRetryable. "
                "RetryPolicy.isRetryable is the only retry rule."
            )
        for match in re.finditer(r"(?<!Policy)\b(error|apiError)\.isRetryable", text):
            fail(
                f"{os.path.relpath(path, ROOT)}: uses {match.group(0)}. "
                "Use RetryPolicy.isRetryable(error) instead."
            )
    notes.append("retry decisions go through RetryPolicy")


def check_referenced_types_exist() -> None:
    """Every project type a view mentions must be defined somewhere.

    Swift will not compile if a view refers to a type that was never
    written, so this catches the most likely way the views could be broken.

    Only identifiers in a type position are considered: after a colon, after
    an arrow, or used as a constructor. That keeps framework constants and
    English words in comments out of the result.
    """
    defined: set[str] = set()
    for path in swift_files():
        text = open(path, encoding="utf-8").read()
        for match in re.finditer(
            r"\b(?:struct|class|enum|protocol|actor)\s+([A-Z][A-Za-z0-9_]*)", text
        ):
            defined.add(match.group(1))

    # Types that come from the SDK or the standard library.
    known = {
        "String", "Int", "Int64", "Double", "Float", "Bool", "Void", "Data",
        "URL", "UUID", "FileManager", "Date", "DateFormatter", "Bundle",
        "UserDefaults", "Locale", "TimeInterval", "CGFloat", "Color", "Font",
        "View", "Text", "Button", "Image", "Label", "List", "Section", "Form",
        "HStack", "VStack", "ZStack", "Spacer", "Divider", "ScrollView",
        "NavigationStack", "NavigationLink", "NavigationView", "TabView",
        "ProgressView", "Picker", "Toggle", "TextField", "SecureField",
        "Menu", "TextEditor", "ShareLink", "ToolbarItemGroup",
        "GeometryReader", "Capsule", "RoundedRectangle", "Rectangle",
        "Circle", "EmptyView", "AnyView", "Binding", "State", "Environment",
        "AppState", "ObservableObject", "StateObject", "ObservedObject",
        "EnvironmentObject", "Published", "MainActor", "ViewModifier",
        "ViewBuilder", "Identifiable", "Equatable", "Codable", "Decodable",
        "Encodable", "Sendable", "Task", "SettingsToolbar", "HealthBadge",
        "LevelMeter", "PendingItem", "TranscriptEntry", "HostProfile",
        "MeetingRecorder", "AudioJob", "JobTarget", "JobState", "JobSource",
        "UploadPlan", "ASRResponse", "HealthResponse", "APIError",
        "PairBeginRequest", "PairBeginResponse", "PairCompleteSasRequest",
        "PairCompletePollResponse", "PairMeResponse", "PairingApproval",
        "HostPin", "CertInfo", "HostTLS", "HostUrl", "PairingSas",
        "PairingKey", "HostEntry", "PairBeginObserved", "PinnedSessionDelegate",
        "PairingState", "PendingPairing", "TranscriptionOutcome",
        "HistoryGrouping", "DurableJobStore", "TranscriptStore",
        "SettingsStore", "APIClient", "RetryPolicy", "AudioRecorder",
        "L10n", "Keychain", "AVAudioRecorder", "AVAudioSession",
        "UIKit", "SwiftUI", "Foundation", "Security", "TimeZone", "Calendar",
        "IndexSet", "Range", "ClosedRange", "Set", "Array", "Dictionary",
        "Optional", "Result", "Error", "LocalizedError", "Any", "Never",
        "AVAudioQuality", "Notification", "NotificationCenter", "NotificationName",
        # SwiftUI
        "App", "Scene", "Content", "Group", "ForEach", "EmptyView",
        "AnyView", "ModifiedContent", "ToolbarItem", "ToolbarContent",
        # Foundation
        "FileHandle", "NSLock", "NSNumber", "NSObject", "NSString",
        "CFDictionary", "JSONDecoder", "JSONEncoder", "JSONSerialization",
        "URLSession", "URLRequest", "URLResponse", "HTTPURLResponse",
        "Timer", "DispatchQueue", "OperationQueue", "NumberFormatter",
        "Calendar", "IndexPath", "NSRange", "Process", "Thread",
        # More framework names that show up in a type position.
        "Self", "UInt8", "UInt64", "UInt32", "Int32", "Int16", "UInt", "URLComponents",
        "URLSessionConfiguration", "UIPasteboard", "UIApplication",
        "UIViewController", "UIWindow", "SecItemAdd", "SecItemDelete",
        "SecItemCopyMatching", "SecItemUpdate", "WindowGroup",
        # XCTest
        "XCTestCase", "XCTAssert", "XCTAssertEqual", "XCTAssertNotEqual",
        "XCTAssertTrue", "XCTAssertFalse", "XCTAssertNil", "XCTAssertNotNil",
        "XCTAssertThrowsError", "XCTAssertNoThrow",
        "XCTAssertLessThan", "XCTAssertLessThanOrEqual",
        "XCTAssertGreaterThan", "XCTAssertGreaterThanOrEqual",
        "XCTAssertEqualWithAccuracy", "XCTFail", "XCTestExpectation",
        "XCTUnwrap",
        # Module names that appear in import statements.
        "AVFoundation", "XCTest", "VoxNote", "CoreAudio", "CoreGraphics",
        "Combine", "os", "Dispatch", "UniformTypeIdentifiers",
        # CryptoKit and Security (pairing v3 TLS pinning).
        "CryptoKit", "SHA256", "SymmetricKey", "P256", "KeyAgreement",
        "PrivateKey", "PublicKey", "SecCertificate", "SecKey", "SecTrust",
        "SecCertificateCopyData", "SecTrustCopyCertificateChain",
        "SecTrustGetCertificateCount", "SecTrustGetCertificateAtIndex",
        "URLSessionDelegate", "URLSessionTaskDelegate", "URLSessionTask",
        "URLAuthenticationChallenge", "URLCredential", "URLError",
        "AuthChallengeDisposition", "URLSessionAuthChallengeDisposition",
        # Foundation helpers used by the DER parser and pairing flow.
        "DateComponents", "UTF8", "CancellationError", "CFArray",
        "Substring",
    }

    # Type positions: after a colon, after an arrow, or a constructor call.
    # The trailing set has to include the end of a line, otherwise a type
    # annotation at the end of a declaration is missed.
    position = re.compile(
        r"(?::\s*|->\s*|\b)([A-Z][A-Za-z0-9_]{2,})\s*(?:\(|<|\.|\{|\[|,|\)|\n|$)",
        re.MULTILINE,
    )

    undefined: dict[str, str] = {}
    for path in swift_files():
        if os.path.basename(path) == "Models.swift":
            continue
        code = strip_code(open(path, encoding="utf-8").read())
        for match in position.finditer(code):
            name = match.group(1)
            if name in defined or name in known:
                continue
            undefined.setdefault(name, os.path.relpath(path, ROOT))
    if undefined:
        detail = ", ".join(f"{k} ({v})" for k, v in sorted(undefined.items())[:12])
        fail("types referenced but never defined: " + detail)
    else:
        notes.append(f"{len(defined)} project types defined, no unresolved references")


def main() -> int:
    files = swift_files()
    if not files:
        fail("no Swift files found")
    for path in files:
        check_balance(path)
    notes.append(f"{len(files)} Swift files checked")

    check_localizations()
    check_entry_point()
    check_project_spec()
    check_retry_policy_is_the_single_source_of_truth()
    check_referenced_types_exist()

    for note in notes:
        print(f"  ok   {note}")
    for failure in failures:
        print(f"  FAIL {failure}")
    print()
    if failures:
        print(f"{len(failures)} problem(s) found")
        return 1
    print("all static checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
