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
import shlex
from collections import OrderedDict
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

BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("menu", "Painel interativo com botões para selecionar perfil"),
    ("profiles", "Lista perfis com botões de seleção"),
    ("use", "Ativa um perfil: /use <nome> ou /use off"),
    ("newprofile", "Cria um perfil: /newprofile <nome>"),
    ("delprofile", "Remove um perfil: /delprofile <nome>"),
    ("add", "Adiciona destino(s) ao perfil ativo: /add <id/@user/link>"),
    ("remove", "Remove destino do perfil ativo: /remove <id/@user>"),
    ("targets", "Lista e gerencia destinos do perfil ativo"),
    ("config", "Ajusta opções do perfil ativo com botões ou texto"),
    ("chats", "Lista chats da sua conta para adicionar com 1 clique"),
    ("check", "Valida remetente e destinos do perfil ativo"),
    ("status", "Exibe estado atual e estatísticas de envios"),
    ("pause", "Pausa o encaminhamento automático"),
    ("resume", "Retoma o encaminhamento automático"),
    ("setgroup", "Define este grupo como grupo de controle/remetente"),
    ("help", "Mostra ajuda dos comandos"),
)


def _truncate(text: str, max_len: int = 26) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 1]}…"


def _parse_command_text(raw_text: str) -> tuple[str, list[str]] | None:
    """Parse `/command[@botname] arg1 arg2` into `(command_lower, args)`."""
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
    if "@" in head:
        head = head.split("@", 1)[0]
    command = head.strip().lower()
    if not command:
        return None
    return command, parts[1:]


def _extract_profile_flag(args: list[str]) -> tuple[str | None, list[str]]:
    """Support optional `-p <profile_name>` prefix in commands like `/add -p tech 123`."""
    if len(args) >= 2 and args[0] in {"-p", "--profile"}:
        return args[1], args[2:]
    return None, args


def _bool_badge(value: bool) -> str:
    return "SIM" if value else "NÃO"


def _help_text() -> str:
    lines = [
        "**Share4All — Comandos no Grupo**",
        "",
        "`/menu` — Abre painel interativo com botões dos perfis",
        "`/newprofile <nome>` — Cria um novo perfil",
        "`/delprofile <nome>` — Remove um perfil",
        "`/use <nome>` ou `/use off` — Troca o perfil ativo ou pausa",
        "`/add <id/@user/link ...>` — Adiciona destino(s) ao perfil ativo",
        "`/add -p <perfil> <destinos...>` — Adiciona em um perfil específico",
        "`/remove <id/@user>` — Remove destino do perfil ativo",
        "`/targets [perfil]` — Lista destinos com botões para remover",
        "`/chats [busca]` — Lista chats da sua conta para adicionar com 1 clique",
        "`/config` — Abre botões das opções do perfil ativo",
        (
            "`/config <chave> <valor>` — Chaves: `only_links`, `only_media`, "
            "`drop_author`, `only_own`, `ignore_bots`, `confirm`, `delay`, `max_flood`"
        ),
        "`/check [perfil]` — Valida remetente e destinos via MTProto",
        "`/status` — Mostra estado atual e contadores da sessão",
        "`/pause` / `/resume` — Pausa ou retoma encaminhamentos",
        "`/setgroup` — Define este grupo como grupo remetente do Share4All",
    ]
    return "\n".join(lines)


