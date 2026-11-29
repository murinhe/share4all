"""Command-line interface for Share4All (MTProto runtime, bot panel, and SQLite profiles)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from telethon import errors

from share4all import __version__
from share4all.bot_panel import BotControlPanel
from share4all.client import (
    AuthenticationError,
    export_session_string,
    open_bot_client,
    open_telegram_client,
)
from share4all.config import (
    ConfigError,
    load_credentials,
    load_database_path,
    parse_bool_text,
    parse_peer_spec,
)
from share4all.forwarder import ForwardingEngine, sync_migrated_source_chat
from share4all.logging_setup import configure_logging
from share4all.peers import PeerDirectory, PeerResolutionError, ResolvedPeer, list_account_dialogs
from share4all.storage import ProfileRecord, ShareStore, StorageError, StoreSnapshot

logger = logging.getLogger(__name__)


def _add_env_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--env",
        type=Path,
        default=argparse.SUPPRESS,
        help="Caminho para o arquivo .env (padrão: .env)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="share4all",
        description=(
            "Compartilhamento no Telegram via MTProto com perfis em SQLite "
            "e painel interativo de botões no grupo."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--env",
        type=Path,
        default=Path(".env"),
        help="Caminho para o arquivo .env (padrão: .env)",
    )

    subparsers = parser.add_subparsers(dest="command")

    run_p = subparsers.add_parser(
        "run",
        help="Inicia a conta pessoal MTProto e o bot de painel/comandos no grupo.",
    )
    _add_env_arg(run_p)
    run_p.add_argument(
        "--no-startup-panel",
        action="store_true",
        help="Não envia automaticamente o painel de botões ao iniciar.",
    )

    check_p = subparsers.add_parser(
        "check",
        help="Valida o grupo remetente e todos os destinos do perfil ativo (ou especificado).",
    )
    _add_env_arg(check_p)
    check_p.add_argument("--profile", type=str, default=None, help="Nome do perfil a validar.")

    set_src_p = subparsers.add_parser(
        "set-source",
        help="Define no banco SQLite o grupo remetente/controle pelo ID, @user ou convite.",
    )
    _add_env_arg(set_src_p)
    set_src_p.add_argument("chat", type=str, help="ID, @username ou link de convite do grupo.")

    list_p = subparsers.add_parser(
        "list-chats",
        help="Lista perfis privados, grupos, supergrupos e canais da sua conta pessoal.",
    )
    _add_env_arg(list_p)
    list_p.add_argument("--search", type=str, default=None, help="Filtra por nome, username ou ID.")
    list_p.add_argument("--limit", type=int, default=None, help="Limite de resultados.")

    login_p = subparsers.add_parser(
        "login",
        help="Realiza login interativo MTProto da conta pessoal e salva a sessão.",
    )
    _add_env_arg(login_p)
    login_p.add_argument(
        "--export-string",
        action="store_true",
        help="Exibe a StringSession para colar em TELEGRAM_SESSION_STRING.",
    )

    profile_p = subparsers.add_parser(
        "profile",
        help="Gerencia perfis e destinos salvos no banco SQLite.",
    )
    _add_env_arg(profile_p)
    profile_sub = profile_p.add_subparsers(dest="profile_command", required=True)

    p_list = profile_sub.add_parser("list", help="Lista todos os perfis e seus destinos.")
    _add_env_arg(p_list)

    p_create = profile_sub.add_parser("create", help="Cria um novo perfil.")
    _add_env_arg(p_create)
    p_create.add_argument("name", type=str, help="Nome do perfil.")

    p_delete = profile_sub.add_parser("delete", help="Remove um perfil e seus destinos.")
    _add_env_arg(p_delete)
    p_delete.add_argument("name", type=str, help="Nome do perfil.")

    p_use = profile_sub.add_parser("use", help="Ativa um perfil (ou 'off' para pausar).")
    _add_env_arg(p_use)
    p_use.add_argument("name", type=str, help="Nome do perfil ou 'off'.")

    p_add = profile_sub.add_parser("add", help="Resolve e adiciona destinos a um perfil.")
    _add_env_arg(p_add)
    p_add.add_argument("name", type=str, help="Nome do perfil.")
    p_add.add_argument("targets", nargs="+", help="IDs, @usernames, telefones ou links.")

    p_remove = profile_sub.add_parser("remove", help="Remove destinos de um perfil.")
    _add_env_arg(p_remove)
    p_remove.add_argument("name", type=str, help="Nome do perfil.")
    p_remove.add_argument("targets", nargs="+", help="IDs ou @usernames a remover.")

    p_cfg = profile_sub.add_parser("config", help="Atualiza opções de envio de um perfil.")
    _add_env_arg(p_cfg)
    p_cfg.add_argument("name", type=str, help="Nome do perfil.")
    p_cfg.add_argument("--ignore-links", type=str, default=None, help="true/false")
    p_cfg.add_argument("--ignore-bots", type=str, default=None, help="true/false")
    p_cfg.add_argument("--drop-author", type=str, default=None, help="true/false")
    p_cfg.add_argument("--only-own", type=str, default=None, help="true/false")
    p_cfg.add_argument("--confirm", type=str, default=None, help="true/false")
    p_cfg.add_argument("--delay", type=float, default=None, help="Atraso em segundos (0-300)")
    p_cfg.add_argument("--max-flood", type=int, default=None, help="Espera máxima FloodWait (s)")

    return parser


def format_dialogs_table(dialogs: Sequence[ResolvedPeer]) -> str:
    """Format resolved dialogs as an aligned plain-text table for terminal output."""
    if not dialogs:
        return "Nenhum chat encontrado."

    header = ("TIPO", "PRIVACIDADE", "ID", "USERNAME", "NOME")
    rows = [
        (
            peer.kind.value,
            peer.privacy_label,
            str(peer.peer_id),
            f"@{peer.username}" if peer.username else "-",
            peer.title,
        )
        for peer in dialogs
    ]

    widths = [
        max(len(header[i]), *(len(row[i]) for row in rows))
        for i in range(len(header) - 1)
    ]
    fmt = f"{{:<{widths[0]}}}  {{:<{widths[1]}}}  {{:<{widths[2]}}}  {{:<{widths[3]}}}  {{}}"
    lines = [fmt.format(*header), "-" * (sum(widths) + 12)]
    lines.extend(fmt.format(*row) for row in rows)
    return "\n".join(lines)


def format_profiles_overview(snapshot: StoreSnapshot) -> str:
    """Format the full SQLite state (source group, active profile, and all profiles)."""
    lines = ["=== Share4All: Perfis (SQLite) ==="]
    if snapshot.source_chat is not None:
        lines.append(
            f"Grupo remetente: {snapshot.source_chat.title} [id={snapshot.source_chat.peer_id}]"
        )
    else:
        lines.append("Grupo remetente: não configurado (use `set-source` ou `/setgroup` no grupo)")

    if snapshot.paused:
        status = "Pausado"
    elif snapshot.active_profile is None:
        status = "Inativo"
    else:
        status = "Ativo"
    active_name = snapshot.active_profile.name if snapshot.active_profile else "nenhum"
    lines.append(f"Perfil ativo: {active_name} ({status})")

    if not snapshot.profiles:
        lines.append("\nNenhum perfil cadastrado. Crie um com `share4all profile create <nome>`.")
        return "\n".join(lines)

    for profile in snapshot.profiles:
        marker = "*" if snapshot.active_profile_id == profile.id else " "
        opts = profile.options
        lines.append(
            f"\n[{marker}] {profile.name} "
            f"(ignore_links={opts.ignore_links}, ignore_bots={opts.ignore_bots}, "
            f"drop_author={opts.drop_author}, only_own={opts.only_own_messages}, "
            f"confirm={opts.confirm_before_forward}, delay={opts.forward_delay_seconds:g}s, "
            f"max_flood={opts.max_flood_wait_seconds}s)"
        )
        if not profile.targets:
            lines.append("    (sem destinos)")
        else:
            for target in profile.targets:
                lines.append(f"    -> {target.display_summary()}")
    return "\n".join(lines)


def _install_shutdown_signals(loop: asyncio.AbstractEventLoop, on_shutdown: asyncio.Event) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, on_shutdown.set)


async def _cmd_login(env_file: Path, export_string: bool = False) -> int:
    credentials = load_credentials(env_file=env_file)
    configure_logging(credentials.log_level)
    async with open_telegram_client(credentials) as client:
        print(f"Sessão MTProto pronta ({credentials.session.describe_storage()}).")
        if export_string:
            session_str = export_session_string(client)
            print("\nTELEGRAM_SESSION_STRING (guarde em segredo no seu .env):")
            print(session_str)
    return 0


async def _cmd_list_chats(env_file: Path, search: str | None, limit: int | None) -> int:
    if limit is not None and limit <= 0:
        raise ConfigError("--limit deve ser maior que zero.")
    credentials = load_credentials(env_file=env_file)
    configure_logging(credentials.log_level)
    async with open_telegram_client(credentials) as client:
        dialogs = await list_account_dialogs(client, search=search, limit=limit)
    print(format_dialogs_table(dialogs))
    return 0


async def _cmd_set_source(env_file: Path, chat_raw: str) -> int:
    credentials = load_credentials(env_file=env_file)
    configure_logging(credentials.log_level)
    spec = parse_peer_spec(chat_raw)
    async with open_telegram_client(credentials) as client:
        peers = PeerDirectory(client)
        resolved = await peers.resolve(spec)
    with ShareStore(credentials.database_path) as store:
        store.set_source_chat(
            peer_id=resolved.peer_id,
            raw_spec=spec.raw,
            title=resolved.title,
        )
    print(f"Grupo remetente salvo no SQLite: {resolved.display_summary()}")
    return 0


async def _cmd_check(env_file: Path, profile_name: str | None) -> int:
    credentials = load_credentials(env_file=env_file)
    configure_logging(credentials.log_level)
    with ShareStore(credentials.database_path) as store:
        snap = store.snapshot()
        profile: ProfileRecord | None = (
            store.get_profile_by_name(profile_name) if profile_name else snap.active_profile
        )

    if snap.source_chat is None:
        raise StorageError(
            "Grupo remetente não configurado no SQLite. Use `share4all set-source <ID>` "
            "ou envie `/setgroup` no grupo."
        )
    if profile is None:
        raise StorageError(
            f"Perfil {profile_name!r} não encontrado."
            if profile_name
            else "Nenhum perfil ativo no SQLite. Crie um com `share4all profile create <nome>`."
        )

    async with open_telegram_client(credentials) as client:
        peers = PeerDirectory(client)
        await peers.warm()
        resolved_source = await peers.resolve_peer_id(
            snap.source_chat.peer_id,
            use_cached=False,
            refresh_on_miss=False,
        )
        print(f"Remetente OK: {resolved_source.display_summary()}")
        if peers.has_noforwards(resolved_source.peer_id):
            print("AVISO: o grupo remetente possui proteção contra encaminhamento (noforwards).")

        print(f"\nPerfil: {profile.name} ({len(profile.targets)} destino(s))")
        if not profile.targets:
            print("AVISO: nenhum destino configurado neste perfil.")
        failed = 0
        for target in profile.targets:
            try:
                resolved_target = await peers.resolve_peer_id(
                    target.peer_id,
                    use_cached=False,
                    refresh_on_miss=False,
                )
                print(f"  [OK]   {resolved_target.display_summary()}")
            except PeerResolutionError as err:
                failed += 1
                print(f"  [ERRO] {target.title} (id={target.peer_id}): {err}")

    if failed > 0:
        print(f"\nValidação concluída com {failed} falha(s).")
        return 2
    print("\nValidação concluída com sucesso.")
    return 0


def _split_target_tokens(raw_items: Sequence[str]) -> list[str]:
    tokens: list[str] = []
    for item in raw_items:
        tokens.extend(part.strip() for part in item.split(",") if part.strip())
    return tokens


async def _cmd_profile_add(env_file: Path, name: str, raw_targets: Sequence[str]) -> int:
    tokens = _split_target_tokens(raw_targets)
    if not tokens:
        raise ConfigError("Informe ao menos um destino válido.")
    specs = [parse_peer_spec(token) for token in tokens]
    credentials = load_credentials(env_file=env_file)
    configure_logging(credentials.log_level)
    with ShareStore(credentials.database_path) as store:
        profile = store.get_profile_by_name(name)
        if profile is None:
            raise StorageError(f"Perfil {name!r} não encontrado.")

        async with open_telegram_client(credentials) as client:
            peers = PeerDirectory(client)
            await peers.warm()
            for spec in specs:
                resolved = await peers.resolve(spec)
                record, created = store.add_target(
                    profile.id,
                    peer_id=resolved.peer_id,
                    raw_spec=spec.raw,
                    title=resolved.title,
                    kind=resolved.kind.value,
                    is_public=resolved.is_public,
                    username=resolved.username,
                )
                verb = "Adicionado" if created else "Atualizado"
                print(f"{verb} em '{profile.name}': {record.display_summary()}")
    return 0


def _cmd_profile_offline(args: argparse.Namespace, env_file: Path) -> int:
    db_path = load_database_path(env_file=env_file)
    sub = args.profile_command
    with ShareStore(db_path) as store:
        if sub == "list":
            print(format_profiles_overview(store.snapshot()))
            return 0
        if sub == "create":
            created = store.create_profile(args.name)
            print(f"Perfil '{created.name}' criado em {db_path}.")
            return 0
        if sub == "delete":
            removed = store.delete_profile_by_name(args.name)
            print(f"Perfil '{removed.name}' removido.")
            return 0
        if sub == "use":
            if args.name.strip().lower() in {"off", "none", "pause", "pausar"}:
                store.set_paused(True)
                print("Encaminhamento pausado.")
            else:
                active = store.set_active_profile_by_name(args.name)
                print(f"Perfil ativo definido para '{active.name}'.")
            return 0
        if sub == "remove":
            profile = store.get_profile_by_name(args.name)
            if profile is None:
                raise StorageError(f"Perfil {args.name!r} não encontrado.")
            queries = _split_target_tokens(args.targets)
            if not queries:
                raise ConfigError("Informe ao menos um destino válido para remover.")
            seen_queries: set[str] = set()
            for query in queries:
                norm_query = query.lower()
                if norm_query in seen_queries:
                    continue
                seen_queries.add(norm_query)
                match = store.find_target_in_profile(profile.id, query)
                if match is None:
                    print(f"Não encontrado em '{profile.name}': {query}")
                    continue
                store.remove_target_by_id(profile.id, match.id)
                print(f"Removido de '{profile.name}': {match.display_summary()}")
            return 0
        if sub == "config":
            if all(
                opt is None
                for opt in (
                    args.ignore_links,
                    args.ignore_bots,
                    args.drop_author,
                    args.only_own,
                    args.confirm,
                    args.delay,
                    args.max_flood,
                )
            ):
                raise ConfigError(
                    "Informe ao menos uma opção (--ignore-links, --ignore-bots, --drop-author, "
                    "--only-own, --confirm, --delay ou --max-flood)."
                )
            profile = store.get_profile_by_name(args.name)
            if profile is None:
                raise StorageError(f"Perfil {args.name!r} não encontrado.")
            updated = store.update_profile_options(
                profile.id,
                ignore_links=(
                    parse_bool_text(args.ignore_links, "--ignore-links")
                    if args.ignore_links is not None
                    else None
                ),
                drop_author=(
                    parse_bool_text(args.drop_author, "--drop-author")
                    if args.drop_author is not None
                    else None
                ),
                only_own_messages=(
                    parse_bool_text(args.only_own, "--only-own")
                    if args.only_own is not None
                    else None
                ),
                ignore_bots=(
                    parse_bool_text(args.ignore_bots, "--ignore-bots")
                    if args.ignore_bots is not None
                    else None
                ),
                confirm_before_forward=(
                    parse_bool_text(args.confirm, "--confirm")
                    if args.confirm is not None
                    else None
                ),
                forward_delay_seconds=args.delay,
                max_flood_wait_seconds=args.max_flood,
            )
            opts = updated.options
            print(
                f"Opções atualizadas para '{updated.name}': "
                f"ignore_links={opts.ignore_links}, ignore_bots={opts.ignore_bots}, "
                f"drop_author={opts.drop_author}, only_own={opts.only_own_messages}, "
                f"confirm={opts.confirm_before_forward}, delay={opts.forward_delay_seconds:g}s, "
                f"max_flood={opts.max_flood_wait_seconds}s"
            )
            return 0
    raise ConfigError(f"Subcomando de perfil desconhecido: {sub!r}")


async def _prime_source_chat_updates(
    user_client: Any,
    peers: PeerDirectory,
    source_peer_id: int,
) -> None:
    """Touch the control group history once so Telegram actively streams supergroup updates."""
    try:
        resolved = await peers.resolve_peer_id(source_peer_id)
        await user_client.get_messages(resolved.input_peer, limit=1)
    except (PeerResolutionError, errors.RPCError) as err:
        logger.debug("Não foi possível aquecer histórico do grupo remetente: %s", err)


async def _cmd_run(env_file: Path, *, send_startup_panel: bool = True) -> int:
    credentials = load_credentials(env_file=env_file)
    credentials.require_bot_token()
    configure_logging(credentials.log_level)

    with ShareStore(credentials.database_path) as store:
        async with (
            open_telegram_client(credentials) as user_client,
            open_bot_client(credentials) as bot_client,
        ):
            user_me = await user_client.get_me()
            bot_me = await bot_client.get_me()
            if user_me is None or bot_me is None:
                raise AuthenticationError(
                    "Falha ao obter identidade autenticada da conta pessoal ou do bot."
                )

            peers = PeerDirectory(user_client)
            await peers.warm()
            synced_source = await sync_migrated_source_chat(store, peers)
            if synced_source is not None:
                await _prime_source_chat_updates(user_client, peers, synced_source.peer_id)

            panel = BotControlPanel(
                bot_client=bot_client,
                store=store,
                peers=peers,
                owner_user_id=int(user_me.id),
                bot_username=getattr(bot_me, "username", None),
            )
            engine = ForwardingEngine(
                client=user_client,
                store=store,
                peers=peers,
                owner_user_id=int(user_me.id),
                ignored_sender_ids=frozenset({int(bot_me.id)}),
                on_batch_completed=panel.notify_delivery,
                on_confirmation_requested=panel.request_confirmation,
            )
            panel.attach_engine(engine)

            engine.register_handlers()
            engine.register_bot_reaction_handler(bot_client)
            panel.register_handlers()
            await panel.register_bot_commands()

            print(format_profiles_overview(store.snapshot()))
            if store.get_source_chat() is None:
                logger.warning(
                    "Nenhum grupo remetente definido no SQLite ainda. "
                    "Adicione o bot ao grupo desejado e envie `/setgroup` lá dentro."
                )
            elif send_startup_panel:
                await panel.send_startup_panel()

            logger.info("Share4All rodando (conta MTProto + bot de painel). Ctrl+C para sair.")

            shutdown_event = asyncio.Event()
            loop = asyncio.get_running_loop()
            _install_shutdown_signals(loop, shutdown_event)

            async def _wait_user() -> None:
                await user_client.run_until_disconnected()

            async def _wait_bot() -> None:
                await bot_client.run_until_disconnected()

            user_task = asyncio.create_task(_wait_user())
            bot_task = asyncio.create_task(_wait_bot())
            shutdown_task = asyncio.create_task(shutdown_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {user_task, bot_task, shutdown_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if shutdown_task in done:
                    logger.info("Sinal de encerramento recebido. Desconectando clientes...")
                else:
                    logger.warning(
                        "Conexão Telegram encerrada inesperadamente. Desconectando clientes..."
                    )
                await asyncio.gather(
                    user_client.disconnect(),
                    bot_client.disconnect(),
                    return_exceptions=True,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for finished in done:
                    if finished is not shutdown_task and not finished.cancelled():
                        finished.result()
            finally:
                for sig in (signal.SIGINT, signal.SIGTERM):
                    with contextlib.suppress(NotImplementedError, RuntimeError):
                        loop.remove_signal_handler(sig)

    logger.info("Share4All encerrado com segurança.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning a standard POSIX exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command or "run"
    env_file: Path = args.env

    try:
        if command == "login":
            return asyncio.run(_cmd_login(env_file, export_string=bool(args.export_string)))
        if command == "list-chats":
            return asyncio.run(_cmd_list_chats(env_file, search=args.search, limit=args.limit))
        if command == "set-source":
            return asyncio.run(_cmd_set_source(env_file, args.chat))
        if command == "check":
            return asyncio.run(_cmd_check(env_file, profile_name=args.profile))
        if command == "profile":
            if args.profile_command == "add":
                return asyncio.run(_cmd_profile_add(env_file, args.name, args.targets))
            return _cmd_profile_offline(args, env_file)
        if command == "run":
            no_panel = bool(getattr(args, "no_startup_panel", False))
            return asyncio.run(_cmd_run(env_file, send_startup_panel=not no_panel))
        parser.error(f"Comando desconhecido: {command}")
    except KeyboardInterrupt:
        return 0
    except (ConfigError, StorageError, PeerResolutionError, AuthenticationError) as err:
        print(f"Erro: {err}", file=sys.stderr)
        return 2
    except Exception as err:
        logger.exception("Erro inesperado ao executar Share4All.")
        print(f"Erro inesperado: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
