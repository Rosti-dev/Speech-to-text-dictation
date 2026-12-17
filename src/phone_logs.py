"""CLI helper to inspect phone-client logs shipped to the host.

The Android client POSTs debug logs and transcription-quality reports to
``POST /client/logs`` on the host. Those land under
``logs/phone_clients/<device_id>.jsonl`` (and ``<device_id>.quality.jsonl``
for the per-transcription quality metrics). This module prints them grouped
by device so a developer can run, from the project root::

    python -m src.phone_logs

and see every phone's recent activity without grepping raw jsonl files.

Run ``python -m src.phone_logs --help`` for options.
"""

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
LOGS_DIR = PROJECT_ROOT / "logs" / "phone_clients"


def _fmt_ts(ts: str) -> str:
    """Render an ISO-ish timestamp compactly; fall back to raw value."""
    if not ts:
        return "?"
    # ts looks like "2026-07-17T10:23:45.123Z"; show the date + time.
    return ts.replace("T", " ").replace("Z", "")


def _print_device(device_id: str, log_path: Path, quality_path: Path | None,
                  limit: int, show_quality: bool) -> int:
    """Print one device's logs. Returns the number of log lines shown."""
    print("=" * 78)
    print(f"DEVICE: {device_id}")
    print("=" * 78)

    if not log_path.exists():
        print("  (no debug logs)")
    else:
        print(f"  -- debug log ({log_path.name}) --")
        lines = log_path.read_text(encoding="utf-8").splitlines()
        if limit > 0:
            lines = lines[-limit:]
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                print(f"  ? {line}")
                continue
            detail = rec.get("detail")
            detail_str = f" :: {detail}" if detail else ""
            print(
                f"  [{_fmt_ts(rec.get('ts', ''))}] "
                f"{rec.get('level', '?'):>6} "
                f"{rec.get('message', '')}{detail_str}"
            )

    if show_quality and quality_path is not None and quality_path.exists():
        print(f"  -- quality reports ({quality_path.name}) --")
        qlines = quality_path.read_text(encoding="utf-8").splitlines()
        if limit > 0:
            qlines = qlines[-limit:]
        for line in qlines:
            try:
                rec = json.loads(line)
            except ValueError:
                print(f"  ? {line}")
                continue
            print(
                f"  [{_fmt_ts(rec.get('ts', ''))}] "
                f"chunk#{rec.get('chunk_index', 0)} "
                f"lang={rec.get('language', 'auto')} "
                f"audio={rec.get('audio_ms', 0)}ms "
                f"asr={rec.get('transcribe_ms', 0)}ms "
                f"len={rec.get('text_length', 0)} "
                f"model={rec.get('model', '?')} "
                f"\"{rec.get('text_preview', '')}\""
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Print phone-client logs shipped to the host.",
    )
    parser.add_argument(
        "--logs-dir",
        type=Path,
        default=LOGS_DIR,
        help=f"Directory of jsonl logs (default: {LOGS_DIR})",
    )
    parser.add_argument(
        "-n", "--limit",
        type=int,
        default=50,
        help="Max lines per device (0 = all). Default 50.",
    )
    parser.add_argument(
        "--no-quality",
        action="store_true",
        help="Do not print the quality-report files.",
    )
    parser.add_argument(
        "--device",
        type=str,
        default=None,
        help="Only show logs for this device_id (filename stem).",
    )
    args = parser.parse_args(argv)

    logs_dir: Path = args.logs_dir
    if not logs_dir.exists():
        print(f"No phone logs found at {logs_dir}", file=sys.stderr)
        return 1

    # Collect device ids from the .jsonl files (stems).
    devices: dict[str, dict[str, Path]] = {}
    for path in logs_dir.glob("*.jsonl"):
        stem = path.stem
        # quality file is "<id>.quality"
        if stem.endswith(".quality"):
            dev = stem[: -len(".quality")]
            devices.setdefault(dev, {})["quality"] = path
        else:
            devices.setdefault(stem, {})["log"] = path

    if args.device is not None:
        devices = {k: v for k, v in devices.items() if k == args.device}

    if not devices:
        print("No phone logs found.", file=sys.stderr)
        return 1

    for dev in sorted(devices.keys()):
        entry = devices[dev]
        _print_device(
            dev,
            entry.get("log", logs_dir / f"{dev}.jsonl"),
            entry.get("quality"),
            args.limit,
            not args.no_quality,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
