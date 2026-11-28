"""Typed configuration loading and peer specification parsing.

Follows "Parse, Don't Validate": all environment variables, Telethon session
options, and peer identifiers are parsed once at the boundary into immutable,
validated domain objects.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from dotenv import dotenv_values
from telethon.sessions import StringSession

_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "sim", "s"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", "nao", "não", "n"})
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

_INT_RE = re.compile(r"^-?\d+$")
_PHONE_ALLOWED_RE = re.compile(r"^\+[\d\s().-]+$")
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_TME_INVITE_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|joinchat/)(?P<hash>[A-Za-z0-9_-]+)/?(?:\?.*)?$",
    re.IGNORECASE,
)
_TME_PRIVATE_CHANNEL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/c/(?P<channel_id>\d+)(?:/\d+)*/?(?:\?.*)?$",
    re.IGNORECASE,
)
_TME_USERNAME_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?P<username>[A-Za-z][A-Za-z0-9_]{3,31})/?(?:\?.*)?$",
    re.IGNORECASE,
)


class ConfigError(ValueError):
    """Raised when configuration or peer specifications are invalid."""


class PeerSpecKind(StrEnum):
    """Supported input formats for Telegram chats/profiles in `.env`."""

    ME = "me"
    PEER_ID = "peer_id"
    USERNAME = "username"
    PHONE = "phone"
    INVITE_LINK = "invite_link"


@dataclass(frozen=True, slots=True)
class PeerSpec:
    """Parsed, canonical identifier for a Telegram user, group, or supergroup."""

    kind: PeerSpecKind
    raw: str
    peer_id: int | None = None
    username: str | None = None
    phone: str | None = None
    invite_hash: str | None = None

    def dedup_key(self) -> tuple[PeerSpecKind, str | int]:
        """Return a stable key for deduplicating equivalent specs."""
        if self.kind is PeerSpecKind.ME:
            return (self.kind, "me")
        if self.kind is PeerSpecKind.PEER_ID and self.peer_id is not None:
            return (self.kind, self.peer_id)
        if self.kind is PeerSpecKind.USERNAME and self.username is not None:
            return (self.kind, self.username.lower())
        if self.kind is PeerSpecKind.PHONE and self.phone is not None:
            return (self.kind, self.phone)
        if self.kind is PeerSpecKind.INVITE_LINK and self.invite_hash is not None:
            return (self.kind, self.invite_hash)
        return (self.kind, self.raw)

    def safe_label(self) -> str:
        """Return a log-safe label that masks phone numbers and invite hashes."""
        if self.kind is PeerSpecKind.PHONE and self.phone is not None:
            suffix = self.phone[-4:] if len(self.phone) >= 4 else "****"
            return f"phone:***{suffix}"
        if self.kind is PeerSpecKind.INVITE_LINK and self.invite_hash is not None:
            prefix = self.invite_hash[:4]
            return f"invite:{prefix}***"
        if self.kind is PeerSpecKind.USERNAME and self.username is not None:
            return f"@{self.username}"
        if self.kind is PeerSpecKind.PEER_ID and self.peer_id is not None:
            return str(self.peer_id)
        return "me"


@dataclass(frozen=True, slots=True)
class TelethonSessionConfig:
    """Telethon MTProto session, device identity, and connection parameters."""

    session_path: Path = Path("sessions/share4all")
    session_string: str | None = None
    device_model: str = "Share4All"
    system_version: str = "MTProto"
    app_version: str = "0.1.0"
    lang_code: str = "pt"
    system_lang_code: str = "pt-BR"
    timeout: int = 10
    request_retries: int = 5
    connection_retries: int = 5
    retry_delay: int = 1
    auto_reconnect: bool = True
    sequential_updates: bool = False
    flood_sleep_threshold: int = 60
    use_ipv6: bool = False
    catch_up: bool = False
    entity_cache_limit: int = 5000

    def __repr__(self) -> str:
        string_state = "<set>" if self.session_string else "<unset>"
        return (
            f"TelethonSessionConfig(session_path={self.session_path!r}, "
            f"session_string={string_state}, device_model={self.device_model!r}, "
            f"system_version={self.system_version!r}, app_version={self.app_version!r}, "
            f"lang_code={self.lang_code!r}, system_lang_code={self.system_lang_code!r}, "
            f"timeout={self.timeout}, request_retries={self.request_retries}, "
            f"connection_retries={self.connection_retries}, retry_delay={self.retry_delay}, "
            f"auto_reconnect={self.auto_reconnect}, sequential_updates={self.sequential_updates}, "
            f"flood_sleep_threshold={self.flood_sleep_threshold}, use_ipv6={self.use_ipv6}, "
            f"catch_up={self.catch_up}, entity_cache_limit={self.entity_cache_limit})"
        )

    @property
    def uses_string_session(self) -> bool:
        return self.session_string is not None

    @property
    def session_file(self) -> Path:
        """Return the concrete `.session` SQLite file path managed by Telethon."""
        return Path(f"{self.session_path}.session")

    def describe_storage(self) -> str:
        """Return a safe human-readable description of the active session storage."""
        if self.uses_string_session:
            return "StringSession (.env)"
        return str(self.session_file)


@dataclass(frozen=True, slots=True)
class TelegramCredentials:
    """Credentials and Telethon session configuration for a personal account."""

    api_id: int
    api_hash: str
    session: TelethonSessionConfig = TelethonSessionConfig()
    phone: str | None = None
    log_level: str = "INFO"

    def __repr__(self) -> str:
        phone_state = "<set>" if self.phone else "<unset>"
        return (
            f"TelegramCredentials(api_id={self.api_id}, api_hash='<redacted>', "
            f"session={self.session!r}, phone={phone_state}, "
            f"log_level={self.log_level!r})"
        )

    @property
    def session_path(self) -> Path:
        return self.session.session_path

    @property
    def session_file(self) -> Path:
        return self.session.session_file


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Full validated runtime configuration for the forwarding worker."""

    credentials: TelegramCredentials
    source_chat: PeerSpec
    target_chats: tuple[PeerSpec, ...]
    only_links: bool = True
    drop_author: bool = True
    only_own_messages: bool = False
    forward_delay_seconds: float = 0.5
    max_flood_wait_seconds: int = 60


