"""MTProto TelegramClient lifecycle, personal-account auth, and session hardening."""

from __future__ import annotations

import getpass
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from telethon import TelegramClient
from telethon.sessions import StringSession

from share4all.config import TelegramCredentials

logger = logging.getLogger(__name__)


class AuthenticationError(RuntimeError):
    """Raised when the Telegram session fails user-account authentication."""


def _harden_permissions(path: Path, mode: int) -> None:
    """Restrict filesystem permissions on POSIX systems (best-effort)."""
    if os.name != "posix" or not path.exists():
        return
    try:
        os.chmod(path, mode)
    except OSError as err:
        logger.debug("Não foi possível ajustar permissões de %s: %s", path, err)


def _prepare_session_directory(session_path: Path) -> None:
    parent = session_path.parent
    if str(parent) not in {"", "."}:
        parent.mkdir(parents=True, exist_ok=True)
        _harden_permissions(parent, 0o700)


def _prompt_phone(default_phone: str | None) -> str:
    if default_phone:
        return default_phone
    return input("Informe seu número do Telegram (ex: +5511999999999): ").strip()


def _prompt_code() -> str:
    return input("Informe o código de login enviado pelo Telegram: ").strip()


def _prompt_password() -> str:
    return getpass.getpass("Informe sua senha de verificação em duas etapas (2FA): ")


def build_telegram_client(credentials: TelegramCredentials) -> TelegramClient:
    """Instantiate a Telethon MTProto client from `.env` session settings."""
    session_cfg = credentials.session
    session: str | StringSession
    if session_cfg.session_string is not None:
        session = StringSession(session_cfg.session_string)
    else:
        _prepare_session_directory(session_cfg.session_path)
        session = str(session_cfg.session_path)

    return TelegramClient(
        session,
        credentials.api_id,
        credentials.api_hash,
        device_model=session_cfg.device_model,
        system_version=session_cfg.system_version,
        app_version=session_cfg.app_version,
        lang_code=session_cfg.lang_code,
        system_lang_code=session_cfg.system_lang_code,
        timeout=session_cfg.timeout,
        request_retries=session_cfg.request_retries,
        connection_retries=session_cfg.connection_retries,
        retry_delay=session_cfg.retry_delay,
        auto_reconnect=session_cfg.auto_reconnect,
        sequential_updates=session_cfg.sequential_updates,
        flood_sleep_threshold=session_cfg.flood_sleep_threshold,
        use_ipv6=session_cfg.use_ipv6,
        catch_up=session_cfg.catch_up,
        entity_cache_limit=session_cfg.entity_cache_limit,
    )


def export_session_string(client: Any) -> str:
    """Serialize an authenticated Telethon session into a portable StringSession."""
    exported = StringSession.save(client.session)
    if not isinstance(exported, str) or not exported:
        raise AuthenticationError(
            "Não foi possível exportar a StringSession: sessão ainda não possui auth_key."
        )
    return exported


async def ensure_user_authorized(
    client: TelegramClient,
    credentials: TelegramCredentials,
) -> None:
    """Connect and ensure the MTProto session is authenticated as a personal user account."""
    await client.connect()

    if not await client.is_user_authorized():
        logger.info("Sessão ainda não autenticada. Iniciando login interativo via MTProto...")
        await client.start(
            phone=lambda: _prompt_phone(credentials.phone),
            code_callback=_prompt_code,
            password=_prompt_password,
        )

    me = await client.get_me()
    if me is None:
        raise AuthenticationError("Falha ao obter dados da conta autenticada no Telegram.")
    if getattr(me, "bot", False):
        raise AuthenticationError(
            "A sessão autenticada pertence a um bot. O Share4All requer uma conta pessoal "
            "do Telegram via MTProto (remova a sessão atual e faça login com seu telefone)."
        )

    if not credentials.session.uses_string_session:
        _harden_permissions(credentials.session_file, 0o600)

    first_name = getattr(me, "first_name", "") or ""
    last_name = getattr(me, "last_name", "") or ""
    full_name = " ".join(part for part in (first_name, last_name) if part).strip()
    username = getattr(me, "username", None)
    handle = f" (@{username})" if username else ""
    logger.info(
        "Conectado via MTProto como: %s%s [id=%s | sessão=%s]",
        full_name or "Conta Pessoal",
        handle,
        me.id,
        credentials.session.describe_storage(),
    )


@asynccontextmanager
async def open_telegram_client(
    credentials: TelegramCredentials,
) -> AsyncIterator[TelegramClient]:
    """Open, authenticate, and deterministically disconnect an MTProto client."""
    client = build_telegram_client(credentials)
    try:
        await ensure_user_authorized(client, credentials)
        yield client
    finally:
        if client.is_connected():
            await client.disconnect()
        if not credentials.session.uses_string_session:
            _harden_permissions(credentials.session_file, 0o600)
