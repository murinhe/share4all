"""Unit tests for bootstrap .env configuration, Telethon session config, and peer specs."""

from __future__ import annotations

from pathlib import Path

import pytest
from telethon.crypto import AuthKey
from telethon.sessions import StringSession

from share4all.config import (
    ConfigError,
    PeerSpecKind,
    load_credentials,
    load_database_path,
    parse_bool_text,
    parse_peer_list,
    parse_peer_spec,
)


def _make_valid_session_string() -> str:
    session = StringSession()
    session.set_dc(2, "149.154.167.51", 443)
    session.auth_key = AuthKey(bytes(range(256)))
    return str(session.save())


class TestParsePeerSpec:
    @pytest.mark.parametrize("raw", ["me", "ME", "self", "  Self  "])
    def test_saved_messages(self, raw: str) -> None:
        spec = parse_peer_spec(raw)
        assert spec.kind is PeerSpecKind.ME
        assert spec.safe_label() == "me"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("123456789", 123456789),
            ("-987654321", -987654321),
            ("-1001111111111", -1001111111111),
            ("https://t.me/c/1234567890/42", -1001234567890),
            ("t.me/c/987654321", -1000987654321),
        ],
    )
    def test_numeric_and_private_channel_links(self, raw: str, expected: int) -> None:
        spec = parse_peer_spec(raw)
        assert spec.kind is PeerSpecKind.PEER_ID
        assert spec.peer_id == expected

    @pytest.mark.parametrize(
        ("raw", "expected_username"),
        [
            ("@meu_grupo", "meu_grupo"),
            ("meu_grupo", "meu_grupo"),
            ("https://t.me/CanalPublico", "CanalPublico"),
            ("t.me/usuario_123/", "usuario_123"),
            ("https://telegram.me/user_abc?start=1", "user_abc"),
        ],
    )
    def test_usernames_and_public_links(self, raw: str, expected_username: str) -> None:
        spec = parse_peer_spec(raw)
        assert spec.kind is PeerSpecKind.USERNAME
        assert spec.username == expected_username
        assert spec.safe_label() == f"@{expected_username}"

    @pytest.mark.parametrize(
        ("raw", "expected_hash"),
        [
            ("https://t.me/+AbCdEf123_-", "AbCdEf123_-"),
            ("t.me/+XyZ_999/", "XyZ_999"),
            ("https://t.me/joinchat/LegacyHash_42", "LegacyHash_42"),
            ("https://telegram.me/joinchat/Hash99?foo=bar", "Hash99"),
        ],
    )
    def test_private_invite_links(self, raw: str, expected_hash: str) -> None:
        spec = parse_peer_spec(raw)
        assert spec.kind is PeerSpecKind.INVITE_LINK
        assert spec.invite_hash == expected_hash
        assert expected_hash not in spec.safe_label()

    @pytest.mark.parametrize(
        ("raw", "expected_phone"),
        [
            ("+5511999999999", "+5511999999999"),
            ("+55 (11) 99999-8888", "+5511999998888"),
            ("+1-202-555-0199", "+12025550199"),
        ],
    )
    def test_phone_numbers(self, raw: str, expected_phone: str) -> None:
        spec = parse_peer_spec(raw)
        assert spec.kind is PeerSpecKind.PHONE
        assert spec.phone == expected_phone
        assert expected_phone not in spec.safe_label()
        assert spec.safe_label().endswith(expected_phone[-4:])

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "0",
            "+123",
            "+1234567890123456",
            "https://t.me/+",
            "https://t.me/c/0/1",
            "@ab",
            "invalid chat name",
        ],
    )
    def test_invalid_specs_rejected(self, raw: str) -> None:
        with pytest.raises(ConfigError):
            parse_peer_spec(raw)


class TestPeerListAndBoolHelpers:
    def test_splits_and_deduplicates_preserving_order(self) -> None:
        specs = parse_peer_list(
            "12345, @MeuGrupo; https://t.me/meugrupo\n-100111, 12345",
            "destinos",
        )
        assert len(specs) == 3
        assert specs[0].peer_id == 12345
        assert specs[1].username == "MeuGrupo"
        assert specs[2].peer_id == -100111

    def test_empty_list_raises(self) -> None:
        with pytest.raises(ConfigError):
            parse_peer_list(" , ; \n ")

    def test_parse_bool_text(self) -> None:
        assert parse_bool_text("sim", "flag") is True
        assert parse_bool_text("não", "flag") is False
        with pytest.raises(ConfigError):
            parse_bool_text("talvez", "flag")


