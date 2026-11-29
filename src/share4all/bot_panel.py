"""In-group Telegram Bot command handler and interactive inline button panel.

Strict authorization invariant: every command and button click is authorized
exclusively for `owner_user_id` (the authenticated personal MTProto account).
The Bot handles commands/UI inside the control group while the personal MTProto
client (`PeerDirectory` / `ForwardingEngine`) performs peer lookups and actual
message forwarding to private profiles, groups, and supergroups.
"""

from __future__ import annotations

import contextlib
import logging
import math
import re
import shlex
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any

from telethon import Button, errors, events, functions, types

from share4all.config import ConfigError, parse_bool_text, parse_peer_spec
from share4all.forwarder import (
    ForwardBatchResult,
    ForwardingEngine,
    ForwardStats,
    PendingConfirmation,
)
from share4all.peers import PeerDirectory, PeerResolutionError, ResolvedPeer
from share4all.storage import (
    ProfileRecord,
    ShareStore,
    StorageError,
    StoreSnapshot,
)

logger = logging.getLogger(__name__)

_CHATS_PAGE_SIZE = 8
_TARGETS_PAGE_SIZE = 8
_DELAY_PRESETS: tuple[float, ...] = (0.0, 0.5, 1.0, 2.0, 5.0)
_MAX_SEARCH_TOKENS = 64
_TELEGRAM_MAX_MESSAGE_LEN = 4096
_SAFE_MESSAGE_LEN = 4000
_WORD_JOINER = "\u2060"

_CONSECUTIVE_STAR_RE = re.compile(r"(?<=\*)(?=\*)")
_CONSECUTIVE_UNDERSCORE_RE = re.compile(r"(?<=_)(?=_)")
_CONSECUTIVE_TILDE_RE = re.compile(r"(?<=~)(?=~)")

BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("menu", "Abrir painel principal"),
    ("profiles", "Alternar entre perfis"),
    ("use", "Ativar perfil ou pausar"),
    ("newprofile", "Criar novo perfil"),
    ("delprofile", "Remover perfil"),
    ("add", "Adicionar destino(s) ao perfil"),
    ("remove", "Remover destino(s) do perfil"),
    ("targets", "Gerenciar destinos do perfil"),
    ("config", "Configurar opções do perfil"),
    ("chats", "Selecionar chats da sua conta"),
    ("check", "Validar origem e destinos"),
    ("status", "Estado atual e métricas da sessão"),
    ("pause", "Pausar encaminhamentos"),
    ("resume", "Retomar encaminhamentos"),
    ("setgroup", "Definir este grupo como controle"),
    ("help", "Lista de comandos"),
)

_KNOWN_COMMANDS: frozenset[str] = frozenset({"start", *(cmd for cmd, _ in BOT_COMMANDS)})


def _truncate(text: str, max_len: int = 26) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 1]}…"


def _code_span(text: str) -> str:
    """Wrap dynamic text in a Telethon Markdown inline-code span safely."""
    cleaned = " ".join(text.split()).replace("`", "'")
    return f"`{cleaned}`"


def _neutralize_md_delimiters(text: str) -> str:
    escaped = _CONSECUTIVE_STAR_RE.sub(_WORD_JOINER, text)
    escaped = _CONSECUTIVE_UNDERSCORE_RE.sub(_WORD_JOINER, escaped)
    escaped = _CONSECUTIVE_TILDE_RE.sub(_WORD_JOINER, escaped)
    return escaped.replace("](", f"]{_WORD_JOINER}(")


def _escape_md_text(text: str) -> str:
    """Escape dynamic plain text so it cannot break or inject Telethon Markdown."""
    cleaned = " ".join(text.split()).replace("`", "'")
    return _neutralize_md_delimiters(cleaned)


def _sanitize_error_md(text: str) -> str:
    """Preserve balanced intentional inline-code spans while blocking Markdown corruption."""
    cleaned = " ".join(text.split())
    if "```" in cleaned or cleaned.count("`") % 2 != 0:
        cleaned = cleaned.replace("`", "'")
    return _neutralize_md_delimiters(cleaned)


def _fit_telegram_message(
    header_lines: Sequence[str],
    body_lines: Sequence[str],
    footer_lines: Sequence[str] = (),
    *,
    max_len: int = _SAFE_MESSAGE_LEN,
) -> str:
    """Assemble lines while guaranteeing the result stays within Telegram's 4096-char limit."""
    budget = min(max_len, _TELEGRAM_MAX_MESSAGE_LEN)
    full = "\n".join((*header_lines, *body_lines, *footer_lines))
    if len(full) <= budget:
        return full

    kept_body: list[str] = []
    total_body = len(body_lines)
    for idx, line in enumerate(body_lines):
        remaining = total_body - (idx + 1)
        tail = [f"… (+{remaining} oculto(s))"] if remaining > 0 else []
        candidate = "\n".join((*header_lines, *kept_body, line, *tail, *footer_lines))
        if len(candidate) > budget:
            break
        kept_body.append(line)

    omitted = total_body - len(kept_body)
    tail = [f"… (+{omitted} oculto(s))"] if omitted > 0 else []
    assembled = "\n".join((*header_lines, *kept_body, *tail, *footer_lines))
    if len(assembled) <= _TELEGRAM_MAX_MESSAGE_LEN:
        return assembled
    return f"{assembled[: _TELEGRAM_MAX_MESSAGE_LEN - 1]}…"


def _split_target_tokens(raw_items: list[str]) -> list[str]:
    tokens: list[str] = []
    for item in raw_items:
        tokens.extend(part.strip() for part in item.split(",") if part.strip())
    return tokens


def _parse_command_text(raw_text: str) -> tuple[str, str | None, list[str]] | None:
    """Parse `/command[@botname] arg1 arg2` into `(command_lower, target_bot_lower, args)`."""
    stripped = raw_text.strip()
    if not stripped.startswith("/"):
        return None
    try:
        parts = shlex.split(stripped)
    except ValueError:
        parts = stripped.split()
    if not parts:
        return None
    head = parts[0][1:]
    target_bot: str | None = None
    if "@" in head:
        head, raw_bot = head.split("@", 1)
        cleaned_bot = raw_bot.strip().lower()
        target_bot = cleaned_bot or None
    command = head.strip().lower()
    if not command:
        return None
    return command, target_bot, parts[1:]


def _extract_profile_flag(args: list[str]) -> tuple[str | None, list[str]]:
    """Support optional `-p <profile_name>` prefix in commands like `/add -p tech 123`."""
    if args and args[0] in {"-p", "--profile"}:
        if len(args) < 2 or not args[1].strip():
            raise ConfigError("Informe o nome do perfil após `-p`.")
        return args[1], args[2:]
    return None, args


def _toggle_dot(value: bool) -> str:
    return "🟢" if value else "⚪"


