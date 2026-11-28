"""Command-line interface for Share4All."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Sequence
from pathlib import Path

from share4all import __version__
from share4all.client import AuthenticationError, export_session_string, open_telegram_client
from share4all.config import AppConfig, ConfigError, load_config, load_credentials
from share4all.forwarder import ForwardingEngine, ForwardOptions
from share4all.logging_setup import configure_logging
from share4all.peers import (
    PeerResolutionError,
    ResolvedPeer,
    ResolvedRouting,
    list_account_dialogs,
    resolve_routing,
)

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="share4all",
        description=(
            "Ferramenta prática de compartilhamento no Telegram via MTProto "
            "(usa sua própria conta pessoal, sem bot)."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=Path(".env"),
        help="Caminho para o arquivo .env (padrão: .env)",
    )

    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser(
        "run",
        help="Inicia o monitoramento do remetente e encaminha mensagens aos destinatários.",
    )
    run_parser.add_argument(
        "--env",
        type=Path,
        default=argparse.SUPPRESS,
        help="Caminho para o arquivo .env (padrão: .env)",
    )

    check_parser = subparsers.add_parser(
        "check",
        help="Valida o .env e verifica a resolução de todos os remetentes e destinatários.",
    )
    check_parser.add_argument(
        "--env",
        type=Path,
        default=argparse.SUPPRESS,
        help="Caminho para o arquivo .env (padrão: .env)",
    )

    list_parser = subparsers.add_parser(
        "list-chats",
        help="Lista perfis privados, grupos, supergrupos e canais da sua conta com seus IDs.",
    )
    list_parser.add_argument(
        "--env",
        type=Path,
        default=argparse.SUPPRESS,
        help="Caminho para o arquivo .env (padrão: .env)",
    )
    list_parser.add_argument(
        "--search",
        type=str,
        default=None,
        help="Filtra chats por nome, username, tipo ou ID.",
    )
    list_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Quantidade máxima de chats exibidos.",
    )

    login_parser = subparsers.add_parser(
        "login",
        help="Realiza apenas o login MTProto interativo e salva a sessão do Telethon.",
    )
    login_parser.add_argument(
        "--env",
        type=Path,
        default=argparse.SUPPRESS,
        help="Caminho para o arquivo .env (padrão: .env)",
    )
    login_parser.add_argument(
        "--export-string",
        action="store_true",
        help="Exibe a StringSession após o login para colar em TELEGRAM_SESSION_STRING no .env.",
    )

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


def format_routing_summary(config: AppConfig, routing: ResolvedRouting) -> str:
    """Build a human-readable summary of active routing, session, and forwarding flags."""
    session = config.credentials.session
    lines = [
        "=== Share4All: Configuração Ativa ===",
        f"Sessão Telethon: {session.describe_storage()} "
        f"(device={session.device_model}, timeout={session.timeout}s, "
        f"auto_reconnect={session.auto_reconnect})",
        f"Remetente: {routing.source.display_summary()}",
        "Destinatário(s):",
    ]
    lines.extend(f"  -> {peer.display_summary()}" for peer in routing.targets)
    lines.append("Opções:")
    lines.append(f"  - ONLY_LINKS={config.only_links}")
    lines.append(f"  - DROP_AUTHOR={config.drop_author}")
    lines.append(f"  - ONLY_OWN_MESSAGES={config.only_own_messages}")
    lines.append(f"  - FORWARD_DELAY_SECONDS={config.forward_delay_seconds}s")
    lines.append(f"  - MAX_FLOOD_WAIT_SECONDS={config.max_flood_wait_seconds}s")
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


async def _cmd_check(env_file: Path) -> int:
    config = load_config(env_file=env_file)
    configure_logging(config.credentials.log_level)
    async with open_telegram_client(config.credentials) as client:
        routing = await resolve_routing(
            client,
            source_spec=config.source_chat,
            target_specs=config.target_chats,
        )
    print(format_routing_summary(config, routing))
    print("\nValidação concluída com sucesso.")
    return 0


async def _cmd_run(env_file: Path) -> int:
    config = load_config(env_file=env_file)
    configure_logging(config.credentials.log_level)

    async with open_telegram_client(config.credentials) as client:
        routing = await resolve_routing(
            client,
            source_spec=config.source_chat,
            target_specs=config.target_chats,
        )
        options = ForwardOptions(
            only_links=config.only_links,
            drop_author=config.drop_author,
            only_own_messages=config.only_own_messages,
            forward_delay_seconds=config.forward_delay_seconds,
            max_flood_wait_seconds=config.max_flood_wait_seconds,
        )
        engine = ForwardingEngine(client=client, routing=routing, options=options)
        engine.register_handlers()

        print(format_routing_summary(config, routing))
        logger.info("Aguardando novas mensagens... Pressione Ctrl+C para encerrar.")

        shutdown_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        _install_shutdown_signals(loop, shutdown_event)

        async def _wait_until_disconnected() -> None:
            await client.run_until_disconnected()

        disconnected_task = asyncio.create_task(_wait_until_disconnected())
        shutdown_task = asyncio.create_task(shutdown_event.wait())
        try:
            done, pending = await asyncio.wait(
                {disconnected_task, shutdown_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if shutdown_task in done:
                logger.info("Sinal de encerramento recebido. Desconectando cliente MTProto...")
                await client.disconnect()
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if disconnected_task in done and not disconnected_task.cancelled():
                disconnected_task.result()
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
        if command == "check":
            return asyncio.run(_cmd_check(env_file))
        if command == "run":
            return asyncio.run(_cmd_run(env_file))
        parser.error(f"Comando desconhecido: {command}")
    except KeyboardInterrupt:
        return 0
    except (ConfigError, PeerResolutionError, AuthenticationError) as err:
        print(f"Erro: {err}", file=sys.stderr)
        return 2
    except Exception as err:
        logger.exception("Erro inesperado ao executar Share4All.")
        print(f"Erro inesperado: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
