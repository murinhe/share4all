"""Pure link detection for Telegram messages and media albums.

Inspects native Telegram entities (`MessageEntityUrl`, `MessageEntityTextUrl`),
web page previews (`MessageMediaWebPage`), inline URL buttons
(`KeyboardButtonUrl`), and applies a linear-time fallback URL regex.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from telethon.tl import types

# Linear-time (ReDoS-safe) fallback patterns for messages where Telegram
# entities are absent or stripped.
_URL_FALLBACK_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"https?://[^\s<>()\[\]\"']+"
    r"|\b(?:t\.me|telegram\.me|telegram\.dog)/[A-Za-z0-9_+/?=&.%-]+"
    r"|\bwww\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:[/?#][^\s<>()\"']*)?"
    r")"
)


def _has_url_entity(message: Any) -> bool:
    entities = getattr(message, "entities", None)
    if not entities:
        return False
    for entity in entities:
        if isinstance(entity, types.MessageEntityUrl):
            return True
        if isinstance(entity, types.MessageEntityTextUrl) and bool(
            getattr(entity, "url", "").strip()
        ):
            return True
    return False


def _has_webpage_preview(message: Any) -> bool:
    # Telethon exposes `message.web_page` for active WebPage previews, while
    # raw TL messages expose `media=MessageMediaWebPage(webpage=WebPage(...))`.
    web_page = getattr(message, "web_page", None)
    if isinstance(web_page, types.WebPage):
        return True
    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaWebPage):
        return isinstance(getattr(media, "webpage", None), types.WebPage)
    return False


def _button_has_url(button: Any) -> bool:
    """Support both Telethon >=1.46 typed inline buttons and legacy `KeyboardButtonUrl`."""
    direct_url = getattr(button, "url", None)
    if isinstance(direct_url, str) and direct_url.strip():
        return True
    button_type = getattr(button, "type", None)
    if button_type is None:
        return False
    nested_url = getattr(button_type, "url", None)
    return isinstance(nested_url, str) and bool(nested_url.strip())


def _has_url_button(message: Any) -> bool:
    reply_markup = getattr(message, "reply_markup", None)
    rows = getattr(reply_markup, "rows", None)
    if not rows:
        return False
    for row in rows:
        buttons = getattr(row, "buttons", None) or ()
        if any(_button_has_url(button) for button in buttons):
            return True
    return False


def _has_fallback_url_text(message: Any) -> bool:
    raw_text = getattr(message, "raw_text", None)
    if not isinstance(raw_text, str):
        raw_text = getattr(message, "message", None)
    if not isinstance(raw_text, str) or not raw_text:
        return False
    return _URL_FALLBACK_RE.search(raw_text) is not None


def message_has_link(message: Any) -> bool:
    """Return True if a Telegram message contains any link or URL preview."""
    return (
        _has_url_entity(message)
        or _has_webpage_preview(message)
        or _has_url_button(message)
        or _has_fallback_url_text(message)
    )


def any_message_has_link(messages: Iterable[Any]) -> bool:
    """Return True if at least one message in a sequence (e.g. an album) contains a link."""
    return any(message_has_link(msg) for msg in messages)