def render_main_panel(snapshot: StoreSnapshot) -> tuple[str, list[list[Any]]]:
    """Render the main profile selector panel text and inline keyboard buttons."""
    source_line = (
        f"**Grupo remetente:** `{snapshot.source_chat.title}` (`{snapshot.source_chat.peer_id}`)"
        if snapshot.source_chat is not None
        else "**Grupo remetente:** não definido (envie `/setgroup` neste grupo)"
    )

    active = snapshot.active_profile
    if active is not None:
        status_label = "⏸ Pausado" if snapshot.paused else "▶️ Ativo"
        active_line = (
            f"**Perfil ativo:** `{active.name}` ({len(active.targets)} destino(s)) — {status_label}"
        )
        opts = active.options
        opts_line = (
            f"**Opções:** links={_bool_badge(opts.only_links)} | "
            f"só_mídia={_bool_badge(opts.only_media)} | "
            f"ocultar_autor={_bool_badge(opts.drop_author)} | "
            f"só_minhas={_bool_badge(opts.only_own_messages)} | "
            f"ignorar_bots={_bool_badge(opts.ignore_bots)} | "
            f"confirmar={_bool_badge(opts.confirm_before_forward)} | "
            f"delay={opts.forward_delay_seconds:g}s"
        )
    else:
        active_line = "**Perfil ativo:** nenhum selecionado"
        opts_line = "_Crie um perfil com `/newprofile <nome>` ou selecione abaixo._"

    lines = [
        "📌 **Share4All — Painel de Perfis**",
        source_line,
        active_line,
        opts_line,
    ]
    if snapshot.profiles:
        lines.append("\nSelecione um perfil abaixo para ativar:")
    else:
        lines.append(
            "\nNenhum perfil criado ainda. Use `/newprofile <nome>` para criar o primeiro."
        )

    buttons: list[list[Any]] = []
    row: list[Any] = []
    for profile in snapshot.profiles:
        is_active = snapshot.active_profile_id == profile.id
        marker = "⏸ " if (is_active and snapshot.paused) else ("✅ " if is_active else "")
        label = f"{marker}{_truncate(profile.name, 18)} ({len(profile.targets)})"
        row.append(Button.inline(label, data=f"u:{profile.id}".encode()))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    pause_label = "▶️ Retomar envios" if snapshot.paused else "⏸ Pausar envios"
    if active is not None:
        buttons.append(
            [
                Button.inline("📋 Destinos", data=f"t:{active.id}:0".encode()),
                Button.inline("⚙️ Opções", data=f"c:{active.id}".encode()),
            ]
        )
        buttons.append(
            [
                Button.inline("💬 Chats da conta", data=b"ch:0:0"),
                Button.inline("🔍 Validar", data=b"ck"),
            ]
        )
        buttons.append(
            [
                Button.inline(pause_label, data=b"ps"),
                Button.inline("🔄 Atualizar", data=b"m"),
            ]
        )
    else:
        buttons.append([Button.inline("🔄 Atualizar", data=b"m")])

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

    lines = [
        f"📋 **Destinos do perfil `{profile.name}`** ({total} total)",
    ]
    if not slice_items:
        lines.append("\nNenhum destino neste perfil.")
        lines.append("Use `/add <id/@user/link>` ou clique em **💬 Chats da conta**.")
    else:
        lines.append("")
        for idx, target in enumerate(slice_items, start=start + 1):
            lines.append(f"{idx}. {target.display_summary()}")
        lines.append("\nToque em um destino abaixo para removê-lo:")

    buttons: list[list[Any]] = []
    for target in slice_items:
        buttons.append(
            [
                Button.inline(
                    f"🗑 {_truncate(target.title, 28)}",
                    data=f"rm:{profile.id}:{target.id}:{page}".encode(),
                )
            ]
        )

    nav: list[Any] = []
    if page > 0:
        nav.append(Button.inline("◀️ Anterior", data=f"t:{profile.id}:{page - 1}".encode()))
    if page < total_pages - 1:
        nav.append(Button.inline("Próxima ▶️", data=f"t:{profile.id}:{page + 1}".encode()))
    if nav:
        buttons.append(nav)

    buttons.append(
        [
            Button.inline("💬 Chats da conta", data=b"ch:0:0"),
            Button.inline("⬅️ Voltar ao painel", data=b"m"),
        ]
    )
    return "\n".join(lines), buttons


