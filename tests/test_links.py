"""Unit tests for Telegram link detection across entities, previews, buttons, and text."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from telethon.tl import types

from share4all.links import any_message_has_link, message_has_link


@dataclass
class FakeMessage:
    id: int = 1
    raw_text: str = ""
    entities: list[Any] | None = None
    web_page: Any = None
    media: Any = None
    reply_markup: Any = None


class TestMessageHasLink:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "Olá pessoal, tudo bem?",
            "Confira o arquivo relatorio.pdf na versão v2.3.1",
            "oi.tudo certo por aí",
        ],
    )
    def test_plain_text_without_links_returns_false(self, text: str) -> None:
        assert message_has_link(FakeMessage(raw_text=text)) is False

    def test_detects_native_url_entity(self) -> None:
        msg = FakeMessage(
            raw_text="veja exemplo.com/oferta",
            entities=[types.MessageEntityUrl(offset=5, length=18)],
        )
        assert message_has_link(msg) is True

    def test_detects_text_url_hyperlink_even_without_visible_url(self) -> None:
        msg = FakeMessage(
            raw_text="Clique aqui para abrir",
            entities=[types.MessageEntityTextUrl(offset=0, length=11, url="https://example.com")],
        )
        assert message_has_link(msg) is True

    def test_ignores_empty_text_url_entity(self) -> None:
        msg = FakeMessage(
            raw_text="Clique aqui",
            entities=[types.MessageEntityTextUrl(offset=0, length=11, url="   ")],
        )
        assert message_has_link(msg) is False

    def test_detects_webpage_preview_via_property_and_media(self) -> None:
        webpage = types.WebPage(id=1, url="https://example.com", display_url="example.com", hash=0)
        assert message_has_link(FakeMessage(web_page=webpage)) is True
        assert (
            message_has_link(FakeMessage(media=types.MessageMediaWebPage(webpage=webpage))) is True
        )

    def test_ignores_empty_webpage_media(self) -> None:
        empty = types.WebPageEmpty(id=1)
        assert (
            message_has_link(FakeMessage(media=types.MessageMediaWebPage(webpage=empty))) is False
        )

    def test_detects_inline_url_button_and_ignores_callback_button(self) -> None:
        url_markup = types.ReplyInlineMarkup(
            rows=[
                types.KeyboardInlineButtonRow(
                    buttons=[
                        types.KeyboardInlineButton(
                            text="Abrir",
                            type=types.InlineButtonTypeUrl(url="https://example.org"),
                        )
                    ]
                )
            ]
        )
        assert message_has_link(FakeMessage(raw_text="Post", reply_markup=url_markup)) is True

        cb_markup = types.ReplyInlineMarkup(
            rows=[
                types.KeyboardInlineButtonRow(
                    buttons=[
                        types.KeyboardInlineButton(
                            text="Curtir",
                            type=types.InlineButtonTypeCallback(data=b"like"),
                        )
                    ]
                )
            ]
        )
        assert message_has_link(FakeMessage(raw_text="Post", reply_markup=cb_markup)) is False

    @pytest.mark.parametrize(
        "text",
        [
            "Veja https://github.com/LonamiWebs/Telethon agora!",
            "Link HTTP: http://example.org/test?x=1&y=2",
            "Entre em t.me/+AbCdEfGhIj",
            "Acesse www.python.org/downloads/",
            "vt.tiktok.com/ZSN12345/",
            "Assista youtu.be/abc123?si=xyz",
        ],
    )
    def test_fallback_regex_detects_urls_without_entities(self, text: str) -> None:
        assert message_has_link(FakeMessage(raw_text=text)) is True


class TestAnyMessageHasLink:
    def test_album_matches_if_any_item_contains_link(self) -> None:
        album = [
            FakeMessage(id=10, raw_text=""),
            FakeMessage(id=11, raw_text="Confira https://example.com"),
            FakeMessage(id=12, raw_text=""),
        ]
        assert any_message_has_link(album) is True

    def test_album_without_any_link_returns_false(self) -> None:
        album = [
            FakeMessage(id=10, raw_text="Foto 1"),
            FakeMessage(id=11, raw_text="Foto 2"),
        ]
        assert any_message_has_link(album) is False
