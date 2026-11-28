"""Unit tests for CLI formatting, argument parsing, and error exit codes."""

from __future__ import annotations

from pathlib import Path

from telethon.tl import types

from share4all.cli import (
    build_parser,
    format_dialogs_table,
    format_routing_summary,
    main,
)
from share4all.config import load_config
from share4all.peers import PeerKind, ResolvedPeer, ResolvedRouting


def test_format_dialogs_table_includes_types_privacy_and_ids() -> None:
    dialogs = [
        ResolvedPeer(
            peer_id=12345,
            input_peer=types.InputPeerUser(12345, 1),
            kind=PeerKind.USER,
            title="João Silva",
            is_public=False,
        ),
        ResolvedPeer(
            peer_id=-100999,
            input_peer=types.InputPeerChannel(999, 2),
            kind=PeerKind.SUPERGROUP,
            title="Comunidade",
            is_public=True,
            username="comunidade",
        ),
    ]
    table = format_dialogs_table(dialogs)
    assert "TIPO" in table
    assert "Perfil" in table
    assert "Privado" in table
    assert "12345" in table
    assert "Supergrupo" in table
    assert "@comunidade" in table

    assert format_dialogs_table([]) == "Nenhum chat encontrado."


def test_format_routing_summary_displays_options_and_peers() -> None:
    config = load_config(
        env_file=None,
        environ={
            "TELEGRAM_API_ID": "123",
            "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
            "SOURCE_CHAT": "-1001111111111",
            "TARGET_CHATS": "222",
        },
    )
    routing = ResolvedRouting(
        source=ResolvedPeer(
            peer_id=-1001111111111,
            input_peer=types.InputPeerChannel(1111111111, 1),
            kind=PeerKind.SUPERGROUP,
            title="Origem",
            is_public=False,
        ),
        targets=(
            ResolvedPeer(
                peer_id=222,
                input_peer=types.InputPeerUser(222, 2),
                kind=PeerKind.USER,
                title="Destino",
                is_public=False,
            ),
        ),
    )
    summary = format_routing_summary(config, routing)
    assert "Sessão Telethon:" in summary
    assert "Origem" in summary
    assert "-1001111111111" in summary
    assert "Destino" in summary
    assert "ONLY_LINKS=True" in summary
    assert "DROP_AUTHOR=True" in summary


def test_cli_parser_supports_all_subcommands() -> None:
    parser = build_parser()

    args_default = parser.parse_args([])
    assert args_default.command is None
    assert args_default.env == Path(".env")

    args_list = parser.parse_args(
        ["list-chats", "--search", "tech", "--limit", "10", "--env", "x.env"]
    )
    assert args_list.command == "list-chats"
    assert args_list.search == "tech"
    assert args_list.limit == 10
    assert args_list.env == Path("x.env")

    args_login = parser.parse_args(["login", "--export-string"])
    assert args_login.command == "login"
    assert args_login.export_string is True


def test_cli_returns_exit_code_2_on_missing_config(tmp_path: Path, monkeypatch: object) -> None:
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")
    # Ensure host environment variables cannot leak into test.
    import pytest

    mp = monkeypatch
    assert isinstance(mp, pytest.MonkeyPatch)
    for key in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "SOURCE_CHATS", "TARGET_CHATS"):
        mp.delenv(key, raising=False)

    assert main(["check", "--env", str(empty_env)]) == 2
    assert main(["list-chats", "--env", str(empty_env), "--limit", "0"]) == 2
