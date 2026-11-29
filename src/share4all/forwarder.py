"""Core MTProto forwarding engine with SQLite active-profile routing and failure isolation."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from telethon import errors, events, utils
from telethon.tl import functions, types

from share4all.links import any_message_has_link
from share4all.peers import PeerDirectory, PeerKind, PeerResolutionError, ResolvedPeer
from share4all.storage import (
    ProfileOptions,
    ProfileRecord,
    ShareStore,
    SourceChatRecord,
    TargetRecord,
)

logger = logging.getLogger(__name__)

SleepFn = Callable[[float], Awaitable[None]]
ClockFn = Callable[[], float]
BatchCallback = Callable[[ProfileRecord, "ForwardBatchResult"], Awaitable[None]]
ConfirmationCallback = Callable[["PendingConfirmation"], Awaitable[None]]

_DEFAULT_DEDUP_CACHE_SIZE = 2048
_DEFAULT_MAX_PENDING = 256
_MIGRATION_PROBE_COOLDOWN_SECONDS = 30.0
_SUPERGROUP_PEER_ID_THRESHOLD = -1_000_000_000_000


@dataclass(frozen=True, slots=True)
class TargetDeliveryResult:
    """Outcome of forwarding a message batch to a single recipient."""

    target: ResolvedPeer
    ok: bool
    error: str | None = None
    retried_after_flood_wait: bool = False


@dataclass(frozen=True, slots=True)
class PendingConfirmation:
    """Message or album held until the owner confirms or cancels in the control group."""

    token: int
    source_chat_id: int
    message_ids: tuple[int, ...]
    profile_id: int
    profile_name: str
    target_count: int
    created_at: float


@dataclass(frozen=True, slots=True)
class ForwardBatchResult:
    """Structured outcome for processing a single message or media album."""

    source_chat_id: int
    message_ids: tuple[int, ...]
    profile_name: str | None = None
    skipped_reason: str | None = None
    pending_token: int | None = None
    deliveries: tuple[TargetDeliveryResult, ...] = ()

    @property
    def succeeded_count(self) -> int:
        return sum(1 for item in self.deliveries if item.ok)

    @property
    def failed_count(self) -> int:
        return sum(1 for item in self.deliveries if not item.ok)


@dataclass(slots=True)
class ForwardStats:
    """In-memory counters for the current process run (shown in `/status`)."""

    batches_forwarded: int = 0
    deliveries_succeeded: int = 0
    deliveries_failed: int = 0
    last_profile_name: str | None = None
    last_summary: str | None = None


class _BoundedSeenMessages:
    """Fixed-capacity FIFO deduplication set for `(chat_id, message_id)` keys."""

    def __init__(self, max_size: int = _DEFAULT_DEDUP_CACHE_SIZE) -> None:
        if max_size <= 0:
            raise ValueError("max_size must be positive")
        self._max_size = max_size
        self._entries: OrderedDict[tuple[int, int], None] = OrderedDict()

    def filter_unseen_and_mark(self, chat_id: int, message_ids: Sequence[int]) -> list[int]:
        """Return only unseen message IDs while marking them as seen."""
        unseen: list[int] = []
        for msg_id in message_ids:
            key = (chat_id, msg_id)
            if key in self._entries:
                continue
            self._entries[key] = None
            unseen.append(msg_id)
            while len(self._entries) > self._max_size:
                self._entries.popitem(last=False)
        return unseen


class _BoundedOwnReactions:
    """Fixed-capacity tracker of the owner's active reactions per `(chat_id, msg_id)`."""

    def __init__(self, max_size: int = _DEFAULT_DEDUP_CACHE_SIZE) -> None:
        self._max_size = max(1, max_size)
        self._entries: OrderedDict[tuple[int, int], frozenset[str]] = OrderedDict()

    def record_and_added(
        self,
        chat_id: int,
        msg_id: int,
        current: frozenset[str],
    ) -> frozenset[str]:
        """Update tracked reactions and return only those newly added by the owner."""
        key = (chat_id, msg_id)
        previous = self._entries.get(key, frozenset())
        if current:
            self._entries[key] = current
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_size:
                self._entries.popitem(last=False)
        else:
            self._entries.pop(key, None)
        return current - previous


def _reaction_key(reaction: Any) -> str | None:
    if isinstance(reaction, types.ReactionEmoji):
        return f"emoji:{reaction.emoticon}"
    if isinstance(reaction, types.ReactionCustomEmoji):
        return f"custom:{reaction.document_id}"
    if isinstance(reaction, types.ReactionPaid):
        return "paid"
    return None


def _peer_reaction_is_mine(peer_item: Any, owner_user_id: int | None) -> bool:
    if bool(getattr(peer_item, "my", False)):
        return True
    if owner_user_id is None:
        return False
    peer = getattr(peer_item, "peer_id", None)
    if peer is None:
        return False
    try:
        return int(utils.get_peer_id(peer)) == owner_user_id
    except (TypeError, ValueError):
        return False


