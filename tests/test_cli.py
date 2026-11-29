"""Unit tests for CLI formatting, subcommands, offline profile commands, and exit codes."""

from __future__ import annotations

from pathlib import Path

import pytest
from telethon.tl import types

from share4all.cli import (
    build_parser,
    format_dialogs_table,
    format_profiles_overview,
    main,
)
from share4all.peers import PeerKind, ResolvedPeer
from share4all.storage import ShareStore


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


def test_format_profiles_overview_displays_source_active_and_options() -> None:
    with ShareStore(":memory:") as store:
        store.set_source_chat(-5000000001, "-5000000001", "Grupo Controle")
        p = store.create_profile("Tech")
        store.add_target(
            p.id,
            peer_id=222,
            raw_spec="222",
            title="Destino",
            kind="Perfil",
            is_public=False,
        )
        overview = format_profiles_overview(store.snapshot())
    assert "Grupo Controle" in overview
    assert "[*] Tech" in overview
    assert "Destino" in overview
    assert "ignore_links=False" in overview
    assert "drop_author=True" in overview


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

    args_cfg = parser.parse_args(
        ["profile", "config", "Tech", "--ignore-links", "true", "--delay", "1.5"]
    )
    assert args_cfg.command == "profile"
    assert args_cfg.profile_command == "config"
    assert args_cfg.name == "Tech"
    assert args_cfg.ignore_links == "true"
    assert args_cfg.delay == 1.5


def test_offline_profile_cli_commands_persist_in_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "share4all.db"
    env_file = tmp_path / ".env"
    env_file.write_text(f"DATABASE_PATH={db_file}\n", encoding="utf-8")
    monkeypatch.delenv("DATABASE_PATH", raising=False)

    assert main(["profile", "create", "Amigos", "--env", str(env_file)]) == 0
    assert main(["profile", "create", "Tech", "--env", str(env_file)]) == 0
    assert main(["profile", "use", "Tech", "--env", str(env_file)]) == 0
    assert (
        main(
            [
                "profile",
                "config",
                "Tech",
                "--ignore-links",
                "true",
                "--drop-author",
                "false",
                "--ignore-bots",
                "true",
                "--confirm",
                "true",
                "--delay",
                "2.0",
                "--env",
                str(env_file),
            ]
        )
        == 0
    )
    assert main(["profile", "list", "--env", str(env_file)]) == 0
    assert main(["profile", "delete", "Amigos", "--env", str(env_file)]) == 0

    with ShareStore(db_file) as store:
        snap = store.snapshot()
        assert [p.name for p in snap.profiles] == ["Tech"]
        assert snap.active_profile is not None
        assert snap.active_profile.options.ignore_links is True
        assert snap.active_profile.options.drop_author is False
        assert snap.active_profile.options.ignore_bots is True
        assert snap.active_profile.options.confirm_before_forward is True
        assert snap.active_profile.options.forward_delay_seconds == 2.0


def test_cli_returns_exit_code_2_on_missing_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")
    for key in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(key, raising=False)

    assert main(["check", "--env", str(empty_env)]) == 2
    assert main(["list-chats", "--env", str(empty_env), "--limit", "0"]) == 2


def test_format_profiles_overview_shows_inativo_when_no_active_profile() -> None:
    with ShareStore(":memory:") as store:
        overview = format_profiles_overview(store.snapshot())
    assert "Perfil ativo: nenhum (Inativo)" in overview


def test_cli_profile_remove_commas_and_config_requires_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "share4all.db"
    env_file = tmp_path / ".env"
    env_file.write_text(f"DATABASE_PATH={db_file}\n", encoding="utf-8")
    monkeypatch.delenv("DATABASE_PATH", raising=False)

    with ShareStore(db_file) as store:
        profile = store.create_profile("Tech")
        store.add_target(
            profile.id,
            peer_id=101,
            raw_spec="101",
            title="A",
            kind="Perfil",
            is_public=False,
        )
        store.add_target(
            profile.id,
            peer_id=102,
            raw_spec="102",
            title="B",
            kind="Perfil",
            is_public=False,
        )

    assert main(["profile", "config", "Tech", "--env", str(env_file)]) == 2
    assert main(["profile", "remove", "Tech", ",", "--env", str(env_file)]) == 2
    assert main(["profile", "remove", "Tech", "101,102", "--env", str(env_file)]) == 0

    with ShareStore(db_file) as store:
        reloaded = store.get_profile_by_name("Tech")
        assert reloaded is not None and reloaded.targets == ()


def test_cli_profile_remove_deduplicates_and_profile_add_parses_before_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "share4all.db"
    env_file = tmp_path / ".env"
    env_file.write_text(f"DATABASE_PATH={db_file}\n", encoding="utf-8")
    for key in ("DATABASE_PATH", "TELEGRAM_API_ID", "TELEGRAM_API_HASH"):
        monkeypatch.delenv(key, raising=False)

    with ShareStore(db_file) as store:
        profile = store.create_profile("Tech")
        store.add_target(
            profile.id,
            peer_id=101,
            raw_spec="101",
            title="A",
            kind="Perfil",
            is_public=False,
        )

    assert main(["profile", "remove", "Tech", "101", "101", "--env", str(env_file)]) == 0
    out = capsys.readouterr().out
    assert out.count("Removido de 'Tech'") == 1
    assert "Não encontrado" not in out

    # Invalid peer syntax fails immediately before even checking Telegram credentials.
    assert main(["profile", "add", "Tech", "0", "--env", str(env_file)]) == 2
    err = capsys.readouterr().err
    assert "ID de chat não pode ser 0" in err
