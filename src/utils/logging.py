"""Logging configuration for SpeechRecognitionSystem."""

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path


class ThirdPartyNoiseFilter(logging.Filter):
    """Drop chatty INFO/DEBUG records from third-party libraries.

    NeMo logs "Initializing Lhotse CutSet from a single NeMo manifest"
    about once per second while a recording is transcribed, which filled
    the log with thousands of lines per file and made the real events
    hard to find.  Warnings and errors are always kept -- that is the
    part worth reading.
    """

    NOISY_LOGGERS = (
        "root",          # NeMo logs through the root logger
        "nemo",
        "nv_",
        "lhotse",
        "numexpr",
        "numba",
        "torch",
        "urllib3",
        "filelock",
        "matplotlib",
        "PIL",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        name = record.name or ""
        return not any(name.startswith(noisy) for noisy in self.NOISY_LOGGERS)


def get_log_dir() -> Path:
    import os

    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    log_dir = base / "speechrecognition" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def setup_logging(level: str = "INFO") -> None:
    log_level = getattr(logging, level.upper(), logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(name)-25s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    noise_filter = ThirdPartyNoiseFilter()

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(log_level)
    console_handler.setFormatter(formatter)
    console_handler.addFilter(noise_filter)
    root_logger.addHandler(console_handler)

    log_dir = get_log_dir()
    file_handler = RotatingFileHandler(
        log_dir / "speechrecognition.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(log_level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(noise_filter)
    root_logger.addHandler(file_handler)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