class TestLoadCredentials:
    def test_loads_mtproto_bot_db_and_telethon_session_from_env(self, tmp_path: Path) -> None:
        valid_session_str = _make_valid_session_string()
        bot_token = "123456789:AAExampleBotTokenForUnitTests_12345"
        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "TELEGRAM_API_ID=12345",
                    "TELEGRAM_API_HASH=deadbeef0123456789abcdef01234567",
                    f"TELEGRAM_BOT_TOKEN={bot_token}",
                    "TELEGRAM_PHONE=+5511999998888",
                    "DATABASE_PATH=data/custom.db",
                    "TELEGRAM_SESSION_PATH=sessions/custom.session",
                    "TELEGRAM_BOT_SESSION_PATH=sessions/bot_custom.session",
                    f"TELEGRAM_SESSION_STRING={valid_session_str}",
                    "TELEGRAM_DEVICE_MODEL=LinuxDesktop",
                    "TELEGRAM_SYSTEM_VERSION=Ubuntu 24.04",
                    "TELEGRAM_APP_VERSION=2.0.0",
                    "TELEGRAM_LANG_CODE=en",
                    "TELEGRAM_SYSTEM_LANG_CODE=en-US",
                    "TELEGRAM_TIMEOUT=25",
                    "TELEGRAM_REQUEST_RETRIES=3",
                    "TELEGRAM_CONNECTION_RETRIES=8",
                    "TELEGRAM_RETRY_DELAY=2",
                    "TELEGRAM_AUTO_RECONNECT=false",
                    "TELEGRAM_SEQUENTIAL_UPDATES=true",
                    "TELEGRAM_FLOOD_SLEEP_THRESHOLD=30",
                    "TELEGRAM_USE_IPV6=true",
                    "TELEGRAM_CATCH_UP=true",
                    "TELEGRAM_ENTITY_CACHE_LIMIT=10000",
                ]
            ),
            encoding="utf-8",
        )

        creds = load_credentials(env_file=env_file, environ={"LOG_LEVEL": "debug"})
        assert creds.api_id == 12345
        assert creds.require_bot_token() == bot_token
        assert creds.database_path == Path("data/custom.db")
        assert creds.session_path == Path("sessions/custom")
        assert creds.session_file == Path("sessions/custom.session")
        assert creds.session.bot_session_file == Path("sessions/bot_custom.session")
        assert creds.phone == "+5511999998888"
        assert creds.log_level == "DEBUG"

        session = creds.session
        assert session.uses_string_session is True
        assert session.session_string == valid_session_str
        assert session.describe_storage() == "StringSession (.env)"
        assert session.device_model == "LinuxDesktop"
        assert session.timeout == 25
        assert session.auto_reconnect is False
        assert session.sequential_updates is True
        assert session.entity_cache_limit == 10000

        # Secrets must never leak in repr().
        rendered = repr(creds)
        assert "deadbeef0123456789abcdef01234567" not in rendered
        assert bot_token not in rendered
        assert "+5511999998888" not in rendered
        assert valid_session_str not in rendered

    def test_require_bot_token_fails_cleanly_when_unset(self) -> None:
        creds = load_credentials(
            env_file=None,
            environ={
                "TELEGRAM_API_ID": "42",
                "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
            },
        )
        assert creds.database_path == Path("data/share4all.db")
        with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
            creds.require_bot_token()

    def test_load_database_path_works_offline_without_telegram_creds(self) -> None:
        assert load_database_path(env_file=None, environ={}) == Path("data/share4all.db")
        assert load_database_path(env_file=None, environ={"DATABASE_PATH": "x/y.db"}) == Path(
            "x/y.db"
        )

    def test_legacy_routing_env_vars_are_ignored_with_warning(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level("WARNING"):
            creds = load_credentials(
                env_file=None,
                environ={
                    "TELEGRAM_API_ID": "42",
                    "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
                    "SOURCE_CHAT": "-100111",
                    "TARGET_CHATS": "222",
                },
            )
        assert creds.api_id == 42
        assert "Variáveis legadas ignoradas" in caplog.text

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"TELEGRAM_API_ID": "0"}, "TELEGRAM_API_ID"),
            ({"TELEGRAM_API_ID": "abc"}, "TELEGRAM_API_ID"),
            ({"TELEGRAM_API_HASH": "   "}, "TELEGRAM_API_HASH"),
            ({"TELEGRAM_BOT_TOKEN": "invalid_token"}, "TELEGRAM_BOT_TOKEN"),
            ({"TELEGRAM_PHONE": "11999998888"}, "TELEGRAM_PHONE"),
            ({"DATABASE_PATH": "bad\x00db"}, "DATABASE_PATH"),
            ({"TELEGRAM_SESSION_PATH": "bad\x00path"}, "TELEGRAM_SESSION_PATH"),
            ({"TELEGRAM_BOT_SESSION_PATH": "bad\x00bot"}, "TELEGRAM_BOT_SESSION_PATH"),
            ({"TELEGRAM_SESSION_STRING": "not-a-valid-session"}, "TELEGRAM_SESSION_STRING"),
            ({"TELEGRAM_TIMEOUT": "0"}, "TELEGRAM_TIMEOUT"),
            ({"TELEGRAM_REQUEST_RETRIES": "99"}, "TELEGRAM_REQUEST_RETRIES"),
            ({"TELEGRAM_CONNECTION_RETRIES": "-1"}, "TELEGRAM_CONNECTION_RETRIES"),
            ({"TELEGRAM_RETRY_DELAY": "999"}, "TELEGRAM_RETRY_DELAY"),
            ({"TELEGRAM_AUTO_RECONNECT": "maybe"}, "TELEGRAM_AUTO_RECONNECT"),
            ({"TELEGRAM_FLOOD_SLEEP_THRESHOLD": "9999"}, "TELEGRAM_FLOOD_SLEEP_THRESHOLD"),
            ({"TELEGRAM_ENTITY_CACHE_LIMIT": "10"}, "TELEGRAM_ENTITY_CACHE_LIMIT"),
            ({"LOG_LEVEL": "VERBOSE"}, "LOG_LEVEL"),
        ],
    )
    def test_invalid_values_raise_config_error(
        self,
        overrides: dict[str, str],
        match: str,
    ) -> None:
        env = {
            "TELEGRAM_API_ID": "123",
            "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
            **overrides,
        }
        with pytest.raises(ConfigError, match=match):
            load_credentials(env_file=None, environ=env)