def _format_system_status(snapshot: StoreSnapshot) -> str:
    if snapshot.paused:
        return "⏸ Pausado"
    if snapshot.active_profile is None:
        return "⚪ Inativo"
    return "🟢 Ativo"


def _kind_tag(kind_label: str) -> str:
    mapping = {
        "Perfil": "P",
        "Bot": "BOT",
        "Grupo": "G",
        "Supergrupo": "SG",
        "Canal": "C",
        "Mensagens Salvas": "MS",
    }
    return mapping.get(kind_label, kind_label[:2].upper())


def _format_peer_line(
    *,
    title: str,
    username: str | None,
    kind_label: str,
    privacy_label: str,
    peer_id: int,
) -> str:
    cleaned_title = _escape_md_text(title)
    handle = f" (@{_escape_md_text(username)})" if username else ""
    return f"{cleaned_title}{handle} · {kind_label} {privacy_label} · {_code_span(str(peer_id))}"


def _format_active_rules(profile: ProfileRecord) -> str:
    opts = profile.options
    enabled: list[str] = []
    if opts.ignore_links:
        enabled.append("`Ignorar links`")
    if opts.ignore_bots:
        enabled.append("`Ignorar bots`")
    if opts.drop_author:
        enabled.append("`Ocultar autor`")
    if opts.only_own_messages:
        enabled.append("`Só minhas`")
    if opts.confirm_before_forward:
        enabled.append("`Confirmar`")
    return " · ".join(enabled) if enabled else "__Nenhuma regra ativa__"


def _format_skip_reason(reason: str) -> str:
    mapping = {
        "message_deleted": "mensagem apagada antes da confirmação",
        "link_ignored": "mensagem contém link com Ignorar links ativo",
    }
    return mapping.get(reason, reason)


def _help_text() -> str:
    lines = [
        "**Share4All** · Comandos",
        "",
        "**Perfis**",
        "• `/menu` · `/profiles` — Painel principal",
        "• `/newprofile <nome>` — Criar perfil",
        "• `/delprofile <nome>` — Remover perfil",
        "• `/use <nome|off>` — Ativar perfil ou pausar",
        "",
        "**Destinos**",
        "• `/chats [-p perfil] [busca]` — Adicionar/remover chats com 1 toque",
        "• `/add [-p perfil] <id/@user/link>` — Adicionar destino(s)",
        "• `/remove [-p perfil] <id/@user>` — Remover destino(s)",
        "• `/targets [perfil]` — Listar e remover destinos",
        "",
        "**Opções & Controle**",
        (
            "• `/config [-p perfil] [chave valor]` — Ajustar opções (`ignore_links`, "
            "`ignore_bots`, `drop_author`, `only_own`, `confirm`, `delay`, `max_flood`)"
        ),
        "• `/check [perfil]` — Validar origem e destinos",
        "• `/status` — Estado e métricas da sessão",
        "• `/pause` · `/resume` — Pausar ou retomar envios",
        "• `/setgroup` — Definir este grupo como controle",
    ]
    return "\n".join(lines)


def render_main_panel(snapshot: StoreSnapshot) -> tuple[str, list[list[Any]]]:
    """Render the main profile selector panel text and inline keyboard buttons."""
    active = snapshot.active_profile
    header_status = _format_system_status(snapshot)

    source_value = (
        _code_span(snapshot.source_chat.title)
        if snapshot.source_chat is not None
        else "__não definido__ (`/setgroup`)"
    )

    lines = [
        f"**Share4All** · {header_status}",
        "",
        f"**Grupo:** {source_value}",
    ]
    if active is not None:
        target_count = len(active.targets)
        delay_str = f"{active.options.forward_delay_seconds:g}s"
        lines.append(
            f"**Perfil:** {_code_span(active.name)} · {target_count} destino(s) · `{delay_str}`"
        )
        lines.append(f"**Regras:** {_format_active_rules(active)}")
    else:
        lines.append("**Perfil:** __nenhum selecionado__")

    if snapshot.profiles:
        lines.append("\n__Selecione um perfil abaixo:__")
    else:
        lines.append("\n__Crie o primeiro perfil com__ `/newprofile <nome>`.")

    buttons: list[list[Any]] = []
    row: list[Any] = []
    for profile in snapshot.profiles:
        is_active = snapshot.active_profile_id == profile.id
        marker = "⏸ " if (is_active and snapshot.paused) else ("● " if is_active else "○ ")
        label = f"{marker}{_truncate(profile.name, 16)} ({len(profile.targets)})"
        row.append(Button.inline(label, data=f"u:{profile.id}".encode()))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    pause_label = "▶ Retomar" if snapshot.paused else "⏸ Pausar"
    if active is not None:
        buttons.append(
            [
                Button.inline(
                    f"Destinos ({len(active.targets)})",
                    data=f"t:{active.id}:0".encode(),
                ),
                Button.inline("Opções", data=f"c:{active.id}".encode()),
            ]
        )
        buttons.append(
            [
                Button.inline("Chats da conta", data=f"ch:{active.id}:0:0".encode()),
                Button.inline("Validar", data=f"ck:{active.id}".encode()),
            ]
        )
        buttons.append(
            [
                Button.inline(pause_label, data=b"ps"),
                Button.inline("Atualizar", data=b"rf"),
            ]
        )
    else:
        buttons.append([Button.inline("Atualizar", data=b"rf")])

    return "\n".join(lines), buttons