def render_options_panel(profile: ProfileRecord) -> tuple[str, list[list[Any]]]:
    """Render per-profile forwarding options with interactive toggle buttons."""
    opts = profile.options
    lines = [
        f"⚙️ **Opções do perfil `{profile.name}`**",
        "",
        f"• **Somente links (`only_links`):** {_bool_badge(opts.only_links)}",
        f"• **Só mídia / ignorar links (`only_media`):** {_bool_badge(opts.only_media)}",
        f"• **Ocultar remetente (`drop_author`):** {_bool_badge(opts.drop_author)}",
        f"• **Só minhas mensagens (`only_own`):** {_bool_badge(opts.only_own_messages)}",
        f"• **Ignorar bots no grupo (`ignore_bots`):** {_bool_badge(opts.ignore_bots)}",
        f"• **Confirmar antes de enviar (`confirm`):** {_bool_badge(opts.confirm_before_forward)}",
        f"• **Atraso entre envios (`delay`):** `{opts.forward_delay_seconds:g}s`",
        f"• **Espera máx. FloodWait (`max_flood`):** `{opts.max_flood_wait_seconds}s`",
        "",
        "_Toque nos botões abaixo para alternar ou use `/config <chave> <valor>`._",
    ]
    buttons = [
        [
            Button.inline(
                f"🔗 Somente links: {_bool_badge(opts.only_links)}",
                data=f"tg:{profile.id}:ol".encode(),
            )
        ],
        [
            Button.inline(
                f"🖼 Só mídia (sem links): {_bool_badge(opts.only_media)}",
                data=f"tg:{profile.id}:om".encode(),
            )
        ],
        [
            Button.inline(
                f"🕵️ Ocultar autor: {_bool_badge(opts.drop_author)}",
                data=f"tg:{profile.id}:da".encode(),
            )
        ],
        [
            Button.inline(
                f"👤 Só minhas msgs: {_bool_badge(opts.only_own_messages)}",
                data=f"tg:{profile.id}:oo".encode(),
            )
        ],
        [
            Button.inline(
                f"🤖 Ignorar bots: {_bool_badge(opts.ignore_bots)}",
                data=f"tg:{profile.id}:ib".encode(),
            )
        ],
        [
            Button.inline(
                f"✋ Confirmar envio: {_bool_badge(opts.confirm_before_forward)}",
                data=f"tg:{profile.id}:cf".encode(),
            )
        ],
        [
            Button.inline(
                f"⏱ Delay entre envios: {opts.forward_delay_seconds:g}s (trocar)",
                data=f"dl:{profile.id}".encode(),
            )
        ],
        [Button.inline("⬅️ Voltar ao painel", data=b"m")],
    ]
    return "\n".join(lines), buttons