def parse_peer_spec(raw: str) -> PeerSpec:
    """Parse a single chat/profile specification into a typed `PeerSpec`."""
    cleaned = raw.strip()
    if not cleaned:
        raise ConfigError("Identificador de chat vazio.")

    lowered = cleaned.lower()
    if lowered in {"me", "self"}:
        return PeerSpec(kind=PeerSpecKind.ME, raw=cleaned)

    if invite_match := _TME_INVITE_RE.match(cleaned):
        invite_hash = invite_match.group("hash")
        return PeerSpec(kind=PeerSpecKind.INVITE_LINK, raw=cleaned, invite_hash=invite_hash)

    if private_ch_match := _TME_PRIVATE_CHANNEL_RE.match(cleaned):
        channel_id = int(private_ch_match.group("channel_id"))
        if channel_id <= 0:
            raise ConfigError(f"Link privado inválido: {cleaned!r}")
        # Matches Telethon's `utils.get_peer_id(types.PeerChannel(channel_id))`
        # exact marked-ID encoding: `-(10**12 + channel_id)`.
        marked_id = -(1_000_000_000_000 + channel_id)
        return PeerSpec(kind=PeerSpecKind.PEER_ID, raw=cleaned, peer_id=marked_id)

    if username_url_match := _TME_USERNAME_RE.match(cleaned):
        username = username_url_match.group("username")
        return PeerSpec(kind=PeerSpecKind.USERNAME, raw=cleaned, username=username)

    if _PHONE_ALLOWED_RE.match(cleaned):
        digits = re.sub(r"\D", "", cleaned)
        if 7 <= len(digits) <= 15:
            return PeerSpec(kind=PeerSpecKind.PHONE, raw=cleaned, phone=f"+{digits}")
        raise ConfigError(
            f"Número de telefone inválido (esperado 7-15 dígitos em formato E.164): {cleaned!r}"
        )

    if _INT_RE.match(cleaned):
        peer_id = int(cleaned)
        if peer_id == 0:
            raise ConfigError("ID de chat não pode ser 0.")
        return PeerSpec(kind=PeerSpecKind.PEER_ID, raw=cleaned, peer_id=peer_id)

    candidate = cleaned[1:] if cleaned.startswith("@") else cleaned
    if _USERNAME_RE.match(candidate):
        return PeerSpec(kind=PeerSpecKind.USERNAME, raw=cleaned, username=candidate)

    raise ConfigError(
        f"Formato de chat/perfil não reconhecido: {cleaned!r}. "
        "Use ID numérico (ex: 123456, -987654, -1001234567890), @username, "
        "+telefone, link t.me/+convite, link t.me/c/<id> ou 'me'."
    )