def render_targets_panel(
    profile: ProfileRecord,
    *,
    page: int = 0,
) -> tuple[str, list[list[Any]]]:
    """Render paginated destinations for a profile with per-item remove buttons."""
    total = len(profile.targets)
    total_pages = max(1, math.ceil(total / _TARGETS_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    start = page * _TARGETS_PAGE_SIZE
    slice_items = profile.targets[start : start + _TARGETS_PAGE_SIZE]

    page_hint = f" · Pág. {page + 1}/{total_pages}" if total_pages > 1 else ""
    lines = [
        f"**Destinos** · {_code_span(profile.name)} ({total}{page_hint})",
    ]
    if not slice_items:
        lines.append("\nNenhum destino configurado neste perfil.")
        lines.append("__Use__ `/add <id/@user/link>` __ou toque em **Chats da conta**.__")
    else:
        lines.append("")
        for idx, target in enumerate(slice_items, start=start + 1):
            summary = _format_peer_line(
                title=target.title,
                username=target.username,
                kind_label=target.kind,
                privacy_label=target.privacy_label,
                peer_id=target.peer_id,
            )
            lines.append(f"{idx}. {summary}")
        lines.append("\n__Toque em um destino abaixo para remover.__")

    buttons: list[list[Any]] = []
    for target in slice_items:
        buttons.append(
            [
                Button.inline(
                    f"✕ {_truncate(target.title, 28)}",
                    data=f"rm:{profile.id}:{target.id}:{page}".encode(),
                )
            ]
        )

    nav: list[Any] = []
    if page > 0:
        nav.append(Button.inline("← Anterior", data=f"t:{profile.id}:{page - 1}".encode()))
    if page < total_pages - 1:
        nav.append(Button.inline("Próxima →", data=f"t:{profile.id}:{page + 1}".encode()))
    if nav:
        buttons.append(nav)

    buttons.append(
        [
            Button.inline("Chats da conta", data=f"ch:{profile.id}:0:0".encode()),
            Button.inline("← Painel", data=b"m"),
        ]
    )
    return "\n".join(lines), buttons


def render_options_panel(profile: ProfileRecord) -> tuple[str, list[list[Any]]]:
    """Render per-profile forwarding options with compact 2-column toggle buttons."""
    opts = profile.options
    lines = [
        f"**Opções** · {_code_span(profile.name)}",
        "",
        "🟢 Ativo · ⚪ Desativado",
        (
            f"**Delay:** `{opts.forward_delay_seconds:g}s` · "
            f"**FloodWait máx.:** `{opts.max_flood_wait_seconds}s`"
        ),
        "",
        "__Toque para alternar ou use__ `/config <chave> <valor>`.",
    ]
    buttons = [
        [
            Button.inline(
                f"{_toggle_dot(opts.ignore_links)} Ignorar links",
                data=f"tg:{profile.id}:il".encode(),
            ),
            Button.inline(
                f"{_toggle_dot(opts.ignore_bots)} Ignorar bots",
                data=f"tg:{profile.id}:ib".encode(),
            ),
        ],
        [
            Button.inline(
                f"{_toggle_dot(opts.drop_author)} Ocultar autor",
                data=f"tg:{profile.id}:da".encode(),
            ),
            Button.inline(
                f"{_toggle_dot(opts.only_own_messages)} Só minhas",
                data=f"tg:{profile.id}:oo".encode(),
            ),
        ],
        [
            Button.inline(
                f"{_toggle_dot(opts.confirm_before_forward)} Confirmar",
                data=f"tg:{profile.id}:cf".encode(),
            ),
            Button.inline(
                f"⏱ Delay: {opts.forward_delay_seconds:g}s",
                data=f"dl:{profile.id}".encode(),
            ),
        ],
        [Button.inline("← Painel", data=b"m")],
    ]
    return "\n".join(lines), buttons


def render_confirmation_prompt(pending: PendingConfirmation) -> tuple[str, list[list[Any]]]:
    """Render the in-group confirmation prompt allowing edits before forwarding."""
    item_label = (
        f"Álbum ({len(pending.message_ids)} itens)"
        if len(pending.message_ids) > 1
        else "Mensagem"
    )
    lines = [
        f"**Confirmar envio** · {_code_span(pending.profile_name)}",
        f"{item_label} → **{pending.target_count}** destino(s)",
        "__Você pode editar sua mensagem antes de confirmar.__",
    ]
    buttons = [
        [
            Button.inline("✓ Enviar", data=f"cf:{pending.token}".encode()),
            Button.inline("✕ Cancelar", data=f"cx:{pending.token}".encode()),
        ]
    ]
    return "\n".join(lines), buttons


def render_chats_browser(
    *,
    profile: ProfileRecord,
    dialogs: list[ResolvedPeer],
    source_peer_id: int | None,
    page: int,
    search_token: int,
    search_query: str | None,
) -> tuple[str, list[list[Any]]]:
    """Render paginated account dialogs with 1-tap toggle into the target profile."""
    eligible = [peer for peer in dialogs if peer.peer_id != source_peer_id]
    total = len(eligible)
    total_pages = max(1, math.ceil(total / _CHATS_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    start = page * _CHATS_PAGE_SIZE
    slice_items = eligible[start : start + _CHATS_PAGE_SIZE]
    member_ids = {target.peer_id for target in profile.targets}

    filter_suffix = f" · busca: {_code_span(search_query)}" if search_query else ""
    lines = [
        f"**Chats da conta** · {_code_span(profile.name)}",
        f"Pág. {page + 1}/{total_pages} · {total} chat(s){filter_suffix}",
        "",
        "🟢 No perfil · ⚪ Fora",
        "__Toque para adicionar ou remover.__",
    ]
    if not slice_items:
        lines.append("\nNenhum chat encontrado.")

    buttons: list[list[Any]] = []
    for peer in slice_items:
        in_profile = peer.peer_id in member_ids
        icon = _toggle_dot(in_profile)
        tag = f"[{_kind_tag(peer.kind.value)}]"
        label = f"{icon} {tag} {_truncate(peer.title, 24)}"
        payload = f"ac:{profile.id}:{peer.peer_id}:{page}:{search_token}".encode()
        buttons.append([Button.inline(label, data=payload)])

    nav: list[Any] = []
    if page > 0:
        nav.append(
            Button.inline("← Anterior", data=f"ch:{profile.id}:{page - 1}:{search_token}".encode())
        )
    if page < total_pages - 1:
        nav.append(
            Button.inline("Próxima →", data=f"ch:{profile.id}:{page + 1}:{search_token}".encode())
        )
    if nav:
        buttons.append(nav)

    buttons.append(
        [
            Button.inline(f"Destinos ({len(profile.targets)})", data=f"t:{profile.id}:0".encode()),
            Button.inline("← Painel", data=b"m"),
        ]
    )
    return "\n".join(lines), buttons


class BotControlPanel:
    """Telethon Bot controller exposing Share4All commands and buttons in the group."""

    def __init__(
        self,
        *,
        bot_client: Any,
        store: ShareStore,
        peers: PeerDirectory,
        owner_user_id: int,
        bot_username: str | None = None,
        stats_provider: Any = None,
        engine: ForwardingEngine | None = None,
    ) -> None:
        self._bot = bot_client
        self._store = store
        self._peers = peers
        self._owner_user_id = owner_user_id
        self._bot_username = bot_username.lstrip("@").lower() if bot_username else None
        self._stats_provider = stats_provider
        self._engine = engine
        self._search_tokens: OrderedDict[int, str] = OrderedDict()
        self._next_token = 1

    def set_stats_provider(self, provider: Any) -> None:
        """Attach a callable returning live `ForwardStats` for `/status`."""
        self._stats_provider = provider

    def attach_engine(self, engine: ForwardingEngine) -> None:
        """Attach the forwarding engine for stats and confirmation callbacks."""
        self._engine = engine
        self._stats_provider = lambda: engine.stats

    def register_handlers(self) -> None:
        """Attach slash-command and inline CallbackQuery handlers to the bot client."""
        self._bot.add_event_handler(self._on_message, events.NewMessage())
        self._bot.add_event_handler(self._on_callback, events.CallbackQuery())

    async def register_bot_commands(self) -> None:
        """Publish slash commands to Telegram's `/` autocomplete menu."""
        commands = [types.BotCommand(command=cmd, description=desc) for cmd, desc in BOT_COMMANDS]
        try:
            await self._bot(
                functions.bots.SetBotCommandsRequest(
                    scope=types.BotCommandScopeDefault(),
                    lang_code="",
                    commands=commands,
                )
            )
        except errors.RPCError as err:
            logger.warning("Não foi possível registrar menu de comandos do bot: %s", err)

    async def send_startup_panel(self) -> None:
        """Optionally notify the configured control group with a fresh profile panel."""
        source = self._store.get_source_chat()
        if source is None:
            return
        text, buttons = render_main_panel(self._store.snapshot())
        try:
            await self._bot.send_message(source.peer_id, text, buttons=buttons)
        except errors.RPCError as err:
            logger.warning(
                "Não foi possível enviar painel inicial no grupo %s "
                "(verifique se o bot foi adicionado ao grupo): %s",
                source.peer_id,
                err,
            )

    @staticmethod
    def _format_delivery_summary(profile_name: str, result: ForwardBatchResult) -> str:
        total = len(result.deliveries)
        if result.failed_count == 0:
            return (
                f"✓ {_code_span(profile_name)} · Encaminhado para "
                f"**{result.succeeded_count}/{total}** destino(s)."
            )
        failed_names = ", ".join(
            f"{_escape_md_text(item.target.title)} ({_escape_md_text(item.error or 'erro')})"
            for item in result.deliveries
            if not item.ok
        )
        icon = "✕" if result.succeeded_count == 0 else "⚠"
        return (
            f"{icon} {_code_span(profile_name)} · **{result.succeeded_count}/{total}** "
            f"entregue(s) · Falhas: {_truncate(failed_names, 220)}"
        )

    async def notify_delivery(
        self,
        profile: ProfileRecord,
        result: ForwardBatchResult,
    ) -> None:
        """Post a concise 1-line delivery summary in the control group after forwarding."""
        if not result.deliveries:
            return
        reply_to = result.message_ids[0] if result.message_ids else None
        text = self._format_delivery_summary(profile.name, result)
        await self._bot.send_message(result.source_chat_id, text, reply_to=reply_to)

    async def request_confirmation(self, pending: PendingConfirmation) -> None:
        """Post an inline confirmation prompt replying to the user's pending message."""
        text, buttons = render_confirmation_prompt(pending)
        reply_to = pending.message_ids[0] if pending.message_ids else None
        await self._bot.send_message(
            pending.source_chat_id,
            text,
            buttons=buttons,
            reply_to=reply_to,
        )

    def _register_search_query(self, query: str | None) -> int:
        if not query:
            return 0
        token = self._next_token
        self._next_token += 1
        self._search_tokens[token] = query
        while len(self._search_tokens) > _MAX_SEARCH_TOKENS:
            self._search_tokens.popitem(last=False)
        return token

    def _is_authorized_chat(self, chat_id: int | None) -> bool:
        if chat_id is None:
            return False
        source = self._store.get_source_chat()
        if source is None:
            return False
        return chat_id == source.peer_id

    async def _on_message(self, event: Any) -> None:
        sender_id = getattr(event, "sender_id", None)
        if sender_id != self._owner_user_id:
            return

        raw_text = getattr(event, "raw_text", None) or ""
        parsed = _parse_command_text(raw_text)
        if parsed is None:
            return
        command, target_bot, args = parsed
        if (
            target_bot is not None
            and self._bot_username is not None
            and target_bot != self._bot_username
        ):
            return
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            return

        if command != "setgroup" and not self._is_authorized_chat(int(chat_id)):
            if command in _KNOWN_COMMANDS and self._store.get_source_chat() is None:
                await event.reply(
                    "Nenhum grupo de controle definido ainda. "
                    "Envie `/setgroup` dentro do grupo de controle desejado."
                )
            return

        try:
            if command == "setgroup":
                await self._handle_setgroup(event, int(chat_id))
            else:
                await self._dispatch_command(event, command, args)
        except (ConfigError, StorageError, PeerResolutionError) as err:
            await event.reply(f"✕ {_sanitize_error_md(str(err))}")
        except errors.RPCError as err:
            await event.reply(f"✕ Erro do Telegram: {_escape_md_text(str(err))}")

    async def _dispatch_command(self, event: Any, command: str, args: list[str]) -> None:
        if command in {"start", "help"}:
            await event.reply(_help_text(), buttons=[[Button.inline("Abrir painel", data=b"m")]])
            return
        if command in {"menu", "profiles"}:
            text, buttons = render_main_panel(self._store.snapshot())
            await event.reply(text, buttons=buttons)
            return
        if command == "newprofile":
            await self._cmd_newprofile(event, args)
            return
        if command == "delprofile":
            await self._cmd_delprofile(event, args)
            return
        if command == "use":
            await self._cmd_use(event, args)
            return
        if command == "pause":
            self._store.set_paused(True)
            text, buttons = render_main_panel(self._store.snapshot())
            await event.reply(f"⏸ Encaminhamento pausado.\n\n{text}", buttons=buttons)
            return
        if command == "resume":
            self._store.set_paused(False)
            snap = self._store.snapshot()
            text, buttons = render_main_panel(snap)
            notice = (
                "▶ Encaminhamento retomado."
                if snap.active_profile is not None
                else "▶ Pausa removida (selecione um perfil para ativar envios)."
            )
            await event.reply(f"{notice}\n\n{text}", buttons=buttons)
            return
        if command == "add":
            await self._cmd_add(event, args)
            return
        if command == "remove":
            await self._cmd_remove(event, args)
            return
        if command == "targets":
            await self._cmd_targets(event, args)
            return
        if command == "config":
            await self._cmd_config(event, args)
            return
        if command == "chats":
            await self._cmd_chats(event, args)
            return
        if command == "check":
            await self._cmd_check(event, args)
            return
        if command == "status":
            await self._cmd_status(event)
            return

    def _resolve_target_profile(self, explicit_name: str | None) -> ProfileRecord:
        if explicit_name:
            profile = self._store.get_profile_by_name(explicit_name)
            if profile is None:
                raise StorageError(f"Perfil {explicit_name!r} não encontrado.")
            return profile
        active = self._store.get_active_profile()
        if active is None:
            raise StorageError(
                "Nenhum perfil ativo. Crie um com `/newprofile <nome>` ou selecione no `/menu`."
            )
        return active

    async def _handle_setgroup(self, event: Any, chat_id: int) -> None:
        if chat_id > 0:
            await event.reply(
                "✕ Execute `/setgroup` dentro de um grupo/supergrupo, não no privado."
            )
            return
        resolved = await self._peers.resolve_peer_id(chat_id, use_cached=False)
        self._store.set_source_chat(
            peer_id=resolved.peer_id,
            raw_spec=str(resolved.peer_id),
            title=resolved.title,
        )
        text, buttons = render_main_panel(self._store.snapshot())
        await event.reply(
            f"✓ Grupo remetente definido para {_code_span(resolved.title)}.\n\n{text}",
            buttons=buttons,
        )

    async def _cmd_newprofile(self, event: Any, args: list[str]) -> None:
        if len(args) != 1:
            await event.reply("Uso: `/newprofile <nome>` (ex.: `/newprofile amigos`)")
            return
        profile = self._store.create_profile(args[0])
        text, buttons = render_main_panel(self._store.snapshot())
        await event.reply(
            f"✓ Perfil {_code_span(profile.name)} criado.\n\n{text}",
            buttons=buttons,
        )

    async def _cmd_delprofile(self, event: Any, args: list[str]) -> None:
        if len(args) != 1:
            await event.reply("Uso: `/delprofile <nome>`")
            return
        removed = self._store.delete_profile_by_name(args[0])
        text, buttons = render_main_panel(self._store.snapshot())
        await event.reply(
            f"✓ Perfil {_code_span(removed.name)} removido.\n\n{text}",
            buttons=buttons,
        )

    async def _cmd_use(self, event: Any, args: list[str]) -> None:
        if not args:
            text, buttons = render_main_panel(self._store.snapshot())
            await event.reply(text, buttons=buttons)
            return
        if len(args) != 1:
            await event.reply("Uso: `/use <nome|off>`")
            return
        target = args[0].strip()
        if target.lower() in {"off", "none", "pause", "pausar"}:
            self._store.set_paused(True)
            text, buttons = render_main_panel(self._store.snapshot())
            await event.reply(f"⏸ Encaminhamento pausado.\n\n{text}", buttons=buttons)
            return
        profile = self._store.set_active_profile_by_name(target)
        text, buttons = render_main_panel(self._store.snapshot())
        await event.reply(
            f"✓ Perfil ativo: {_code_span(profile.name)}.\n\n{text}",
            buttons=buttons,
        )

    async def _cmd_add(self, event: Any, args: list[str]) -> None:
        profile_name, raw_items = _extract_profile_flag(args)
        tokens = _split_target_tokens(raw_items)
        if not tokens:
            await event.reply(
                "Uso: `/add <id/@user/link ...>` ou `/add -p <perfil> <id/@user/link ...>`"
            )
            return
        profile = self._resolve_target_profile(profile_name)

        added_lines: list[str] = []
        error_lines: list[str] = []
        for token in tokens:
            try:
                spec = parse_peer_spec(token)
                resolved = await self._peers.resolve(spec)
                record, created = self._store.add_target(
                    profile.id,
                    peer_id=resolved.peer_id,
                    raw_spec=spec.raw,
                    title=resolved.title,
                    kind=resolved.kind.value,
                    is_public=resolved.is_public,
                    username=resolved.username,
                )
                verb = "Adicionado" if created else "Atualizado"
                summary = _format_peer_line(
                    title=record.title,
                    username=record.username,
                    kind_label=record.kind,
                    privacy_label=record.privacy_label,
                    peer_id=record.peer_id,
                )
                added_lines.append(f"• {verb}: {summary}")
            except (ConfigError, StorageError, PeerResolutionError) as err:
                error_lines.append(f"• {_code_span(token)}: {_sanitize_error_md(str(err))}")

        header = (
            f"**Destinos atualizados** · {_code_span(profile.name)}"
            if added_lines
            else f"**Nenhum destino adicionado** · {_code_span(profile.name)}"
        )
        body_lines: list[str] = []
        if added_lines:
            body_lines.append("")
            body_lines.extend(added_lines)
        if error_lines:
            body_lines.append("\n**Erros**")
            body_lines.extend(error_lines)
        refreshed = self._require_profile_by_id(profile.id)
        await event.reply(
            _fit_telegram_message([header], body_lines),
            buttons=[
                [
                    Button.inline(
                        f"Destinos ({len(refreshed.targets)})",
                        data=f"t:{profile.id}:0".encode(),
                    ),
                    Button.inline("← Painel", data=b"m"),
                ]
            ],
        )

    async def _cmd_remove(self, event: Any, args: list[str]) -> None:
        profile_name, raw_queries = _extract_profile_flag(args)
        queries = _split_target_tokens(raw_queries)
        if not queries:
            await event.reply(
                "Uso: `/remove <id/@user ...>` ou `/remove -p <perfil> <id/@user ...>`"
            )
            return
        profile = self._resolve_target_profile(profile_name)
        removed: list[str] = []
        missing: list[str] = []
        seen_queries: set[str] = set()
        for query in queries:
            norm_query = query.lower()
            if norm_query in seen_queries:
                continue
            seen_queries.add(norm_query)
            match = self._store.find_target_in_profile(profile.id, query)
            if match is None:
                missing.append(_code_span(query))
                continue
            self._store.remove_target_by_id(profile.id, match.id)
            removed.append(
                _format_peer_line(
                    title=match.title,
                    username=match.username,
                    kind_label=match.kind,
                    privacy_label=match.privacy_label,
                    peer_id=match.peer_id,
                )
            )

        if removed:
            header_lines = [f"✓ Removido(s) de {_code_span(profile.name)}:"]
            body_lines = [f"• {r}" for r in removed]
            footer_lines = (
                ["", f"⚠ Não encontrado(s): {', '.join(missing)}"] if missing else []
            )
            reply_text = _fit_telegram_message(header_lines, body_lines, footer_lines)
        else:
            header_lines = [f"⚠ **Nenhum destino removido** · {_code_span(profile.name)}"]
            body_lines = ["", f"Não encontrado(s): {', '.join(missing)}"]
            reply_text = _fit_telegram_message(header_lines, body_lines)

        refreshed = self._require_profile_by_id(profile.id)
        await event.reply(
            reply_text,
            buttons=[
                [
                    Button.inline(
                        f"Destinos ({len(refreshed.targets)})",
                        data=f"t:{profile.id}:0".encode(),
                    ),
                    Button.inline("← Painel", data=b"m"),
                ]
            ],
        )

    def _parse_optional_profile_arg(self, args: list[str], usage: str) -> str | None:
        profile_name, rest = _extract_profile_flag(args)
        if profile_name is not None:
            if rest:
                raise ConfigError(f"Uso: {usage}")
            return profile_name
        if len(rest) > 1:
            raise ConfigError(f"Uso: {usage}")
        return rest[0] if rest else None

    async def _cmd_targets(self, event: Any, args: list[str]) -> None:
        profile_name = self._parse_optional_profile_arg(args, "`/targets [perfil]`")
        profile = self._resolve_target_profile(profile_name)
        text, buttons = render_targets_panel(profile, page=0)
        await event.reply(text, buttons=buttons)

    async def _cmd_config(self, event: Any, args: list[str]) -> None:
        profile_name, rest = _extract_profile_flag(args)
        profile = self._resolve_target_profile(profile_name)
        if not rest:
            text, buttons = render_options_panel(profile)
            await event.reply(text, buttons=buttons)
            return
        if len(rest) != 2:
            await event.reply(
                "Uso: `/config [-p perfil]` ou `/config [-p perfil] "
                "<ignore_links|ignore_bots|drop_author|only_own|confirm|delay|max_flood> <valor>`"
            )
            return

        key, raw_val = rest[0].strip().lower(), rest[1].strip()
        updated = self._apply_option_update(profile.id, key, raw_val)
        text, buttons = render_options_panel(updated)
        await event.reply(f"✓ Opção {_code_span(key)} atualizada.\n\n{text}", buttons=buttons)

    def _apply_option_update(self, profile_id: int, key: str, raw_val: str) -> ProfileRecord:
        if key in {"ignore_links", "ignorar_links", "no_links"}:
            return self._store.update_profile_options(
                profile_id, ignore_links=parse_bool_text(raw_val, "ignore_links")
            )
        if key in {"drop_author", "ocultar_autor"}:
            return self._store.update_profile_options(
                profile_id, drop_author=parse_bool_text(raw_val, "drop_author")
            )
        if key in {"only_own", "only_own_messages"}:
            return self._store.update_profile_options(
                profile_id, only_own_messages=parse_bool_text(raw_val, "only_own")
            )
        if key in {"ignore_bots", "ignorar_bots", "no_bots"}:
            return self._store.update_profile_options(
                profile_id, ignore_bots=parse_bool_text(raw_val, "ignore_bots")
            )
        if key in {"confirm", "confirm_before_forward", "confirmar"}:
            return self._store.update_profile_options(
                profile_id, confirm_before_forward=parse_bool_text(raw_val, "confirm")
            )
        if key in {"delay", "forward_delay_seconds"}:
            try:
                delay = float(raw_val)
            except ValueError as err:
                raise ConfigError(f"delay inválido: {raw_val!r}") from err
            return self._store.update_profile_options(profile_id, forward_delay_seconds=delay)
        if key in {"max_flood", "max_flood_wait_seconds"}:
            try:
                max_flood = int(raw_val)
            except ValueError as err:
                raise ConfigError(f"max_flood inválido: {raw_val!r}") from err
            return self._store.update_profile_options(profile_id, max_flood_wait_seconds=max_flood)
        raise ConfigError(
            f"Opção desconhecida: {key!r}. Use: ignore_links, ignore_bots, "
            "drop_author, only_own, confirm, delay, max_flood."
        )

    async def _cmd_chats(self, event: Any, args: list[str]) -> None:
        profile_name, rest = _extract_profile_flag(args)
        profile = self._resolve_target_profile(profile_name)
        query = " ".join(rest).strip() or None
        token = self._register_search_query(query)
        dialogs = await self._peers.list_dialogs(search=query)
        source = self._store.get_source_chat()
        text, buttons = render_chats_browser(
            profile=profile,
            dialogs=dialogs,
            source_peer_id=source.peer_id if source else None,
            page=0,
            search_token=token,
            search_query=query,
        )
        await event.reply(text, buttons=buttons)

    async def _build_check_report(self, profile: ProfileRecord) -> str:
        source = self._store.get_source_chat()
        header_lines = [f"**Validação** · {_code_span(profile.name)}", "", "**Origem**"]
        if source is None:
            header_lines.append("✕ Grupo de controle não configurado (`/setgroup`).")
            return "\n".join(header_lines)

        warmed_on_miss = False

        async def _resolve_live(peer_id: int) -> ResolvedPeer:
            nonlocal warmed_on_miss
            try:
                return await self._peers.resolve_peer_id(
                    peer_id,
                    use_cached=False,
                    refresh_on_miss=False,
                )
            except PeerResolutionError:
                if warmed_on_miss:
                    raise
                warmed_on_miss = True
                return await self._peers.resolve_peer_id(
                    peer_id,
                    use_cached=False,
                    refresh_on_miss=True,
                )

        try:
            resolved_src = await _resolve_live(source.peer_id)
            header_lines.append(
                "✓ "
                + _format_peer_line(
                    title=resolved_src.title,
                    username=resolved_src.username,
                    kind_label=resolved_src.kind.value,
                    privacy_label=resolved_src.privacy_label,
                    peer_id=resolved_src.peer_id,
                )
            )
            if self._peers.has_noforwards(resolved_src.peer_id):
                header_lines.append("⚠ O grupo de controle possui `noforwards` ativado.")
        except PeerResolutionError as err:
            header_lines.append(
                f"✕ Origem ({_code_span(str(source.peer_id))}): {_sanitize_error_md(str(err))}"
            )

        if not profile.targets:
            header_lines.append("\n⚠ Nenhum destino configurado neste perfil.")
            return "\n".join(header_lines)

        header_lines.append(f"\n**Destinos ({len(profile.targets)})**")
        target_lines: list[str] = []
        ok_count = 0
        for target in profile.targets:
            try:
                resolved_t = await _resolve_live(target.peer_id)
                ok_count += 1
                target_lines.append(
                    "✓ "
                    + _format_peer_line(
                        title=resolved_t.title,
                        username=resolved_t.username,
                        kind_label=resolved_t.kind.value,
                        privacy_label=resolved_t.privacy_label,
                        peer_id=resolved_t.peer_id,
                    )
                )
            except PeerResolutionError as err:
                target_lines.append(
                    f"✕ {_escape_md_text(target.title)} ({_code_span(str(target.peer_id))}): "
                    f"{_sanitize_error_md(str(err))}"
                )

        footer_lines = [f"\n**Resumo:** `{ok_count}/{len(profile.targets)}` válido(s)."]
        return _fit_telegram_message(header_lines, target_lines, footer_lines)

    async def _cmd_check(self, event: Any, args: list[str]) -> None:
        profile_name = self._parse_optional_profile_arg(args, "`/check [perfil]`")
        profile = self._resolve_target_profile(profile_name)
        report = await self._build_check_report(profile)
        await event.reply(report, buttons=[[Button.inline("← Painel", data=b"m")]])

    async def _cmd_status(self, event: Any) -> None:
        snap = self._store.snapshot()
        stats: ForwardStats | None = self._stats_provider() if self._stats_provider else None
        active = snap.active_profile
        source_title = (
            _code_span(snap.source_chat.title) if snap.source_chat else "__não definido__"
        )
        state_label = _format_system_status(snap)
        active_label = (
            f"{_code_span(active.name)} ({len(active.targets)} destino(s))"
            if active is not None
            else "__nenhum__"
        )
        lines = [
            "**Share4All** · Status",
            "",
            f"• **Estado:** {state_label}",
            f"• **Grupo:** {source_title}",
            f"• **Perfil ativo:** {active_label}",
            f"• **Perfis:** {len(snap.profiles)} cadastrado(s)",
        ]
        if stats is not None:
            lines.append(
                f"• **Sessão:** {stats.batches_forwarded} envio(s) · "
                f"{stats.deliveries_succeeded} entregue(s) · {stats.deliveries_failed} falha(s)"
            )
            if stats.last_profile_name and stats.last_summary:
                lines.append(
                    f"• **Último envio:** {_code_span(stats.last_profile_name)} "
                    f"({stats.last_summary})"
                )
        await event.reply("\n".join(lines), buttons=[[Button.inline("Abrir painel", data=b"m")]])

    # ------------------------------------------------------------------
    # Inline Button Callback Router
    # ------------------------------------------------------------------

    async def _on_callback(self, event: Any) -> None:
        sender_id = getattr(event, "sender_id", None)
        if sender_id != self._owner_user_id:
            await event.answer("Acesso restrito ao dono da conta.", alert=True)
            return

        chat_id = getattr(event, "chat_id", None)
        if not self._is_authorized_chat(int(chat_id) if chat_id is not None else None):
            await event.answer("Este painel não pertence ao grupo de controle ativo.", alert=True)
            return

        raw_data = getattr(event, "data", b"")
        data = (
            raw_data.decode("utf-8", errors="ignore")
            if isinstance(raw_data, bytes)
            else str(raw_data)
        )
        parts = data.split(":")
        action = parts[0] if parts else ""

        try:
            await self._dispatch_callback(event, action, parts)
        except (ConfigError, StorageError, PeerResolutionError) as err:
            with contextlib.suppress(errors.RPCError):
                await event.answer(str(err)[:190], alert=True)
        except errors.MessageNotModifiedError:
            with contextlib.suppress(errors.RPCError):
                await event.answer()
        except errors.RPCError as err:
            logger.exception("Erro RPC ao processar botão %r", data)
            with contextlib.suppress(errors.RPCError):
                await event.answer(f"Erro Telegram: {err}"[:190], alert=True)
        except Exception as err:
            logger.exception("Erro inesperado ao processar botão %r", data)
            with contextlib.suppress(errors.RPCError):
                await event.answer(f"Erro inesperado: {err}"[:190], alert=True)

    async def _safe_edit(
        self,
        event: Any,
        text: str,
        buttons: list[list[Any]] | None = None,
    ) -> None:
        # Telethon builds `ReplyKeyboardMarkup(rows=[])` for `[]`, which Telegram
        # rejects on `editMessage` with `ReplyMarkupInvalidError`. Use `None` to clear.
        normalized = buttons if buttons else None
        with contextlib.suppress(errors.MessageNotModifiedError):
            await event.edit(text, buttons=normalized)

    async def _safe_delete(self, event: Any) -> None:
        try:
            await event.delete()
        except errors.RPCError as err:
            logger.warning("Não foi possível remover mensagem do botão: %s", err)

    async def _dispatch_callback(self, event: Any, action: str, parts: list[str]) -> None:
        try:
            if action in {"m", "rf"}:
                text, buttons = render_main_panel(self._store.snapshot())
                await self._safe_edit(event, text, buttons)
                await event.answer("Painel atualizado" if action == "rf" else None)
                return

            if action == "u" and len(parts) == 2:
                profile = self._store.set_active_profile_by_id(int(parts[1]))
                if profile is None:
                    raise StorageError("Perfil não encontrado (pode ter sido removido).")
                text, buttons = render_main_panel(self._store.snapshot())
                await self._safe_edit(event, text, buttons)
                await event.answer(
                    f"Perfil '{profile.name}' ativado ({len(profile.targets)} destino(s))"
                )
                return

            if action == "ps":
                paused = self._store.toggle_paused()
                snap = self._store.snapshot()
                text, buttons = render_main_panel(snap)
                await self._safe_edit(event, text, buttons)
                if paused:
                    toast = "Envios pausados"
                elif snap.active_profile is None:
                    toast = "Pausa removida (selecione um perfil)"
                else:
                    toast = "Envios retomados"
                await event.answer(toast)
                return

            if action == "t" and len(parts) == 3:
                profile = self._require_profile_by_id(int(parts[1]))
                text, buttons = render_targets_panel(profile, page=int(parts[2]))
                await self._safe_edit(event, text, buttons)
                await event.answer()
                return

            if action == "rm" and len(parts) == 4:
                profile_id, target_id, page = int(parts[1]), int(parts[2]), int(parts[3])
                removed = self._store.remove_target_by_id(profile_id, target_id)
                profile = self._require_profile_by_id(profile_id)
                text, buttons = render_targets_panel(profile, page=page)
                await self._safe_edit(event, text, buttons)
                await event.answer("Destino removido" if removed else "Destino já removido")
                return

            if action == "c" and len(parts) == 2:
                profile = self._require_profile_by_id(int(parts[1]))
                text, buttons = render_options_panel(profile)
                await self._safe_edit(event, text, buttons)
                await event.answer()
                return

            if action == "tg" and len(parts) == 3:
                profile_id, flag_key = int(parts[1]), parts[2]
                profile = self._require_profile_by_id(profile_id)
                updated = self._toggle_option(profile, flag_key)
                text, buttons = render_options_panel(updated)
                await self._safe_edit(event, text, buttons)
                await event.answer("Opção atualizada")
                return

            if action == "dl" and len(parts) == 2:
                profile = self._require_profile_by_id(int(parts[1]))
                next_delay = _next_delay_preset(profile.options.forward_delay_seconds)
                updated = self._store.update_profile_options(
                    profile.id, forward_delay_seconds=next_delay
                )
                text, buttons = render_options_panel(updated)
                await self._safe_edit(event, text, buttons)
                await event.answer(f"Delay alterado para {next_delay:g}s")
                return

            if action == "ch" and len(parts) in {3, 4}:
                chat_profile_id: int | None
                if len(parts) == 4:
                    chat_profile_id, page, token = int(parts[1]), int(parts[2]), int(parts[3])
                else:
                    chat_profile_id, page, token = None, int(parts[1]), int(parts[2])
                await self._render_chats_callback(
                    event,
                    profile_id=chat_profile_id,
                    page=page,
                    token=token,
                )
                return

            if action == "ac" and len(parts) == 5:
                profile_id, peer_id, page, token = (
                    int(parts[1]),
                    int(parts[2]),
                    int(parts[3]),
                    int(parts[4]),
                )
                await self._toggle_chat_target(event, profile_id, peer_id, page, token)
                return

            if action == "ck" and len(parts) in {1, 2}:
                if len(parts) == 2:
                    check_profile = self._require_profile_by_id(int(parts[1]))
                else:
                    active = self._store.get_active_profile()
                    if active is None:
                        await event.answer("Nenhum perfil ativo para validar.", alert=True)
                        return
                    check_profile = active
                report = await self._build_check_report(check_profile)
                await self._safe_edit(event, report, [[Button.inline("← Painel", data=b"m")]])
                await event.answer("Validação concluída")
                return

            if action == "cf" and len(parts) == 2:
                await self._handle_confirm_callback(event, token=int(parts[1]))
                return

            if action == "cx" and len(parts) == 2:
                await self._handle_cancel_callback(event, token=int(parts[1]))
                return
        except ValueError:
            await event.answer("Ação não reconhecida.", alert=True)
            return

        await event.answer("Ação não reconhecida.", alert=True)

    async def _handle_confirm_callback(self, event: Any, *, token: int) -> None:
        if self._engine is None:
            await event.answer("Motor de encaminhamento indisponível.", alert=True)
            return
        pending = self._engine.claim_pending(token)
        if pending is None:
            await event.answer("Este envio já foi processado, cancelado ou expirou.")
            await self._safe_delete(event)
            return

        await event.answer("Confirmado! Iniciando envio...")
        await self._safe_delete(event)

        profile, result = await self._engine.forward_claimed(pending)
        reply_to = pending.message_ids[0] if pending.message_ids else None
        if result.skipped_reason == "profile_deleted":
            await self._bot.send_message(
                pending.source_chat_id,
                f"✕ Perfil {_code_span(pending.profile_name)} foi removido antes da confirmação.",
                reply_to=reply_to,
            )
            return
        if result.skipped_reason == "no_targets":
            await self._bot.send_message(
                pending.source_chat_id,
                f"⚠ Perfil {_code_span(pending.profile_name)} não possui destinos configurados.",
                reply_to=reply_to,
            )
            return
        if result.skipped_reason == "source_resolution_failed":
            await self._bot.send_message(
                pending.source_chat_id,
                "✕ Não foi possível resolver o grupo de controle para encaminhar.",
                reply_to=reply_to,
            )
            return
        if result.skipped_reason is not None:
            reason_label = _format_skip_reason(result.skipped_reason)
            notice_reply_to = None if result.skipped_reason == "message_deleted" else reply_to
            await self._bot.send_message(
                pending.source_chat_id,
                f"⚠ {_code_span(pending.profile_name)} · Envio ignorado após verificação "
                f"({reason_label}).",
                reply_to=notice_reply_to,
            )
            return

        if profile is not None:
            if not result.deliveries:
                await self._bot.send_message(
                    pending.source_chat_id,
                    f"⚠ {_code_span(profile.name)} · Nenhum destino elegível para encaminhamento.",
                    reply_to=reply_to,
                )
                return
            await self.notify_delivery(profile, result)

    async def _handle_cancel_callback(self, event: Any, *, token: int) -> None:
        if self._engine is None:
            await event.answer("Motor de encaminhamento indisponível.", alert=True)
            return
        pending = self._engine.cancel_pending(token)
        if pending is None:
            await event.answer("Este envio já foi processado, cancelado ou expirou.")
            await self._safe_delete(event)
            return
        await event.answer("Envio cancelado")
        await self._safe_delete(event)

    def _require_profile_by_id(self, profile_id: int) -> ProfileRecord:
        profile = self._store.get_profile_by_id(profile_id)
        if profile is None:
            raise StorageError("Perfil não encontrado (pode ter sido removido).")
        return profile

    def _toggle_option(self, profile: ProfileRecord, flag_key: str) -> ProfileRecord:
        if flag_key == "il":
            return self._store.update_profile_options(
                profile.id, ignore_links=not profile.options.ignore_links
            )
        if flag_key == "da":
            return self._store.update_profile_options(
                profile.id, drop_author=not profile.options.drop_author
            )
        if flag_key == "oo":
            return self._store.update_profile_options(
                profile.id, only_own_messages=not profile.options.only_own_messages
            )
        if flag_key == "ib":
            return self._store.update_profile_options(
                profile.id, ignore_bots=not profile.options.ignore_bots
            )
        if flag_key == "cf":
            return self._store.update_profile_options(
                profile.id, confirm_before_forward=not profile.options.confirm_before_forward
            )
        raise StorageError(f"Chave de opção desconhecida: {flag_key!r}")

    async def _render_chats_callback(
        self,
        event: Any,
        *,
        profile_id: int | None,
        page: int,
        token: int,
    ) -> None:
        if profile_id is not None:
            target_profile = self._require_profile_by_id(profile_id)
        else:
            active = self._store.get_active_profile()
            if active is None:
                await event.answer("Crie ou selecione um perfil primeiro.", alert=True)
                return
            target_profile = active
        query = self._search_tokens.get(token) if token != 0 else None
        effective_token = token if query is not None else 0
        dialogs = await self._peers.list_dialogs(search=query)
        source = self._store.get_source_chat()
        text, buttons = render_chats_browser(
            profile=target_profile,
            dialogs=dialogs,
            source_peer_id=source.peer_id if source else None,
            page=page,
            search_token=effective_token,
            search_query=query,
        )
        await self._safe_edit(event, text, buttons)
        await event.answer()

    async def _toggle_chat_target(
        self,
        event: Any,
        profile_id: int,
        peer_id: int,
        page: int,
        token: int,
    ) -> None:
        profile = self._require_profile_by_id(profile_id)
        existing_by_peer = {t.peer_id: t for t in profile.targets}
        if peer_id in existing_by_peer:
            existing_target = existing_by_peer[peer_id]
            self._store.remove_target_by_peer_id(profile_id, peer_id)
            toast = f"Removido: {_truncate(existing_target.title, 28)}"
        else:
            resolved = await self._peers.resolve_peer_id(peer_id)
            self._store.add_target(
                profile_id,
                peer_id=resolved.peer_id,
                raw_spec=str(resolved.peer_id),
                title=resolved.title,
                kind=resolved.kind.value,
                is_public=resolved.is_public,
                username=resolved.username,
            )
            toast = f"Adicionado: {_truncate(resolved.title, 28)}"

        refreshed = self._require_profile_by_id(profile_id)
        query = self._search_tokens.get(token) if token != 0 else None
        effective_token = token if query is not None else 0
        dialogs = await self._peers.list_dialogs(search=query)
        source = self._store.get_source_chat()
        text, buttons = render_chats_browser(
            profile=refreshed,
            dialogs=dialogs,
            source_peer_id=source.peer_id if source else None,
            page=page,
            search_token=effective_token,
            search_query=query,
        )
        await self._safe_edit(event, text, buttons)
        await event.answer(toast)


def _next_delay_preset(current: float) -> float:
    for preset in _DELAY_PRESETS:
        if preset > current + 1e-9:
            return preset
    return _DELAY_PRESETS[0]