def _extract_own_reactions(
    reactions: Any,
    *,
    owner_user_id: int | None = None,
) -> frozenset[str]:
    """Extract canonical keys for reactions chosen by the personal account."""
    if reactions is None:
        return frozenset()
    found: set[str] = set()
    for count_item in getattr(reactions, "results", None) or ():
        if getattr(count_item, "chosen_order", None) is None:
            continue
        key = _reaction_key(getattr(count_item, "reaction", None))
        if key is not None:
            found.add(key)
    for peer_item in getattr(reactions, "recent_reactions", None) or ():
        if not _peer_reaction_is_mine(peer_item, owner_user_id):
            continue
        key = _reaction_key(getattr(peer_item, "reaction", None))
        if key is not None:
            found.add(key)
    return frozenset(found)


def _extract_reaction_list_keys(reactions: Any) -> frozenset[str]:
    found: set[str] = set()
    for item in reactions or ():
        key = _reaction_key(item)
        if key is not None:
            found.add(key)
    return frozenset(found)


async def sync_migrated_source_chat(
    store: ShareStore,
    peers: PeerDirectory,
    *,
    use_cached: bool = True,
) -> SourceChatRecord | None:
    """Persist the new supergroup peer ID if the stored control group migrated."""
    source = store.get_source_chat()
    if source is None:
        return None
    try:
        resolved = await peers.resolve_peer_id(source.peer_id, use_cached=use_cached)
    except PeerResolutionError as err:
        logger.debug("Não foi possível verificar migração do grupo remetente: %s", err)
        return source
    if resolved.peer_id != source.peer_id:
        logger.warning(
            "Grupo de controle migrado detectado (%s -> %s / %r); "
            "atualizando SQLite automaticamente.",
            source.peer_id,
            resolved.peer_id,
            resolved.title,
        )
        return store.set_source_chat(
            peer_id=resolved.peer_id,
            raw_spec=str(resolved.peer_id),
            title=resolved.title,
        )
    return source


def _is_service_message(message: Any) -> bool:
    return isinstance(message, types.MessageService) or (
        getattr(message, "action", None) is not None
    )


def _is_command_message(message: Any) -> bool:
    raw_text = getattr(message, "raw_text", None)
    if not isinstance(raw_text, str):
        raw_text = getattr(message, "message", None)
    if not isinstance(raw_text, str):
        return False
    return raw_text.lstrip().startswith("/")


async def _is_bot_sender(message: Any, peers: PeerDirectory) -> bool:
    """Return True if the message's sender is a Telegram bot account."""
    sender = getattr(message, "sender", None)
    if sender is not None:
        return bool(getattr(sender, "bot", False))

    get_sender = getattr(message, "get_sender", None)
    if callable(get_sender):
        try:
            fetched = await get_sender()
            if fetched is not None:
                return bool(getattr(fetched, "bot", False))
        except errors.RPCError as err:
            logger.debug("Falha ao consultar remetente da mensagem: %s", err)

    sender_id = getattr(message, "sender_id", None)
    cache = getattr(peers, "cache", None)
    if isinstance(sender_id, int) and cache is not None:
        cached_sender = cache.entities_by_id.get(sender_id)
        if cached_sender is not None:
            return bool(getattr(cached_sender, "bot", False))
    return False


def _fallback_peer_from_record(record: TargetRecord) -> ResolvedPeer:
    try:
        kind = PeerKind(record.kind)
    except ValueError:
        kind = PeerKind.GROUP
    return ResolvedPeer(
        peer_id=record.peer_id,
        input_peer=None,
        kind=kind,
        title=record.title,
        is_public=record.is_public,
        username=record.username,
    )