def parse_peer_list(raw: str, var_name: str) -> tuple[PeerSpec, ...]:
    """Parse a comma/newline/semicolon-separated list of peer specs, preserving order."""
    tokens = [part.strip() for part in re.split(r"[,;\n]+", raw) if part.strip()]
    if not tokens:
        raise ConfigError(f"{var_name} deve conter ao menos um chat/perfil.")

    seen: set[tuple[PeerSpecKind, str | int]] = set()
    parsed: list[PeerSpec] = []
    for token in tokens:
        spec = parse_peer_spec(token)
        key = spec.dedup_key()
        if key not in seen:
            seen.add(key)
            parsed.append(spec)
    return tuple(parsed)


def parse_single_peer(raw: str, var_name: str) -> PeerSpec:
    """Parse strictly one peer specification (rejects multi-value lists)."""
    tokens = [part.strip() for part in re.split(r"[,;\n]+", raw) if part.strip()]
    if not tokens:
        raise ConfigError(f"{var_name} é obrigatório.")
    if len(tokens) > 1:
        raise ConfigError(
            f"{var_name} deve conter apenas um único grupo/chat remetente "
            f"(recebido {len(tokens)} valores)."
        )
    return parse_peer_spec(tokens[0])


def _read_env_mapping(env_file: Path | None, environ: Mapping[str, str] | None) -> dict[str, str]:
    """Merge `.env` values with process environment (process env takes precedence)."""
    merged: dict[str, str] = {}
    if env_file is not None and env_file.exists():
        for key, value in dotenv_values(env_file).items():
            if value is not None:
                merged[key] = value
    source_env = os.environ if environ is None else environ
    for key, value in source_env.items():
        merged[key] = value
    return merged


