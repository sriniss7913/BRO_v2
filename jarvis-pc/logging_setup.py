"""Rotating file logging setup keeping Terminal 1 clean for live conversation."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


def setup_logging(
    log_file: str | Path,
    level: int = logging.INFO,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
) -> logging.Logger:
    """
    Configure rotating file logging to `log_file` and clear root console handlers
    so Terminal 1 remains uncluttered for live transcripts.
    """
    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.touch(exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level)

    # Clear existing handlers (especially console StreamHandlers)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    file_handler = RotatingFileHandler(
        filename=str(log_path),
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    # Route Python warnings and google_genai non-text part warnings into the log file
    logging.captureWarnings(True)
    for logger_name in ("google_genai", "google_genai.types", "google_genai.models", "py.warnings"):
        lg = logging.getLogger(logger_name)
        lg.handlers.clear()
        lg.propagate = True
        lg.setLevel(logging.INFO)

    return logging.getLogger("jarvis")