class ForwardingEngine:
    """Listens to the SQLite-configured control group and forwards via the active profile."""

    def __init__(
        self,
        client: Any,
        store: ShareStore,
        peers: PeerDirectory,
        *,
        owner_user_id: int | None = None,
        ignored_sender_ids: frozenset[int] = frozenset(),
        on_batch_completed: BatchCallback | None = None,
        on_confirmation_requested: ConfirmationCallback | None = None,
        sleep: SleepFn = asyncio.sleep,
        clock: ClockFn = time.monotonic,
        dedup_cache_size: int = _DEFAULT_DEDUP_CACHE_SIZE,
        max_pending_confirmations: int = _DEFAULT_MAX_PENDING,
    ) -> None:
        self._client = client
        self._store = store
        self._peers = peers
        self._owner_user_id = owner_user_id
        self._ignored_sender_ids = ignored_sender_ids
        self._on_batch_completed = on_batch_completed
        self._on_confirmation_requested = on_confirmation_requested
        self._sleep = sleep
        self._clock = clock
        self._seen = _BoundedSeenMessages(max_size=dedup_cache_size)
        self._own_reactions = _BoundedOwnReactions(max_size=dedup_cache_size)
        self._reaction_lock = asyncio.Lock()
        self._last_migration_probe_at: float | None = None
        self._max_pending = max(1, max_pending_confirmations)
        self._pending: OrderedDict[int, PendingConfirmation] = OrderedDict()
        self._next_pending_token = 1
        self._dispatch_lock = asyncio.Lock()
        self._last_send_at: float | None = None
        self._stats = ForwardStats()

    @property
    def stats(self) -> ForwardStats:
        return self._stats

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def get_pending(self, token: int) -> PendingConfirmation | None:
        return self._pending.get(token)

    def claim_pending(self, token: int) -> PendingConfirmation | None:
        """Atomically remove and return a pending confirmation to prevent double-execution."""
        return self._pending.pop(token, None)

    def cancel_pending(self, token: int) -> PendingConfirmation | None:
        """Atomically cancel and return a pending confirmation if still present."""
        return self._pending.pop(token, None)

    def _enqueue_pending(
        self,
        *,
        source_chat_id: int,
        message_ids: Sequence[int],
        profile: ProfileRecord,
    ) -> PendingConfirmation:
        token = self._next_pending_token
        self._next_pending_token += 1
        pending = PendingConfirmation(
            token=token,
            source_chat_id=source_chat_id,
            message_ids=tuple(message_ids),
            profile_id=profile.id,
            profile_name=profile.name,
            target_count=len(profile.targets),
            created_at=self._clock(),
        )
        self._pending[token] = pending
        while len(self._pending) > self._max_pending:
            self._pending.popitem(last=False)
        return pending

    async def _check_pending_edited_messages(
        self,
        source_peer: ResolvedPeer,
        pending: PendingConfirmation,
        profile: ProfileRecord,
    ) -> tuple[str | None, tuple[int, ...]]:
        """Re-check edited messages before confirming so edits respect `ignore_links`."""
        get_messages = getattr(self._client, "get_messages", None)
        if not callable(get_messages):
            return None, pending.message_ids
        try:
            fetched = await get_messages(source_peer.input_peer, ids=list(pending.message_ids))
        except errors.RPCError as err:
            logger.debug("Não foi possível reler mensagem antes de confirmar: %s", err)
            return None, pending.message_ids

        items = [fetched] if not isinstance(fetched, list) else fetched
        live_messages = [msg for msg in items if msg is not None]
        if not live_messages:
            return "message_deleted", ()
        if profile.options.ignore_links and any_message_has_link(live_messages):
            return "link_ignored", ()
        live_ids = tuple(
            int(msg.id) for msg in live_messages if isinstance(getattr(msg, "id", None), int)
        )
        return None, live_ids or pending.message_ids

    async def forward_claimed(
        self,
        pending: PendingConfirmation,
    ) -> tuple[ProfileRecord | None, ForwardBatchResult]:
        """Forward an already-claimed pending confirmation (always sends latest edited message)."""
        profile = self._store.get_profile_by_id(pending.profile_id)
        if profile is None:
            return None, ForwardBatchResult(
                source_chat_id=pending.source_chat_id,
                message_ids=pending.message_ids,
                profile_name=pending.profile_name,
                skipped_reason="profile_deleted",
            )
        if not profile.targets:
            return profile, ForwardBatchResult(
                source_chat_id=pending.source_chat_id,
                message_ids=pending.message_ids,
                profile_name=profile.name,
                skipped_reason="no_targets",
            )

        try:
            source_peer = await self._peers.resolve_peer_id(pending.source_chat_id)
        except PeerResolutionError as err:
            logger.error(
                "Não foi possível resolver grupo remetente %s: %s", pending.source_chat_id, err
            )
            return profile, ForwardBatchResult(
                source_chat_id=pending.source_chat_id,
                message_ids=pending.message_ids,
                profile_name=profile.name,
                skipped_reason="source_resolution_failed",
            )

        skip_reason, live_ids = await self._check_pending_edited_messages(
            source_peer, pending, profile
        )
        if skip_reason is not None:
            return profile, ForwardBatchResult(
                source_chat_id=pending.source_chat_id,
                message_ids=pending.message_ids,
                profile_name=profile.name,
                skipped_reason=skip_reason,
            )

        async with self._dispatch_lock:
            result = await self._execute_forward_batch(
                source_peer_id=pending.source_chat_id,
                profile=profile,
                message_ids=live_ids,
                resolved_source=source_peer,
            )

        if result.skipped_reason is not None or not result.deliveries:
            return profile, result

        self._record_stats(profile, result)
        logger.info(
            "Envio confirmado — perfil %r (msg=%s): %d/%d destinatário(s) entregues.",
            profile.name,
            list(result.message_ids),
            result.succeeded_count,
            len(result.deliveries),
        )
        return profile, result

    async def confirm_pending(
        self,
        token: int,
    ) -> tuple[PendingConfirmation | None, ProfileRecord | None, ForwardBatchResult | None]:
        """Atomically consume a pending confirmation and forward the latest edited messages."""
        pending = self.claim_pending(token)
        if pending is None:
            return None, None, None
        profile, result = await self.forward_claimed(pending)
        return pending, profile, result

    def register_handlers(self) -> None:
        """Attach Telethon message, album, and reaction listeners to the account client."""

        async def _on_new_message(event: Any) -> None:
            message = getattr(event, "message", None)
            if message is None or getattr(message, "grouped_id", None) is not None:
                return
            chat_id = getattr(event, "chat_id", None)
            if chat_id is None:
                return
            await self.handle_messages(chat_id=int(chat_id), messages=(message,))

        async def _on_album(event: Any) -> None:
            messages = list(getattr(event, "messages", None) or ())
            chat_id = getattr(event, "chat_id", None)
            if not messages or chat_id is None:
                return
            await self.handle_messages(chat_id=int(chat_id), messages=messages)

        async def _on_reaction(update: Any) -> None:
            await self.handle_reaction_update(update)

        async def _on_edited(event: Any) -> None:
            await self.handle_edited_message_reactions(event)

        # Listen broadly and short-circuit on `source_chat.peer_id` in O(1) so
        # changing the control group live via `/setgroup` works without restart.
        self._client.add_event_handler(_on_new_message, events.NewMessage())
        self._client.add_event_handler(_on_album, events.Album())
        self._client.add_event_handler(
            _on_reaction,
            events.Raw(types.UpdateMessageReactions),
        )
        self._client.add_event_handler(_on_edited, events.MessageEdited())

    def register_bot_reaction_handler(self, bot_client: Any) -> None:
        """Attach bot-side reaction listener (fires when the bot is admin in the control group)."""

        async def _on_bot_reaction(update: Any) -> None:
            await self.handle_bot_reaction_update(update)

        bot_client.add_event_handler(
            _on_bot_reaction,
            events.Raw(types.UpdateBotMessageReaction),
        )

    async def _resolve_matching_source(self, chat_id: int) -> SourceChatRecord | None:
        """Match `chat_id` against the control group, auto-syncing basic->supergroup migrations."""
        source = self._store.get_source_chat()
        if source is None:
            return None
        if chat_id == source.peer_id:
            return source

        # Only probe migration if stored source is a legacy basic group and event is a supergroup.
        is_legacy_basic = _SUPERGROUP_PEER_ID_THRESHOLD < source.peer_id < 0
        is_supergroup_event = chat_id < _SUPERGROUP_PEER_ID_THRESHOLD
        if not (is_legacy_basic and is_supergroup_event):
            return None

        cache = getattr(self._peers, "cache", None)
        if cache is not None:
            cached_chat = cache.entities_by_id.get(source.peer_id)
            migrated_to = getattr(cached_chat, "migrated_to", None)
            migrated_channel_id = getattr(migrated_to, "channel_id", None)
            if (
                isinstance(migrated_channel_id, int)
                and -(1_000_000_000_000 + migrated_channel_id) == chat_id
            ):
                synced = await sync_migrated_source_chat(self._store, self._peers, use_cached=True)
                return synced if synced is not None and synced.peer_id == chat_id else None

        now = self._clock()
        if (
            self._last_migration_probe_at is not None
            and now - self._last_migration_probe_at < _MIGRATION_PROBE_COOLDOWN_SECONDS
        ):
            return None
        self._last_migration_probe_at = now
        synced = await sync_migrated_source_chat(self._store, self._peers, use_cached=False)
        return synced if synced is not None and synced.peer_id == chat_id else None

    async def _fetch_single_message(self, source_peer: ResolvedPeer, msg_id: int) -> Any | None:
        get_messages = getattr(self._client, "get_messages", None)
        if not callable(get_messages):
            return None
        try:
            fetched = await get_messages(source_peer.input_peer, ids=msg_id)
        except errors.RPCError as err:
            logger.debug("Não foi possível buscar mensagem %s após reação: %s", msg_id, err)
            return None
        if isinstance(fetched, list):
            return fetched[0] if fetched else None
        return fetched

    async def _fetch_full_reactions(self, source_peer: ResolvedPeer, msg_id: int) -> Any | None:
        if not callable(self._client):
            return None
        try:
            result = await self._client(
                functions.messages.GetMessagesReactionsRequest(
                    peer=source_peer.input_peer,
                    id=[msg_id],
                )
            )
        except errors.RPCError as err:
            logger.debug("Não foi possível consultar reações completas da msg %s: %s", msg_id, err)
            return None
        for upd in getattr(result, "updates", None) or ():
            if (
                isinstance(upd, types.UpdateMessageReactions)
                and int(getattr(upd, "msg_id", 0)) == msg_id
            ):
                return getattr(upd, "reactions", None)
        return None

    async def _collect_repost_message_ids(
        self,
        source_peer: ResolvedPeer,
        target_msg: Any,
    ) -> list[int]:
        msg_id = int(target_msg.id)
        grouped_id = getattr(target_msg, "grouped_id", None)
        if grouped_id is None:
            return [msg_id]

        get_messages = getattr(self._client, "get_messages", None)
        if not callable(get_messages):
            return [msg_id]

        window_ids = list(range(max(1, msg_id - 10), msg_id + 11))
        try:
            fetched = await get_messages(source_peer.input_peer, ids=window_ids)
        except errors.RPCError as err:
            logger.debug("Não foi possível buscar álbum da msg %s: %s", msg_id, err)
            return [msg_id]

        items = fetched if isinstance(fetched, list) else [fetched]
        siblings = [
            int(item.id)
            for item in items
            if item is not None
            and isinstance(getattr(item, "id", None), int)
            and getattr(item, "grouped_id", None) == grouped_id
            and not _is_service_message(item)
        ]
        return sorted(set(siblings)) if siblings else [msg_id]

    async def _record_added_own_reaction(
        self,
        chat_id: int,
        msg_id: int,
        reactions: Any,
    ) -> bool:
        my_reactions = _extract_own_reactions(
            reactions,
            owner_user_id=self._owner_user_id,
        )
        async with self._reaction_lock:
            return bool(self._own_reactions.record_and_added(chat_id, msg_id, my_reactions))

    async def _is_repostable_bot_message(self, target_msg: Any) -> bool:
        if _is_service_message(target_msg) or _is_command_message(target_msg):
            return False
        if getattr(target_msg, "sender_id", None) in self._ignored_sender_ids:
            return False
        return await _is_bot_sender(target_msg, self._peers)

    async def _repost_to_control_group(
        self,
        source_peer: ResolvedPeer,
        source_msg_ids: list[int],
    ) -> list[Any]:
        payload: int | list[int] = (
            source_msg_ids[0] if len(source_msg_ids) == 1 else source_msg_ids
        )
        try:
            forwarded = await self._client.forward_messages(
                entity=source_peer.input_peer,
                messages=payload,
                from_peer=source_peer.input_peer,
                drop_author=True,
                drop_media_captions=True,
            )
        except errors.RPCError as err:
            logger.warning(
                "Não foi possível reencaminhar mensagem %s no grupo de controle após reação: %s",
                source_msg_ids,
                err,
            )
            return []

        items = forwarded if isinstance(forwarded, list) else [forwarded]
        return [
            msg
            for msg in items
            if msg is not None and isinstance(getattr(msg, "id", None), int)
        ]

    def _can_repost_now(self) -> bool:
        if self._store.is_paused():
            return False
        active = self._store.get_active_profile()
        return active is not None and bool(active.targets)

    async def _repost_reacted_bot_message(
        self,
        source_peer: ResolvedPeer,
        msg_id: int,
        *,
        pre_fetched_msg: Any | None = None,
    ) -> ForwardBatchResult | None:
        if not self._can_repost_now():
            return None
        target_msg = (
            pre_fetched_msg
            if pre_fetched_msg is not None
            else await self._fetch_single_message(source_peer, msg_id)
        )
        if target_msg is None or not await self._is_repostable_bot_message(target_msg):
            return None

        source_msg_ids = await self._collect_repost_message_ids(source_peer, target_msg)
        reposted = await self._repost_to_control_group(source_peer, source_msg_ids)
        if not reposted:
            return None

        logger.info(
            "Reação em mensagem de bot (msg=%s) — reencaminhado no grupo sem tag/legenda "
            "como msg=%s.",
            source_msg_ids,
            [int(msg.id) for msg in reposted],
        )
        return await self.handle_messages(chat_id=source_peer.peer_id, messages=reposted)

    async def _process_user_reactions(
        self,
        *,
        chat_id: int,
        msg_id: int,
        raw_reactions: Any,
        pre_fetched_msg: Any | None = None,
    ) -> ForwardBatchResult | None:
        source_record = await self._resolve_matching_source(chat_id)
        if source_record is None:
            return None

        reactions_are_min = raw_reactions is None or bool(getattr(raw_reactions, "min", False))
        if not reactions_are_min:
            # Always keep the own-reaction baseline synchronized even when paused/inactive
            # so removals/additions during pause never cause stale triggers after resume.
            added = await self._record_added_own_reaction(chat_id, msg_id, raw_reactions)
            if not added or not self._can_repost_now():
                return None
        elif not self._can_repost_now():
            return None

        try:
            source_peer = await self._peers.resolve_peer_id(source_record.peer_id)
        except PeerResolutionError as err:
            logger.debug("Não foi possível resolver remetente ao processar reação: %s", err)
            return None

        target_msg = (
            pre_fetched_msg
            if pre_fetched_msg is not None
            else await self._fetch_single_message(source_peer, msg_id)
        )
        if target_msg is None:
            return None

        if reactions_are_min:
            full_reactions = getattr(target_msg, "reactions", None)
            if full_reactions is None or bool(getattr(full_reactions, "min", False)):
                full_reactions = await self._fetch_full_reactions(source_peer, msg_id)
            if not await self._record_added_own_reaction(chat_id, msg_id, full_reactions):
                return None

        return await self._repost_reacted_bot_message(
            source_peer,
            msg_id,
            pre_fetched_msg=target_msg,
        )

    async def handle_reaction_update(self, update: Any) -> ForwardBatchResult | None:
        """Repost a reacted bot message in the control group without forward tag or caption.

        When the owner adds a reaction to a message sent by another bot in the
        control group, the message (or its full album) is forwarded back into
        the control group with ``drop_author=True`` and ``drop_media_captions=True``,
        then evaluated by the unchanged :meth:`handle_messages` pipeline.
        """
        peer = getattr(update, "peer", None)
        msg_id = getattr(update, "msg_id", None)
        if peer is None or not isinstance(msg_id, int) or msg_id <= 0:
            return None
        try:
            chat_id = int(utils.get_peer_id(peer))
        except (TypeError, ValueError):
            return None
        return await self._process_user_reactions(
            chat_id=chat_id,
            msg_id=msg_id,
            raw_reactions=getattr(update, "reactions", None),
        )

    async def handle_edited_message_reactions(self, event: Any) -> ForwardBatchResult | None:
        """Fallback reaction detector when Telegram emits a reaction change as MessageEdited."""
        message = getattr(event, "message", None)
        chat_id = getattr(event, "chat_id", None)
        if message is None or chat_id is None:
            return None
        reactions = getattr(message, "reactions", None)
        msg_id = getattr(message, "id", None)
        if not isinstance(msg_id, int) or msg_id <= 0:
            return None
        resolved_chat_id = int(chat_id)
        if reactions is None:
            async with self._reaction_lock:
                self._own_reactions.record_and_added(resolved_chat_id, msg_id, frozenset())
            return None
        return await self._process_user_reactions(
            chat_id=resolved_chat_id,
            msg_id=msg_id,
            raw_reactions=reactions,
            pre_fetched_msg=message,
        )

    async def handle_bot_reaction_update(self, update: Any) -> ForwardBatchResult | None:
        """Handle `UpdateBotMessageReaction` from the control bot when it has admin rights."""
        if self._owner_user_id is None:
            return None
        peer = getattr(update, "peer", None)
        actor = getattr(update, "actor", None)
        msg_id = getattr(update, "msg_id", None)
        if peer is None or actor is None or not isinstance(msg_id, int) or msg_id <= 0:
            return None
        try:
            chat_id = int(utils.get_peer_id(peer))
            actor_id = int(utils.get_peer_id(actor))
        except (TypeError, ValueError):
            return None
        if actor_id != self._owner_user_id:
            return None

        source_record = await self._resolve_matching_source(chat_id)
        if source_record is None:
            return None

        old_keys = _extract_reaction_list_keys(getattr(update, "old_reactions", None))
        new_keys = _extract_reaction_list_keys(getattr(update, "new_reactions", None))
        async with self._reaction_lock:
            added_vs_cache = self._own_reactions.record_and_added(chat_id, msg_id, new_keys)
        if not (new_keys - old_keys) or not added_vs_cache or not self._can_repost_now():
            return None

        try:
            source_peer = await self._peers.resolve_peer_id(source_record.peer_id)
        except PeerResolutionError as err:
            logger.debug("Não foi possível resolver remetente ao processar reação do bot: %s", err)
            return None
        return await self._repost_reacted_bot_message(source_peer, msg_id)

    async def _check_profile_filters(
        self,
        profile: ProfileRecord,
        valid_messages: Sequence[Any],
    ) -> str | None:
        options = profile.options
        if options.ignore_bots:
            for msg in valid_messages:
                if await _is_bot_sender(msg, self._peers):
                    return "bot_sender"
        if options.only_own_messages and not all(
            bool(getattr(msg, "out", False)) for msg in valid_messages
        ):
            return "not_own_message"
        if options.ignore_links and any_message_has_link(valid_messages):
            return "link_ignored"
        return None

    async def handle_messages(
        self,
        chat_id: int,
        messages: Sequence[Any],
    ) -> ForwardBatchResult:
        """Evaluate guards, active profile rules, and forward (or queue for confirmation)."""
        valid_messages = [msg for msg in messages if isinstance(getattr(msg, "id", None), int)]
        raw_ids = tuple(int(msg.id) for msg in valid_messages)
        if not valid_messages:
            return ForwardBatchResult(chat_id, (), skipped_reason="empty_batch")

        source_record = await self._resolve_matching_source(chat_id)
        if source_record is None:
            return ForwardBatchResult(chat_id, raw_ids, skipped_reason="unknown_source")

        if self._ignored_sender_ids and any(
            getattr(msg, "sender_id", None) in self._ignored_sender_ids for msg in valid_messages
        ):
            return ForwardBatchResult(chat_id, raw_ids, skipped_reason="ignored_sender")

        if any(_is_service_message(msg) for msg in valid_messages):
            return ForwardBatchResult(chat_id, raw_ids, skipped_reason="service_message")

        if any(_is_command_message(msg) for msg in valid_messages):
            return ForwardBatchResult(chat_id, raw_ids, skipped_reason="command")

        if self._store.is_paused():
            return ForwardBatchResult(chat_id, raw_ids, skipped_reason="paused")

        active_profile = self._store.get_active_profile()
        if active_profile is None:
            return ForwardBatchResult(chat_id, raw_ids, skipped_reason="no_active_profile")
        if not active_profile.targets:
            return ForwardBatchResult(
                chat_id,
                raw_ids,
                profile_name=active_profile.name,
                skipped_reason="no_targets",
            )

        skip_reason = await self._check_profile_filters(active_profile, valid_messages)
        if skip_reason is not None:
            return ForwardBatchResult(
                chat_id,
                raw_ids,
                profile_name=active_profile.name,
                skipped_reason=skip_reason,
            )

        if active_profile.options.confirm_before_forward:
            async with self._dispatch_lock:
                unseen_ids = self._seen.filter_unseen_and_mark(source_record.peer_id, raw_ids)
                if not unseen_ids:
                    return ForwardBatchResult(
                        chat_id,
                        raw_ids,
                        profile_name=active_profile.name,
                        skipped_reason="duplicate",
                    )
                pending = self._enqueue_pending(
                    source_chat_id=source_record.peer_id,
                    message_ids=unseen_ids,
                    profile=active_profile,
                )

            if self._on_confirmation_requested is not None:
                try:
                    await self._on_confirmation_requested(pending)
                except Exception as err:
                    self._pending.pop(pending.token, None)
                    logger.warning("Falha ao enviar botão de confirmação no grupo: %s", err)
                    return ForwardBatchResult(
                        source_chat_id=source_record.peer_id,
                        message_ids=pending.message_ids,
                        profile_name=active_profile.name,
                        skipped_reason="confirmation_request_failed",
                    )
            return ForwardBatchResult(
                source_chat_id=source_record.peer_id,
                message_ids=pending.message_ids,
                profile_name=active_profile.name,
                skipped_reason="awaiting_confirmation",
                pending_token=pending.token,
            )

        async with self._dispatch_lock:
            unseen_ids = self._seen.filter_unseen_and_mark(source_record.peer_id, raw_ids)
            if not unseen_ids:
                return ForwardBatchResult(
                    chat_id,
                    raw_ids,
                    profile_name=active_profile.name,
                    skipped_reason="duplicate",
                )

            result = await self._execute_forward_batch(
                source_peer_id=source_record.peer_id,
                profile=active_profile,
                message_ids=unseen_ids,
            )

        if result.skipped_reason is not None or not result.deliveries:
            return result

        self._record_stats(active_profile, result)
        logger.info(
            "Perfil %r (msg=%s): %d/%d destinatário(s) entregues.",
            active_profile.name,
            list(result.message_ids),
            result.succeeded_count,
            len(result.deliveries),
        )
        if self._on_batch_completed is not None:
            try:
                await self._on_batch_completed(active_profile, result)
            except Exception as err:
                logger.warning("Falha ao enviar confirmação do bot no grupo: %s", err)
        return result

    def _record_stats(self, profile: ProfileRecord, result: ForwardBatchResult) -> None:
        self._stats.batches_forwarded += 1
        self._stats.deliveries_succeeded += result.succeeded_count
        self._stats.deliveries_failed += result.failed_count
        self._stats.last_profile_name = profile.name
        self._stats.last_summary = (
            f"{result.succeeded_count}/{len(result.deliveries)} entregue(s)"
        )

    async def _execute_forward_batch(
        self,
        *,
        source_peer_id: int,
        profile: ProfileRecord,
        message_ids: Sequence[int],
        resolved_source: ResolvedPeer | None = None,
    ) -> ForwardBatchResult:
        if resolved_source is not None:
            source_peer = resolved_source
        else:
            try:
                source_peer = await self._peers.resolve_peer_id(source_peer_id)
            except PeerResolutionError as err:
                logger.error(
                    "Não foi possível resolver grupo remetente %s: %s", source_peer_id, err
                )
                return ForwardBatchResult(
                    source_chat_id=source_peer_id,
                    message_ids=tuple(message_ids),
                    profile_name=profile.name,
                    skipped_reason="source_resolution_failed",
                )

        deliveries = await self._dispatch_to_targets(
            source=source_peer,
            target_records=profile.targets,
            options=profile.options,
            message_ids=message_ids,
        )
        return ForwardBatchResult(
            source_chat_id=source_peer.peer_id,
            message_ids=tuple(message_ids),
            profile_name=profile.name,
            deliveries=tuple(deliveries),
        )

    async def _wait_for_pacing(self, delay_seconds: float) -> None:
        """Enforce minimum monotonic interval between consecutive forwards (targets and posts)."""
        if delay_seconds <= 0 or self._last_send_at is None:
            return
        elapsed = self._clock() - self._last_send_at
        remaining = delay_seconds - elapsed
        if remaining > 0:
            await self._sleep(remaining)

    async def _dispatch_to_targets(
        self,
        *,
        source: ResolvedPeer,
        target_records: Sequence[TargetRecord],
        options: ProfileOptions,
        message_ids: Sequence[int],
    ) -> list[TargetDeliveryResult]:
        # Filter out self-loop targets as defense in depth.
        safe_records = [rec for rec in target_records if rec.peer_id != source.peer_id]
        deliveries: list[TargetDeliveryResult] = []

        for idx, record in enumerate(safe_records):
            try:
                target_peer = await self._peers.resolve_peer_id(record.peer_id)
            except PeerResolutionError as err:
                fallback = _fallback_peer_from_record(record)
                logger.warning("Destinatário %s indisponível: %s", fallback.display_summary(), err)
                deliveries.append(TargetDeliveryResult(target=fallback, ok=False, error=str(err)))
                continue

            if target_peer.peer_id == source.peer_id:
                logger.warning(
                    "Destinatário %s resolveu para o próprio grupo remetente; ignorando para "
                    "evitar loop.",
                    target_peer.display_summary(),
                )
                continue

            await self._wait_for_pacing(options.forward_delay_seconds)
            outcome, abort_batch = await self._forward_single_target(
                source=source,
                target=target_peer,
                options=options,
                message_ids=message_ids,
            )
            self._last_send_at = self._clock()
            deliveries.append(outcome)

            if abort_batch:
                for remaining_rec in safe_records[idx + 1 :]:
                    deliveries.append(
                        TargetDeliveryResult(
                            target=_fallback_peer_from_record(remaining_rec),
                            ok=False,
                            error=outcome.error,
                        )
                    )
                break

        return deliveries

    async def _retry_after_flood_wait(
        self,
        source: ResolvedPeer,
        target: ResolvedPeer,
        options: ProfileOptions,
        payload: int | list[int],
        wait_seconds: int,
    ) -> TargetDeliveryResult:
        if wait_seconds > options.max_flood_wait_seconds:
            reason = (
                f"FloodWait de {wait_seconds}s excede max_flood_wait_seconds="
                f"{options.max_flood_wait_seconds}s"
            )
            logger.error("Abortando envio para %s: %s", target.display_summary(), reason)
            return TargetDeliveryResult(target=target, ok=False, error=reason)

        sleep_for = wait_seconds + 1
        logger.warning(
            "FloodWait (%ds) ao enviar para %s. Aguardando %ds para tentar novamente...",
            wait_seconds,
            target.display_summary(),
            sleep_for,
        )
        await self._sleep(float(sleep_for))
        try:
            await self._client.forward_messages(
                entity=target.input_peer,
                messages=payload,
                from_peer=source.input_peer,
                drop_author=options.drop_author,
            )
            return TargetDeliveryResult(target=target, ok=True, retried_after_flood_wait=True)
        except errors.RPCError as retry_err:
            reason = f"Falha após FloodWait: {type(retry_err).__name__}: {retry_err}"
            logger.error("Erro ao encaminhar para %s: %s", target.display_summary(), reason)
            return TargetDeliveryResult(
                target=target,
                ok=False,
                error=reason,
                retried_after_flood_wait=True,
            )

    async def _forward_single_target(
        self,
        *,
        source: ResolvedPeer,
        target: ResolvedPeer,
        options: ProfileOptions,
        message_ids: Sequence[int],
    ) -> tuple[TargetDeliveryResult, bool]:
        """Forward to one target. Returns `(result, abort_remaining_targets)`."""
        payload: int | list[int] = (
            message_ids[0] if len(message_ids) == 1 else list(message_ids)
        )

        try:
            await self._client.forward_messages(
                entity=target.input_peer,
                messages=payload,
                from_peer=source.input_peer,
                drop_author=options.drop_author,
            )
            logger.debug("Encaminhado para %s.", target.display_summary())
            return TargetDeliveryResult(target=target, ok=True), False

        except (errors.FloodWaitError, errors.SlowModeWaitError) as err:
            wait_seconds = int(getattr(err, "seconds", 0))
            result = await self._retry_after_flood_wait(
                source, target, options, payload, wait_seconds
            )
            return result, False

        except errors.ChatForwardsRestrictedError:
            reason = (
                f"O chat remetente {source.title!r} bloqueia encaminhamentos "
                "(conteúdo protegido / noforwards)."
            )
            logger.error("%s", reason)
            return TargetDeliveryResult(target=target, ok=False, error=reason), True

        except errors.PeerFloodError:
            reason = (
                "Telegram limitou envios desta conta (PeerFloodError). "
                "Interrompendo lote atual para proteger a conta."
            )
            logger.error("%s", reason)
            return TargetDeliveryResult(target=target, ok=False, error=reason), True

        except errors.RPCError as err:
            reason = f"{type(err).__name__}: {err}"
            logger.warning("Falha ao encaminhar para %s: %s", target.display_summary(), reason)
            return TargetDeliveryResult(target=target, ok=False, error=reason), False