def _parse_bool(raw: str | None, var_name: str, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ConfigError(
        f"{var_name} inválido: {raw!r}. Use true/false (ou sim/nao, 1/0)."
    )


def _parse_positive_int(raw: str | None, var_name: str) -> int:
    if raw is None or not raw.strip():
        raise ConfigError(f"{var_name} é obrigatório.")
    try:
        value = int(raw.strip())
    except ValueError as err:
        raise ConfigError(f"{var_name} deve ser um número inteiro: {raw!r}") from err
    if value <= 0:
        raise ConfigError(f"{var_name} deve ser maior que zero.")
    return value


def _parse_bounded_float(
    raw: str | None,
    var_name: str,
    default: float,
    min_value: float,
    max_value: float,
) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as err:
        raise ConfigError(f"{var_name} deve ser um número decimal: {raw!r}") from err
    if not math.isfinite(value) or value < min_value or value > max_value:
        raise ConfigError(
            f"{var_name} deve estar entre {min_value} e {max_value}: {raw!r}"
        )
    return value


def _parse_bounded_int(
    raw: str | None,
    var_name: str,
    default: int,
    min_value: int,
    max_value: int,
) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as err:
        raise ConfigError(f"{var_name} deve ser um número inteiro: {raw!r}") from err
    if value < min_value or value > max_value:
        raise ConfigError(
            f"{var_name} deve estar entre {min_value} e {max_value}: {raw!r}"
        )
    return value


def _parse_non_empty_text(raw: str | None, default: str, var_name: str) -> str:
    if raw is None or not raw.strip():
        return default
    value = raw.strip()
    if "\x00" in value or len(value) > 128:
        raise ConfigError(f"{var_name} inválido.")
    return value


def _normalize_session_path(raw: str | None) -> Path:
    value = (raw or "sessions/share4all").strip()
    if not value or "\x00" in value:
        raise ConfigError("TELEGRAM_SESSION_PATH inválido.")
    if value.endswith(".session"):
        value = value[: -len(".session")]
    if not value:
        raise ConfigError("TELEGRAM_SESSION_PATH não pode ser vazio.")
    return Path(value)


def _parse_optional_session_string(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    candidate = raw.strip()
    try:
        StringSession(candidate)
    except ValueError as err:
        raise ConfigError(
            "TELEGRAM_SESSION_STRING inválido. Gere uma sessão válida com "
            "`uv run share4all login --export-string` ou deixe vazio para usar arquivo .session."
        ) from err
    return candidate


def _parse_optional_phone(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    spec = parse_peer_spec(raw)
    if spec.kind is not PeerSpecKind.PHONE or spec.phone is None:
        raise ConfigError(
            "TELEGRAM_PHONE deve estar em formato internacional iniciando com '+' "
            "(ex: +5511999999999)."
        )
    return spec.phone


def _resolve_alias_var(env: Mapping[str, str], primary: str, alias: str) -> str:
    primary_val = (env.get(primary) or "").strip()
    alias_val = (env.get(alias) or "").strip()
    if primary_val and alias_val:
        raise ConfigError(f"Defina apenas {primary} OU {alias}, não ambos.")
    resolved = primary_val or alias_val
    if not resolved:
        raise ConfigError(f"{primary} é obrigatório.")
    return resolved


def _parse_session_config(env: Mapping[str, str]) -> TelethonSessionConfig:
    return TelethonSessionConfig(
        session_path=_normalize_session_path(env.get("TELEGRAM_SESSION_PATH")),
        session_string=_parse_optional_session_string(env.get("TELEGRAM_SESSION_STRING")),
        device_model=_parse_non_empty_text(
            env.get("TELEGRAM_DEVICE_MODEL"), "Share4All", "TELEGRAM_DEVICE_MODEL"
        ),
        system_version=_parse_non_empty_text(
            env.get("TELEGRAM_SYSTEM_VERSION"), "MTProto", "TELEGRAM_SYSTEM_VERSION"
        ),
        app_version=_parse_non_empty_text(
            env.get("TELEGRAM_APP_VERSION"), "0.1.0", "TELEGRAM_APP_VERSION"
        ),
        lang_code=_parse_non_empty_text(
            env.get("TELEGRAM_LANG_CODE"), "pt", "TELEGRAM_LANG_CODE"
        ),
        system_lang_code=_parse_non_empty_text(
            env.get("TELEGRAM_SYSTEM_LANG_CODE"), "pt-BR", "TELEGRAM_SYSTEM_LANG_CODE"
        ),
        timeout=_parse_bounded_int(env.get("TELEGRAM_TIMEOUT"), "TELEGRAM_TIMEOUT", 10, 1, 300),
        request_retries=_parse_bounded_int(
            env.get("TELEGRAM_REQUEST_RETRIES"), "TELEGRAM_REQUEST_RETRIES", 5, 0, 50
        ),
        connection_retries=_parse_bounded_int(
            env.get("TELEGRAM_CONNECTION_RETRIES"), "TELEGRAM_CONNECTION_RETRIES", 5, 0, 50
        ),
        retry_delay=_parse_bounded_int(
            env.get("TELEGRAM_RETRY_DELAY"), "TELEGRAM_RETRY_DELAY", 1, 0, 60
        ),
        auto_reconnect=_parse_bool(
            env.get("TELEGRAM_AUTO_RECONNECT"), "TELEGRAM_AUTO_RECONNECT", True
        ),
        sequential_updates=_parse_bool(
            env.get("TELEGRAM_SEQUENTIAL_UPDATES"), "TELEGRAM_SEQUENTIAL_UPDATES", False
        ),
        flood_sleep_threshold=_parse_bounded_int(
            env.get("TELEGRAM_FLOOD_SLEEP_THRESHOLD"),
            "TELEGRAM_FLOOD_SLEEP_THRESHOLD",
            60,
            0,
            3600,
        ),
        use_ipv6=_parse_bool(env.get("TELEGRAM_USE_IPV6"), "TELEGRAM_USE_IPV6", False),
        catch_up=_parse_bool(env.get("TELEGRAM_CATCH_UP"), "TELEGRAM_CATCH_UP", False),
        entity_cache_limit=_parse_bounded_int(
            env.get("TELEGRAM_ENTITY_CACHE_LIMIT"),
            "TELEGRAM_ENTITY_CACHE_LIMIT",
            5000,
            100,
            500000,
        ),
    )


def load_credentials(
    env_file: Path | None = Path(".env"),
    environ: Mapping[str, str] | None = None,
) -> TelegramCredentials:
    """Load only MTProto authentication and Telethon session settings."""
    env = _read_env_mapping(env_file, environ)

    api_id = _parse_positive_int(env.get("TELEGRAM_API_ID"), "TELEGRAM_API_ID")
    api_hash = (env.get("TELEGRAM_API_HASH") or "").strip()
    if not api_hash or any(ch.isspace() for ch in api_hash):
        raise ConfigError("TELEGRAM_API_HASH é obrigatório e não pode conter espaços.")

    session = _parse_session_config(env)
    phone = _parse_optional_phone(env.get("TELEGRAM_PHONE"))

    log_level = (env.get("LOG_LEVEL") or "INFO").strip().upper()
    if log_level not in _VALID_LOG_LEVELS:
        allowed = ", ".join(sorted(_VALID_LOG_LEVELS))
        raise ConfigError(f"LOG_LEVEL inválido: {log_level!r}. Use um de: {allowed}")

    return TelegramCredentials(
        api_id=api_id,
        api_hash=api_hash,
        session=session,
        phone=phone,
        log_level=log_level,
    )


def load_config(
    env_file: Path | None = Path(".env"),
    environ: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load and validate full application configuration from `.env` and environment."""
    env = _read_env_mapping(env_file, environ)
    credentials = load_credentials(env_file=None, environ=env)

    raw_source = _resolve_alias_var(env, "SOURCE_CHAT", "SOURCE_CHATS")
    raw_targets = _resolve_alias_var(env, "TARGET_CHATS", "TARGET_CHAT")

    source_chat = parse_single_peer(raw_source, "SOURCE_CHAT")
    target_chats = parse_peer_list(raw_targets, "TARGET_CHATS")

    only_links = _parse_bool(env.get("ONLY_LINKS"), "ONLY_LINKS", default=True)
    drop_author = _parse_bool(env.get("DROP_AUTHOR"), "DROP_AUTHOR", default=True)
    only_own_messages = _parse_bool(
        env.get("ONLY_OWN_MESSAGES"), "ONLY_OWN_MESSAGES", default=False
    )
    forward_delay_seconds = _parse_bounded_float(
        env.get("FORWARD_DELAY_SECONDS"),
        "FORWARD_DELAY_SECONDS",
        default=0.5,
        min_value=0.0,
        max_value=300.0,
    )
    max_flood_wait_seconds = _parse_bounded_int(
        env.get("MAX_FLOOD_WAIT_SECONDS"),
        "MAX_FLOOD_WAIT_SECONDS",
        default=60,
        min_value=0,
        max_value=3600,
    )

    return AppConfig(
        credentials=credentials,
        source_chat=source_chat,
        target_chats=target_chats,
        only_links=only_links,
        drop_author=drop_author,
        only_own_messages=only_own_messages,
        forward_delay_seconds=forward_delay_seconds,
        max_flood_wait_seconds=max_flood_wait_seconds,
    )
