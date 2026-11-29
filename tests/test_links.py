"""Unit tests for Telegram link detection across entities, previews, buttons, and text."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from telethon.tl import types

from share4all.links import (
    any_message_has_link,
    evaluate_content_policy,
    is_vt_tiktok_url,
    is_youtube_si_url,
    message_has_attachment_media,
    message_has_link,
)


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


class TestContentPolicyRules:
    @pytest.mark.parametrize(
        "url",
        [
            "vt.tiktok.com/ZSN12345/",
            "https://vt.tiktok.com/ZSN12345/",
            "http://VT.TIKTOK.COM/abc?x=1",
            "https://www.vt.tiktok.com/abc",
        ],
    )
    def test_detects_vt_tiktok_urls(self, url: str) -> None:
        assert is_vt_tiktok_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.tiktok.com/@user/video/123",
            "https://example.com/vt.tiktok.com",
        ],
    )
    def test_ignores_non_vt_tiktok_urls(self, url: str) -> None:
        assert is_vt_tiktok_url(url) is False

    @pytest.mark.parametrize(
        "url",
        [
            "https://youtu.be/dQw4w9WgXcQ?si=AbCdEf123",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=AbCdEf123",
            "https://youtube.com/shorts/abc123?si=xyz",
            "https://m.youtube.com/watch?si=xyz&v=abc",
            "youtu.be/abc?si=999",
        ],
    )
    def test_detects_youtube_si_urls(self, url: str) -> None:
        assert is_youtube_si_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://youtu.be/dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
            "https://example.com/page?si=123",
            "https://notyoutube.com/watch?si=123",
        ],
    )
    def test_allows_clean_youtube_and_non_youtube_si_urls(self, url: str) -> None:
        assert is_youtube_si_url(url) is False

    def test_distinguishes_attachment_media_from_webpage_preview(self) -> None:
        webpage = types.WebPage(
            id=1, url="https://vt.tiktok.com/abc", display_url="vt.tiktok.com", hash=0
        )
        assert message_has_attachment_media(FakeMessage(media=None)) is False
        assert message_has_attachment_media(FakeMessage(media=types.MessageMediaEmpty())) is False
        assert (
            message_has_attachment_media(FakeMessage(media=types.MessageMediaWebPage(webpage=webpage)))
            is False
        )
        assert message_has_attachment_media(FakeMessage(media=types.MessageMediaPhoto())) is True
        assert message_has_attachment_media(FakeMessage(media=types.MessageMediaDocument())) is True

    @pytest.mark.parametrize(
        "raw_text",
        [
            "vt.tiktok.com/ZSN123/",
            "https://vt.tiktok.com/ZSN123/",
            "   http://vt.tiktok.com/abc texto depois",
        ],
    )
    def test_text_starting_with_vt_tiktok_is_never_processed(self, raw_text: str) -> None:
        webpage = types.WebPage(
            id=1, url="https://vt.tiktok.com/abc", display_url="vt.tiktok.com", hash=0
        )
        msg = FakeMessage(raw_text=raw_text, media=types.MessageMediaWebPage(webpage=webpage))
        decision = evaluate_content_policy([msg], only_links=True, only_media=False)
        assert decision.allow is False
        assert decision.skip_reason == "blocked_vt_tiktok"

    def test_media_with_vt_tiktok_link_forwards_without_caption(self) -> None:
        msg = FakeMessage(
            raw_text="Olha esse vídeo https://vt.tiktok.com/ZSN999/",
            media=types.MessageMediaDocument(),
        )
        decision = evaluate_content_policy([msg], only_links=True, only_media=False)
        assert decision.allow is True
        assert decision.drop_media_captions is True

    def test_youtube_si_text_ignored_and_media_strips_caption(self) -> None:
        text_msg = FakeMessage(raw_text="🔥 Veja: https://youtu.be/abc123?si=trackme")
        d_text = evaluate_content_policy([text_msg], only_links=True, only_media=False)
        assert d_text.allow is False
        assert d_text.skip_reason == "blocked_youtube_si"

        media_msg = FakeMessage(
            raw_text="🔥 Vídeo salvo https://www.youtube.com/watch?v=abc&si=trackme",
            media=types.MessageMediaPhoto(),
        )
        d_media = evaluate_content_policy([media_msg], only_links=False, only_media=False)
        assert d_media.allow is True
        assert d_media.drop_media_captions is True

        clean_yt = FakeMessage(raw_text="Veja: https://youtu.be/abc123")
        d_clean = evaluate_content_policy([clean_yt], only_links=True, only_media=False)
        assert d_clean.allow is True
        assert d_clean.drop_media_captions is False

    def test_only_media_ignores_all_links_anywhere_and_accepts_media_only(self) -> None:
        # Media without links -> allowed!
        clean_photo = FakeMessage(raw_text="Meme legal", media=types.MessageMediaPhoto())
        assert (
            evaluate_content_policy([clean_photo], only_links=False, only_media=True).allow is True
        )

        no_caption_video = FakeMessage(raw_text="", media=types.MessageMediaDocument())
        assert (
            evaluate_content_policy([no_caption_video], only_links=False, only_media=True).allow
            is True
        )

        # Text without media -> rejected!
        plain_text = FakeMessage(raw_text="Apenas texto")
        d_txt = evaluate_content_policy([plain_text], only_links=False, only_media=True)
        assert d_txt.allow is False
        assert d_txt.skip_reason == "media_only"

        # Media with link at start, middle, end, or hidden TextUrl -> totally ignored!
        for bad_caption in (
            "https://example.com foto",
            "olha https://example.com aqui",
            "confira em https://example.com",
            "https://vt.tiktok.com/abc",
        ):
            msg = FakeMessage(raw_text=bad_caption, media=types.MessageMediaPhoto())
            d_bad = evaluate_content_policy([msg], only_links=False, only_media=True)
            assert d_bad.allow is False
            assert d_bad.skip_reason == "link_blocked_media_only"

        hidden_link_photo = FakeMessage(
            raw_text="Clique aqui",
            entities=[types.MessageEntityTextUrl(offset=0, length=11, url="https://example.org")],
            media=types.MessageMediaPhoto(),
        )
        d_hidden = evaluate_content_policy([hidden_link_photo], only_links=False, only_media=True)
        assert d_hidden.allow is False
        assert d_hidden.skip_reason == "link_blocked_media_only"
