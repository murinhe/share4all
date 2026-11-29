"""Pure link, media, and content-policy evaluation for Telegram messages and albums.

Inspects native Telegram entities (`MessageEntityUrl`, `MessageEntityTextUrl`),
web page previews (`MessageMediaWebPage`), inline URL buttons, attachment media,
and applies linear-time fallback URL matching.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from telethon.tl import types

# Linear-time (ReDoS-safe) fallback URL patterns for messages where Telegram
# entities are absent or stripped.
_URL_FALLBACK_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"https?://[^\s<>()\[\]\"']+"
    r"|\b(?:t\.me|telegram\.me|telegram\.dog)/[A-Za-z0-9_+/?=&.%-]+"
    r"|\bwww\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:[/?#][^\s<>()\"']*)?"
    r"|\b(?:vt\.tiktok\.com|(?:m\.|music\.)?youtube\.com|youtu\.be)/[^\s<>()\[\]\"']+"
    r")"
)

_VT_TIKTOK_START_RE = re.compile(
    r"(?i)^(?:https?://)?(?:www\.)?vt\.tiktok\.com(?:/|\?|$|\s)"
)


@dataclass(frozen=True, slots=True)
class ContentPolicyDecision:
    """Result of evaluating content filtering rules against a message or album."""

    allow: bool
    skip_reason: str | None = None
    drop_media_captions: bool = False


def _get_message_text(message: Any) -> str:
    raw_text = getattr(message, "raw_text", None)
    if isinstance(raw_text, str):
        return raw_text
    fallback = getattr(message, "message", None)
    return fallback if isinstance(fallback, str) else ""


def _slice_utf16(text: str, offset: int, length: int) -> str:
    """Extract a Telegram entity substring using UTF-16 code unit offsets."""
    if not text or offset < 0 or length <= 0:
        return ""
    encoded = text.encode("utf-16-le")
    start = offset * 2
    end = (offset + length) * 2
    if start >= len(encoded):
        return ""
    return encoded[start:end].decode("utf-16-le", errors="ignore")


def _button_url(button: Any) -> str | None:
    """Extract URL from either Telethon >=1.46 typed inline buttons or legacy buttons."""
    direct_url = getattr(button, "url", None)
    if isinstance(direct_url, str) and direct_url.strip():
        return direct_url.strip()
    button_type = getattr(button, "type", None)
    if button_type is None:
        return None
    nested_url = getattr(button_type, "url", None)
    if isinstance(nested_url, str) and nested_url.strip():
        return nested_url.strip()
    return None


def extract_message_urls(message: Any) -> tuple[str, ...]:
    """Collect all URLs present in entities, previews, inline buttons, and text."""
    urls: list[str] = []
    text = _get_message_text(message)

    entities = getattr(message, "entities", None) or ()
    for entity in entities:
        if isinstance(entity, types.MessageEntityUrl):
            snippet = _slice_utf16(
                text,
                int(getattr(entity, "offset", 0)),
                int(getattr(entity, "length", 0)),
            ).strip()
            if snippet:
                urls.append(snippet)
        elif isinstance(entity, types.MessageEntityTextUrl):
            url = getattr(entity, "url", "")
            if isinstance(url, str) and url.strip():
                urls.append(url.strip())

    web_page = getattr(message, "web_page", None)
    if isinstance(web_page, types.WebPage) and getattr(web_page, "url", None):
        urls.append(str(web_page.url).strip())
    else:
        media = getattr(message, "media", None)
        if isinstance(media, types.MessageMediaWebPage):
            wp = getattr(media, "webpage", None)
            if isinstance(wp, types.WebPage) and getattr(wp, "url", None):
                urls.append(str(wp.url).strip())

    reply_markup = getattr(message, "reply_markup", None)
    for row in getattr(reply_markup, "rows", None) or ():
        for button in getattr(row, "buttons", None) or ():
            if btn_url := _button_url(button):
                urls.append(btn_url)

    if text:
        for match in _URL_FALLBACK_RE.finditer(text):
            urls.append(match.group(0).rstrip(".,;:!?"))

    return tuple(dict.fromkeys(urls))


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
    web_page = getattr(message, "web_page", None)
    if isinstance(web_page, types.WebPage):
        return True
    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaWebPage):
        return isinstance(getattr(media, "webpage", None), types.WebPage)
    return False


def _has_url_button(message: Any) -> bool:
    reply_markup = getattr(message, "reply_markup", None)
    rows = getattr(reply_markup, "rows", None)
    if not rows:
        return False
    for row in rows:
        buttons = getattr(row, "buttons", None) or ()
        if any(_button_url(button) is not None for button in buttons):
            return True
    return False


def _has_fallback_url_text(message: Any) -> bool:
    text = _get_message_text(message)
    if not text:
        return False
    return _URL_FALLBACK_RE.search(text) is not None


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


def message_has_attachment_media(message: Any) -> bool:
    """Return True if the message carries a real media attachment (not a link preview)."""
    media = getattr(message, "media", None)
    if media is None:
        return False
    return not isinstance(media, (types.MessageMediaEmpty, types.MessageMediaWebPage))


def any_message_has_attachment_media(messages: Iterable[Any]) -> bool:
    """Return True if at least one message in the batch carries attachment media."""
    return any(message_has_attachment_media(msg) for msg in messages)


def _parse_url_normalized(url: str) -> tuple[str, str]:
    """Return `(hostname_lower, query_string)` for a raw or schemeless URL."""
    cleaned = url.strip()
    if not cleaned:
        return "", ""
    with_scheme = cleaned if "://" in cleaned else f"https://{cleaned}"
    try:
        parsed = urlparse(with_scheme)
    except ValueError:
        return "", ""
    host = (parsed.hostname or "").lower().rstrip(".")
    return host, parsed.query


def is_vt_tiktok_url(url: str) -> bool:
    """Return True if `url` points to `vt.tiktok.com`."""
    host, _ = _parse_url_normalized(url)
    return host == "vt.tiktok.com" or host.endswith(".vt.tiktok.com")


def is_youtube_si_url(url: str) -> bool:
    """Return True if `url` is a YouTube link containing the `si` share parameter."""
    host, query = _parse_url_normalized(url)
    is_yt = (
        host in {"youtube.com", "youtu.be"}
        or host.endswith(".youtube.com")
        or host.endswith(".youtu.be")
    )
    if not is_yt:
        return False
    lowered = url.lower()
    if "?si=" in lowered or "&si=" in lowered:
        return True
    params = parse_qs(query, keep_blank_values=True)
    return any(key.lower() == "si" for key in params)


def message_starts_with_vt_tiktok(message: Any) -> bool:
    """Return True if the message begins with a `vt.tiktok.com` link."""
    text = _get_message_text(message).lstrip()
    if _VT_TIKTOK_START_RE.match(text):
        return True
    entities = getattr(message, "entities", None) or ()
    for entity in entities:
        if isinstance(entity, types.MessageEntityTextUrl) and getattr(entity, "offset", -1) == 0:
            url = getattr(entity, "url", "")
            if isinstance(url, str) and is_vt_tiktok_url(url):
                return True
    return False


def message_contains_vt_tiktok(message: Any) -> bool:
    """Return True if any URL in the message points to `vt.tiktok.com`."""
    return any(is_vt_tiktok_url(url) for url in extract_message_urls(message))


def message_contains_youtube_si(message: Any) -> bool:
    """Return True if any URL in the message is a YouTube link containing `?si=`."""
    return any(is_youtube_si_url(url) for url in extract_message_urls(message))


def evaluate_content_policy(
    messages: Sequence[Any],
    *,
    only_links: bool,
    only_media: bool,
) -> ContentPolicyDecision:
    """Evaluate all content filtering and caption-stripping rules for a message/album.

    Rules (in precedence order):
    1. When `only_media=True`: ignore any message/album containing any link anywhere
       (start, middle, or end), and require real attachment media.
    2. Always enforce `vt.tiktok.com` and YouTube `?si=` link rules:
       - Without attachment media: ignore messages starting with `vt.tiktok.com` or
         containing a YouTube `?si=` link.
       - With attachment media: allow forwarding the attachment, stripping media
         captions (`drop_media_captions=True`) whenever any `vt.tiktok.com` or
         YouTube `?si=` link is present.
    3. When `only_links=True`: require at least one link in the message/album.
    """
    has_media = any_message_has_attachment_media(messages)
    has_link = any_message_has_link(messages)

    if only_media:
        if has_link:
            return ContentPolicyDecision(allow=False, skip_reason="link_blocked_media_only")
        if not has_media:
            return ContentPolicyDecision(allow=False, skip_reason="media_only")
        return ContentPolicyDecision(allow=True)

    has_vt_tiktok = any(message_contains_vt_tiktok(msg) for msg in messages)
    starts_vt_tiktok = any(message_starts_with_vt_tiktok(msg) for msg in messages)
    has_youtube_si = any(message_contains_youtube_si(msg) for msg in messages)

    if has_media:
        if has_vt_tiktok or has_youtube_si:
            return ContentPolicyDecision(allow=True, drop_media_captions=True)
    else:
        if starts_vt_tiktok:
            return ContentPolicyDecision(allow=False, skip_reason="blocked_vt_tiktok")
        if has_youtube_si:
            return ContentPolicyDecision(allow=False, skip_reason="blocked_youtube_si")

    if only_links and not has_link:
        return ContentPolicyDecision(allow=False, skip_reason="no_link")

    return ContentPolicyDecision(allow=True)
