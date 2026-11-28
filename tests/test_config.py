"""Unit tests for configuration loading, Telethon session config, and peer specs."""

from __future__ import annotations

from pathlib import Path

import pytest
from telethon.crypto import AuthKey
from telethon.sessions import StringSession

from share4all.config import (
    ConfigError,
    PeerSpecKind,
    load_config,
    load_credentials,
    parse_peer_list,
    parse_peer_spec,
    parse_single_peer,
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


class TestParsePeerCollections:
    def test_parse_single_peer_accepts_one_and_rejects_multiple(self) -> None:
        spec = parse_single_peer("-1001111111111", "SOURCE_CHAT")
        assert spec.kind is PeerSpecKind.PEER_ID
        assert spec.peer_id == -1001111111111

        with pytest.raises(ConfigError, match="apenas um único"):
            parse_single_peer("-1001111111111, -1009999999999", "SOURCE_CHAT")

        with pytest.raises(ConfigError, match="obrigatório"):
            parse_single_peer("   ", "SOURCE_CHAT")

    def test_splits_and_deduplicates_preserving_order(self) -> None:
        specs = parse_peer_list(
            "12345, @MeuGrupo; https://t.me/meugrupo\n-100111, 12345",
            "TARGET_CHATS",
        )
        assert len(specs) == 3
        assert specs[0].peer_id == 12345
        assert specs[1].username == "MeuGrupo"
        assert specs[2].peer_id == -100111

    def test_empty_list_raises(self) -> None:
        with pytest.raises(ConfigError):
            parse_peer_list(" , ; \n ", "TARGET_CHATS")


class TestLoadConfig:
    def test_loads_defaults_from_env_file_and_overrides_from_environ(self, tmp_path: Path) -> None:
        valid_session_str = _make_valid_session_string()
        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "TELEGRAM_API_ID=12345",
                    "TELEGRAM_API_HASH=deadbeef0123456789abcdef01234567",
                    "TELEGRAM_PHONE=+5511999998888",
                    "TELEGRAM_SESSION_PATH=sessions/custom.session",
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
                    "SOURCE_CHAT=-1001111111111",
                    "TARGET_CHATS=123456,-987654,-1002222222222,@amigo",
                ]
            ),
            encoding="utf-8",
        )

        config = load_config(env_file=env_file, environ={"LOG_LEVEL": "debug"})
        assert config.credentials.api_id == 12345
        assert config.credentials.session_path == Path("sessions/custom")
        assert config.credentials.session_file == Path("sessions/custom.session")
        assert config.credentials.phone == "+5511999998888"
        assert config.credentials.log_level == "DEBUG"

        session = config.credentials.session
        assert session.uses_string_session is True
        assert session.session_string == valid_session_str
        assert session.describe_storage() == "StringSession (.env)"
        assert session.device_model == "LinuxDesktop"
        assert session.system_version == "Ubuntu 24.04"
        assert session.app_version == "2.0.0"
        assert session.lang_code == "en"
        assert session.system_lang_code == "en-US"
        assert session.timeout == 25
        assert session.request_retries == 3
        assert session.connection_retries == 8
        assert session.retry_delay == 2
        assert session.auto_reconnect is False
        assert session.sequential_updates is True
        assert session.flood_sleep_threshold == 30
        assert session.use_ipv6 is True
        assert session.catch_up is True
        assert session.entity_cache_limit == 10000

        assert config.source_chat.peer_id == -1001111111111
        assert len(config.target_chats) == 4
        assert config.only_links is True
        assert config.drop_author is True
        assert config.only_own_messages is False
        assert config.forward_delay_seconds == 0.5
        assert config.max_flood_wait_seconds == 60

        # Secrets must never appear in repr().
        rendered = repr(config.credentials)
        assert "deadbeef0123456789abcdef01234567" not in rendered
        assert "+5511999998888" not in rendered
        assert valid_session_str not in rendered

    def test_source_chats_alias_supported_for_single_id_and_conflict_rejected(self) -> None:
        base = {
            "TELEGRAM_API_ID": "999",
            "TELEGRAM_API_HASH": "abcdef0123456789abcdef0123456789",
            "SOURCE_CHATS": "-1001111111111",
            "TARGET_CHAT": "222",
            "ONLY_LINKS": "nao",
            "DROP_AUTHOR": "false",
            "ONLY_OWN_MESSAGES": "sim",
        }
        config = load_config(env_file=None, environ=base)
        assert config.source_chat.peer_id == -1001111111111
        assert config.only_links is False
        assert config.drop_author is False
        assert config.only_own_messages is True

        conflict = {**base, "SOURCE_CHAT": "-1001111111111"}
        with pytest.raises(ConfigError, match="SOURCE_CHAT"):
            load_config(env_file=None, environ=conflict)

        multi_source = {**base, "SOURCE_CHATS": "-1001111111111,-1009999999999"}
        with pytest.raises(ConfigError, match="apenas um único"):
            load_config(env_file=None, environ=multi_source)

    def test_credentials_load_without_source_or_target(self) -> None:
        creds = load_credentials(
            env_file=None,
            environ={
                "TELEGRAM_API_ID": "42",
                "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
            },
        )
        assert creds.api_id == 42
        assert creds.session_path == Path("sessions/share4all")
        assert creds.session.uses_string_session is False
        assert creds.session.device_model == "Share4All"
        assert creds.session.timeout == 10
        assert creds.session.auto_reconnect is True

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"TELEGRAM_API_ID": "0"}, "TELEGRAM_API_ID"),
            ({"TELEGRAM_API_ID": "abc"}, "TELEGRAM_API_ID"),
            ({"TELEGRAM_API_HASH": "   "}, "TELEGRAM_API_HASH"),
            ({"TELEGRAM_PHONE": "11999998888"}, "TELEGRAM_PHONE"),
            ({"TELEGRAM_SESSION_PATH": "bad\x00path"}, "TELEGRAM_SESSION_PATH"),
            ({"TELEGRAM_SESSION_STRING": "not-a-valid-session"}, "TELEGRAM_SESSION_STRING"),
            ({"TELEGRAM_TIMEOUT": "0"}, "TELEGRAM_TIMEOUT"),
            ({"TELEGRAM_REQUEST_RETRIES": "99"}, "TELEGRAM_REQUEST_RETRIES"),
            ({"TELEGRAM_CONNECTION_RETRIES": "-1"}, "TELEGRAM_CONNECTION_RETRIES"),
            ({"TELEGRAM_RETRY_DELAY": "999"}, "TELEGRAM_RETRY_DELAY"),
            ({"TELEGRAM_AUTO_RECONNECT": "maybe"}, "TELEGRAM_AUTO_RECONNECT"),
            ({"TELEGRAM_FLOOD_SLEEP_THRESHOLD": "9999"}, "TELEGRAM_FLOOD_SLEEP_THRESHOLD"),
            ({"TELEGRAM_ENTITY_CACHE_LIMIT": "10"}, "TELEGRAM_ENTITY_CACHE_LIMIT"),
            ({"LOG_LEVEL": "VERBOSE"}, "LOG_LEVEL"),
            ({"ONLY_LINKS": "talvez"}, "ONLY_LINKS"),
            ({"FORWARD_DELAY_SECONDS": "-1"}, "FORWARD_DELAY_SECONDS"),
            ({"FORWARD_DELAY_SECONDS": "nan"}, "FORWARD_DELAY_SECONDS"),
            ({"FORWARD_DELAY_SECONDS": "inf"}, "FORWARD_DELAY_SECONDS"),
            ({"MAX_FLOOD_WAIT_SECONDS": "9999"}, "MAX_FLOOD_WAIT_SECONDS"),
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
            "SOURCE_CHAT": "-1001111111111",
            "TARGET_CHATS": "222",
            **overrides,
        }
        with pytest.raises(ConfigError, match=match):
            load_config(env_file=None, environ=env)