def render_confirmation_prompt(pending: PendingConfirmation) -> tuple[str, list[list[Any]]]:
    """Render the in-group confirmation prompt allowing edits before forwarding."""
    item_label = (
        f"álbum ({len(pending.message_ids)} itens)"
        if len(pending.message_ids) > 1
        else "mensagem"
    )
    lines = [
        f"⏳ **Confirmação de envio — Perfil `{pending.profile_name}`**",
        f"Pronto para encaminhar {item_label} para **{pending.target_count}** destino(s).",
    ]
    if pending.drop_media_captions:
        lines.append("📝 _A descrição da mídia será removida (link filtrado)._")
    lines.append("_Você pode editar sua mensagem acima antes de confirmar._")
    buttons = [
        [
            Button.inline("✅ Confirmar envio", data=f"cf:{pending.token}".encode()),
            Button.inline("❌ Cancelar", data=f"cx:{pending.token}".encode()),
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
    """Render paginated account dialogs with 1-tap toggle into the active profile."""
    eligible = [peer for peer in dialogs if peer.peer_id != source_peer_id]
    total = len(eligible)
    total_pages = max(1, math.ceil(total / _CHATS_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    start = page * _CHATS_PAGE_SIZE
    slice_items = eligible[start : start + _CHATS_PAGE_SIZE]
    member_ids = {target.peer_id for target in profile.targets}

    filter_suffix = f" | filtro: `{search_query}`" if search_query else ""
    lines = [
        f"💬 **Chats da sua conta → perfil `{profile.name}`**",
        f"Página {page + 1}/{total_pages} ({total} chat(s){filter_suffix})",
        "Toque para adicionar (`⬜`) ou remover (`✅`) do perfil:",
    ]
    if not slice_items:
        lines.append("\nNenhum chat encontrado.")

    buttons: list[list[Any]] = []
    for peer in slice_items:
        in_profile = peer.peer_id in member_ids
        icon = "✅" if in_profile else "⬜"
        tag = f"[{peer.kind.value[:4]}]"
        label = f"{icon} {tag} {_truncate(peer.title, 22)}"
        payload = f"ac:{profile.id}:{peer.peer_id}:{page}:{search_token}".encode()
        buttons.append([Button.inline(label, data=payload)])

    nav: list[Any] = []
    if page > 0:
        nav.append(Button.inline("◀️ Anterior", data=f"ch:{page - 1}:{search_token}".encode()))
    if page < total_pages - 1:
        nav.append(Button.inline("Próxima ▶️", data=f"ch:{page + 1}:{search_token}".encode()))
    if nav:
        buttons.append(nav)

    buttons.append(
        [
            Button.inline("📋 Ver destinos", data=f"t:{profile.id}:0".encode()),
            Button.inline("⬅️ Voltar ao painel", data=b"m"),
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
        stats_provider: Any = None,
        engine: ForwardingEngine | None = None,
    ) -> None:
        self._bot = bot_client
        self._store = store
        self._peers = peers
        self._owner_user_id = owner_user_id
        self._stats_provider = stats_provider
        self._engine = engine
        self._search_tokens: OrderedDict[int, str | None] = OrderedDict({0: None})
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
                f"✅ **[{profile_name}]** Encaminhado para "
                f"**{result.succeeded_count}/{total}** destinatário(s)."
            )
        failed_names = ", ".join(
            f"{item.target.title} ({item.error or 'erro'})"
            for item in result.deliveries
            if not item.ok
        )
        return (
            f"⚠️ **[{profile_name}]** {result.succeeded_count}/{total} entregues. "
            f"Falhas: {_truncate(failed_names, 220)}"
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
            oldest_key = next(iter(self._search_tokens))
            if oldest_key == 0:
                break
            self._search_tokens.pop(oldest_key, None)
        return token

    def _is_authorized_chat(self, chat_id: int | None, *, allow_unbound: bool = False) -> bool:
        if chat_id is None:
            return False
        source = self._store.get_source_chat()
        if source is None:
            return allow_unbound
        return chat_id == source.peer_id

    async def _on_message(self, event: Any) -> None:
        sender_id = getattr(event, "sender_id", None)
        if sender_id != self._owner_user_id:
            return

        raw_text = getattr(event, "raw_text", None) or ""
        parsed = _parse_command_text(raw_text)
        if parsed is None:
            return
        command, args = parsed
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            return

        if command == "setgroup":
            await self._handle_setgroup(event, int(chat_id))
            return

        if not self._is_authorized_chat(int(chat_id)):
            if self._store.get_source_chat() is None:
                await event.reply(
                    "Nenhum grupo de controle definido ainda. "
                    "Envie `/setgroup` dentro do grupo onde você quer colar os links."
                )
            return

        try:
            await self._dispatch_command(event, command, args)
        except (ConfigError, StorageError, PeerResolutionError) as err:
            await event.reply(f"❌ {err}")
        except errors.RPCError as err:
            await event.reply(f"❌ Erro do Telegram: {err}")

    async def _dispatch_command(self, event: Any, command: str, args: list[str]) -> None:
        if command in {"start", "help"}:
            await event.reply(_help_text(), buttons=[[Button.inline("📌 Abrir painel", data=b"m")]])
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
            text, buttons = render_main_panel(self._store.snapshot())
            await event.reply(f"▶️ Encaminhamento retomado.\n\n{text}", buttons=buttons)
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
        if chat_id == self._owner_user_id:
            await event.reply(
                "❌ Execute `/setgroup` dentro de um grupo/supergrupo, não no privado."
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
            f"✅ Grupo remetente definido para **{resolved.title}** "
            f"(`{resolved.peer_id}`).\n\n{text}",
            buttons=buttons,
        )

    async def _cmd_newprofile(self, event: Any, args: list[str]) -> None:
        if len(args) != 1:
            await event.reply("Uso: `/newprofile <nome>` (ex: `/newprofile amigos`)")
            return
        profile = self._store.create_profile(args[0])
        text, buttons = render_main_panel(self._store.snapshot())
        await event.reply(f"✅ Perfil `{profile.name}` criado.\n\n{text}", buttons=buttons)

    async def _cmd_delprofile(self, event: Any, args: list[str]) -> None:
        if len(args) != 1:
            await event.reply("Uso: `/delprofile <nome>`")
            return
        removed = self._store.delete_profile_by_name(args[0])
        text, buttons = render_main_panel(self._store.snapshot())
        await event.reply(f"🗑 Perfil `{removed.name}` removido.\n\n{text}", buttons=buttons)

    async def _cmd_use(self, event: Any, args: list[str]) -> None:
        if len(args) != 1:
            text, buttons = render_main_panel(self._store.snapshot())
            await event.reply(text, buttons=buttons)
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
            f"✅ Perfil ativo alterado para `{profile.name}`.\n\n{text}",
            buttons=buttons,
        )

    async def _cmd_add(self, event: Any, args: list[str]) -> None:
        profile_name, raw_items = _extract_profile_flag(args)
        if not raw_items:
            await event.reply(
                "Uso: `/add <id/@user/link ...>` ou `/add -p <perfil> <id/@user/link ...>`"
            )
            return
        profile = self._resolve_target_profile(profile_name)
        tokens: list[str] = []
        for item in raw_items:
            tokens.extend(part.strip() for part in item.split(",") if part.strip())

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
                added_lines.append(f"• {verb}: {record.display_summary()}")
            except (ConfigError, StorageError, PeerResolutionError) as err:
                error_lines.append(f"• `{token}`: {err}")

        lines = [f"**Perfil `{profile.name}`:**"]
        if added_lines:
            lines.extend(added_lines)
        if error_lines:
            lines.append("\n**Erros:**")
            lines.extend(error_lines)
        await event.reply(
            "\n".join(lines),
            buttons=[[Button.inline("📋 Ver destinos", data=f"t:{profile.id}:0".encode())]],
        )

    async def _cmd_remove(self, event: Any, args: list[str]) -> None:
        profile_name, queries = _extract_profile_flag(args)
        if not queries:
            await event.reply("Uso: `/remove <id/@user>` ou `/remove -p <perfil> <id/@user>`")
            return
        profile = self._resolve_target_profile(profile_name)
        removed: list[str] = []
        missing: list[str] = []
        for query in queries:
            match = self._store.find_target_in_profile(profile.id, query)
            if match is None:
                missing.append(f"`{query}`")
                continue
            self._store.remove_target_by_id(profile.id, match.id)
            removed.append(match.display_summary())

        parts: list[str] = []
        if removed:
            removed_list = "\n".join(f"• {r}" for r in removed)
            parts.append(f"🗑 Removido(s) de `{profile.name}`:\n{removed_list}")
        if missing:
            parts.append("Não encontrado(s): " + ", ".join(missing))
        await event.reply("\n\n".join(parts))

    async def _cmd_targets(self, event: Any, args: list[str]) -> None:
        profile = self._resolve_target_profile(args[0] if args else None)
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
                "Uso: `/config` ou `/config "
                "<only_links|only_media|drop_author|only_own|ignore_bots|confirm|delay|max_flood>"
                " <valor>`"
            )
            return

        key, raw_val = rest[0].strip().lower(), rest[1].strip()
        updated = self._apply_option_update(profile.id, key, raw_val)
        text, buttons = render_options_panel(updated)
        await event.reply(f"✅ Opção `{key}` atualizada.\n\n{text}", buttons=buttons)

    def _apply_option_update(self, profile_id: int, key: str, raw_val: str) -> ProfileRecord:
        if key in {"only_links", "links"}:
            return self._store.update_profile_options(
                profile_id, only_links=parse_bool_text(raw_val, "only_links")
            )
        if key in {"only_media", "media_only", "so_midia", "no_links"}:
            return self._store.update_profile_options(
                profile_id, only_media=parse_bool_text(raw_val, "only_media")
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
            f"Opção desconhecida: {key!r}. Use: only_links, only_media, drop_author, "
            "only_own, ignore_bots, confirm, delay, max_flood."
        )

    async def _cmd_chats(self, event: Any, args: list[str]) -> None:
        profile = self._resolve_target_profile(None)
        query = " ".join(args).strip() or None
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
        lines = [f"🔍 **Validação MTProto — Perfil `{profile.name}`**", ""]
        if source is None:
            lines.append("❌ Grupo remetente não configurado (`/setgroup`).")
            return "\n".join(lines)

        try:
            resolved_src = await self._peers.resolve_peer_id(source.peer_id, use_cached=False)
            lines.append(f"✅ Remetente: {resolved_src.display_summary()}")
            if self._peers.has_noforwards(resolved_src.peer_id):
                lines.append("⚠️ Aviso: o grupo remetente possui `noforwards` ativado.")
        except PeerResolutionError as err:
            lines.append(f"❌ Remetente (`{source.peer_id}`): {err}")

        if not profile.targets:
            lines.append("\n⚠️ Nenhum destino configurado neste perfil.")
            return "\n".join(lines)

        lines.append("\n**Destinatários:**")
        ok_count = 0
        for target in profile.targets:
            try:
                resolved_t = await self._peers.resolve_peer_id(target.peer_id, use_cached=False)
                ok_count += 1
                lines.append(f"✅ {resolved_t.display_summary()}")
            except PeerResolutionError as err:
                lines.append(f"❌ {target.title} (`{target.peer_id}`): {err}")

        lines.append(f"\nResultado: **{ok_count}/{len(profile.targets)}** válido(s).")
        return "\n".join(lines)

    async def _cmd_check(self, event: Any, args: list[str]) -> None:
        profile = self._resolve_target_profile(args[0] if args else None)
        report = await self._build_check_report(profile)
        await event.reply(report, buttons=[[Button.inline("⬅️ Voltar ao painel", data=b"m")]])

    async def _cmd_status(self, event: Any) -> None:
        snap = self._store.snapshot()
        stats: ForwardStats | None = self._stats_provider() if self._stats_provider else None
        active = snap.active_profile
        source_title = snap.source_chat.title if snap.source_chat else "não definido"
        lines = [
            "📊 **Share4All — Status**",
            f"• **Grupo remetente:** {source_title}",
            f"• **Perfis cadastrados:** {len(snap.profiles)}",
            f"• **Perfil ativo:** {active.name if active else 'nenhum'}"
            + (f" ({len(active.targets)} destino(s))" if active else ""),
            f"• **Estado:** {'⏸ Pausado' if snap.paused else '▶️ Ativo'}",
        ]
        if stats is not None:
            lines.append(
                f"• **Nesta sessão:** {stats.batches_forwarded} envio(s), "
                f"{stats.deliveries_succeeded} entregue(s), {stats.deliveries_failed} falha(s)"
            )
            if stats.last_profile_name and stats.last_summary:
                lines.append(
                    f"• **Último envio:** `{stats.last_profile_name}` ({stats.last_summary})"
                )
        await event.reply("\n".join(lines), buttons=[[Button.inline("📌 Abrir painel", data=b"m")]])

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
        if action == "m":
            text, buttons = render_main_panel(self._store.snapshot())
            await self._safe_edit(event, text, buttons)
            await event.answer("Painel atualizado")
            return

        if action == "u" and len(parts) == 2:
            profile = self._store.set_active_profile_by_id(int(parts[1]))
            assert profile is not None
            text, buttons = render_main_panel(self._store.snapshot())
            await self._safe_edit(event, text, buttons)
            await event.answer(
                f"Perfil '{profile.name}' ativado ({len(profile.targets)} destino(s))"
            )
            return

        if action == "ps":
            paused = self._store.toggle_paused()
            text, buttons = render_main_panel(self._store.snapshot())
            await self._safe_edit(event, text, buttons)
            await event.answer("Envios pausados" if paused else "Envios retomados")
            return

        if action == "t" and len(parts) == 3:
            profile = self._require_profile_by_id(int(parts[1]))
            text, buttons = render_targets_panel(profile, page=int(parts[2]))
            await self._safe_edit(event, text, buttons)
            await event.answer()
            return

        if action == "rm" and len(parts) == 4:
            profile_id, target_id, page = int(parts[1]), int(parts[2]), int(parts[3])
            self._store.remove_target_by_id(profile_id, target_id)
            profile = self._require_profile_by_id(profile_id)
            text, buttons = render_targets_panel(profile, page=page)
            await self._safe_edit(event, text, buttons)
            await event.answer("Destino removido")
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

        if action == "ch" and len(parts) == 3:
            page, token = int(parts[1]), int(parts[2])
            await self._render_chats_callback(event, page=page, token=token)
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

        if action == "ck":
            active = self._store.get_active_profile()
            if active is None:
                await event.answer("Nenhum perfil ativo para validar.", alert=True)
                return
            report = await self._build_check_report(active)
            await self._safe_edit(event, report, [[Button.inline("⬅️ Voltar ao painel", data=b"m")]])
            await event.answer("Validação concluída")
            return

        if action == "cf" and len(parts) == 2:
            await self._handle_confirm_callback(event, token=int(parts[1]))
            return

        if action == "cx" and len(parts) == 2:
            await self._handle_cancel_callback(event, token=int(parts[1]))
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
                f"❌ Perfil `{pending.profile_name}` foi removido antes da confirmação.",
                reply_to=reply_to,
            )
            return
        if result.skipped_reason == "no_targets":
            await self._bot.send_message(
                pending.source_chat_id,
                f"⚠️ Perfil `{pending.profile_name}` não possui destinos configurados.",
                reply_to=reply_to,
            )
            return
        if result.skipped_reason == "source_resolution_failed":
            await self._bot.send_message(
                pending.source_chat_id,
                "❌ Não foi possível resolver o grupo remetente para encaminhar.",
                reply_to=reply_to,
            )
            return
        if result.skipped_reason is not None:
            await self._bot.send_message(
                pending.source_chat_id,
                f"⚠️ **[{pending.profile_name}]** Envio ignorado após verificação "
                f"({result.skipped_reason}).",
                reply_to=reply_to,
            )
            return

        if profile is not None:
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
        if flag_key == "ol":
            return self._store.update_profile_options(
                profile.id, only_links=not profile.options.only_links
            )
        if flag_key == "om":
            return self._store.update_profile_options(
                profile.id, only_media=not profile.options.only_media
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

    async def _render_chats_callback(self, event: Any, *, page: int, token: int) -> None:
        active = self._store.get_active_profile()
        if active is None:
            await event.answer("Crie ou selecione um perfil primeiro.", alert=True)
            return
        query = self._search_tokens.get(token)
        dialogs = await self._peers.list_dialogs(search=query)
        source = self._store.get_source_chat()
        text, buttons = render_chats_browser(
            profile=active,
            dialogs=dialogs,
            source_peer_id=source.peer_id if source else None,
            page=page,
            search_token=token,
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
        existing_ids = {t.peer_id for t in profile.targets}
        if peer_id in existing_ids:
            self._store.remove_target_by_peer_id(profile_id, peer_id)
            toast = "Removido do perfil"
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
        query = self._search_tokens.get(token)
        dialogs = await self._peers.list_dialogs(search=query)
        source = self._store.get_source_chat()
        text, buttons = render_chats_browser(
            profile=refreshed,
            dialogs=dialogs,
            source_peer_id=source.peer_id if source else None,
            page=page,
            search_token=token,
            search_query=query,
        )
        await self._safe_edit(event, text, buttons)
        await event.answer(toast)


def _next_delay_preset(current: float) -> float:
    for preset in _DELAY_PRESETS:
        if preset > current + 1e-9:
            return preset
    return _DELAY_PRESETS[0]
