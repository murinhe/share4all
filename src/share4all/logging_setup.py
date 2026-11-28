"""Structured logging setup for Share4All."""

from __future__ import annotations

import logging
import sys


def configure_logging(level: str = "INFO") -> None:
    """Configure root and Telethon loggers with clean, readable timestamps."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )

    # Keep Telethon's internal chatter quiet unless debugging explicitly.
    telethon_level = logging.INFO if numeric_level == logging.DEBUG else logging.WARNING
    logging.getLogger("telethon").setLevel(telethon_level)
