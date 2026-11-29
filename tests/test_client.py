"""Unit tests for Telethon MTProto client factory, bot factory, and StringSession export."""

from __future__ import annotations

from pathlib import Path

import pytest
from telethon import errors
from telethon.crypto import AuthKey
from telethon.sessions import SQLiteSession, StringSession

from share4all.client import (
    AuthenticationError,
    build_bot_client,
    build_telegram_client,
    ensure_bot_authorized,
    export_session_string,
)
from share4all.config import ConfigError, TelegramCredentials, TelethonSessionConfig


def _make_valid_session_string() -> str:
    session = StringSession()
    session.set_dc(2, "149.154.167.51", 443)
    session.auth_key = AuthKey(bytes(range(256)))
    return str(session.save())


def test_build_telegram_client_uses_sqlite_session_and_applies_session_settings(
    tmp_path: Path,
) -> None:
    session_path = tmp_path / "secure_sessions" / "my_account"
    creds = TelegramCredentials(
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        session=TelethonSessionConfig(
            session_path=session_path,
            device_model="CustomDevice",
            system_version="Linux 6.x",
            app_version="1.2.3",
            lang_code="pt",
            system_lang_code="pt-BR",
            timeout=15,
            request_retries=3,
            connection_retries=7,
            retry_delay=2,
            auto_reconnect=False,
            sequential_updates=True,
            flood_sleep_threshold=45,
            use_ipv6=True,
            catch_up=True,
            entity_cache_limit=2500,
        ),
    )

    client = build_telegram_client(creds)
    try:
        assert session_path.parent.exists()
        assert isinstance(client.session, SQLiteSession)
        assert client.flood_sleep_threshold == 45
        assert client._connection_retries == 7
        assert client._retry_delay == 2
        assert client._auto_reconnect is False
        assert client._request_retries == 3
        assert client._use_ipv6 is True
        assert client._catch_up is True
    finally:
        client.session.close()


def test_build_telegram_client_prefers_string_session_without_creating_directory(
    tmp_path: Path,
) -> None:
    session_dir = tmp_path / "should_not_be_created"
    session_str = _make_valid_session_string()
    creds = TelegramCredentials(
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        session=TelethonSessionConfig(
            session_path=session_dir / "ignored",
            session_string=session_str,
        ),
    )

    client = build_telegram_client(creds)
    assert not session_dir.exists()
    assert isinstance(client.session, StringSession)
    assert export_session_string(client) == session_str


def test_build_bot_client_requires_bot_token_and_uses_bot_session_path(tmp_path: Path) -> None:
    missing_token = TelegramCredentials(
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
    )
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        build_bot_client(missing_token)

    bot_path = tmp_path / "bot_sessions" / "panel_bot"
    creds = TelegramCredentials(
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        bot_token="123456789:AAExampleBotTokenForUnitTests_12345",
        session=TelethonSessionConfig(bot_session_path=bot_path),
    )
    bot_client = build_bot_client(creds)
    try:
        assert bot_path.parent.exists()
        assert isinstance(bot_client.session, SQLiteSession)
    finally:
        bot_client.session.close()


def test_export_session_string_raises_when_unauthenticated() -> None:
    class DummyClient:
        session = StringSession()

    with pytest.raises(AuthenticationError, match="auth_key"):
        export_session_string(DummyClient())


async def test_ensure_bot_authorized_wraps_invalid_token_as_authentication_error() -> None:
    class _BadTokenBot:
        async def start(self, *, bot_token: str) -> None:
            raise errors.AccessTokenInvalidError(request=None)

    creds = TelegramCredentials(
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        bot_token="123456789:AAExampleBotTokenForUnitTests_12345",
    )
    with pytest.raises(AuthenticationError, match="TELEGRAM_BOT_TOKEN"):
        await ensure_bot_authorized(_BadTokenBot(), creds)
