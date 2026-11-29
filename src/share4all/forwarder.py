"""Core MTProto forwarding engine with SQLite active-profile routing and failure isolation."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from telethon import errors, events

from share4all.links import ContentPolicyDecision, evaluate_content_policy
from share4all.peers import PeerDirectory, PeerKind, PeerResolutionError, ResolvedPeer
from share4all.storage import ProfileOptions, ProfileRecord, ShareStore, TargetRecord

logger = logging.getLogger(__name__)

SleepFn = Callable[[float], Awaitable[None]]
ClockFn = Callable[[], float]
BatchCallback = Callable[[ProfileRecord, "ForwardBatchResult"], Awaitable[None]]
ConfirmationCallback = Callable[["PendingConfirmation"], Awaitable[None]]

_DEFAULT_DEDUP_CACHE_SIZE = 2048
_DEFAULT_MAX_PENDING = 256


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
    drop_media_captions: bool = False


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
        self._ignored_sender_ids = ignored_sender_ids
        self._on_batch_completed = on_batch_completed
        self._on_confirmation_requested = on_confirmation_requested
        self._sleep = sleep
        self._clock = clock
        self._seen = _BoundedSeenMessages(max_size=dedup_cache_size)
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
        drop_media_captions: bool = False,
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
            created_at=time.monotonic(),
            drop_media_captions=drop_media_captions,
        )
        self._pending[token] = pending
        while len(self._pending) > self._max_pending:
            self._pending.popitem(last=False)
        return pending

    async def _reevaluate_pending_policy(
        self,
        source_peer: ResolvedPeer,
        pending: PendingConfirmation,
        profile: ProfileRecord,
    ) -> ContentPolicyDecision:
        """Re-fetch edited messages before confirming so edits respect current content rules."""
        get_messages = getattr(self._client, "get_messages", None)
        if not callable(get_messages):
            return ContentPolicyDecision(
                allow=True,
                drop_media_captions=pending.drop_media_captions,
            )
        try:
            fetched = await get_messages(source_peer.input_peer, ids=list(pending.message_ids))
        except errors.RPCError as err:
            logger.debug("Não foi possível reler mensagem antes de confirmar: %s", err)
            return ContentPolicyDecision(
                allow=True,
                drop_media_captions=pending.drop_media_captions,
            )

        items = [fetched] if not isinstance(fetched, list) else fetched
        live_messages = [msg for msg in items if msg is not None]
        if not live_messages:
            return ContentPolicyDecision(allow=False, skip_reason="message_deleted")
        return evaluate_content_policy(
            live_messages,
            only_links=profile.options.only_links,
            only_media=profile.options.only_media,
        )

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

        decision = await self._reevaluate_pending_policy(source_peer, pending, profile)
        if not decision.allow:
            return profile, ForwardBatchResult(
                source_chat_id=pending.source_chat_id,
                message_ids=pending.message_ids,
                profile_name=profile.name,
                skipped_reason=decision.skip_reason,
            )

        async with self._dispatch_lock:
            result = await self._execute_forward_batch(
                source_peer_id=pending.source_chat_id,
                profile=profile,
                message_ids=pending.message_ids,
                drop_media_captions=decision.drop_media_captions,
                resolved_source=source_peer,
            )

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
        """Attach Telethon NewMessage and Album listeners to the personal account client."""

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

        # Listen broadly and short-circuit on `source_chat.peer_id` in O(1) so
        # changing the control group live via `/setgroup` works without restart.
        self._client.add_event_handler(_on_new_message, events.NewMessage())
        self._client.add_event_handler(_on_album, events.Album())

    async def _evaluate_profile_policy(
        self,
        profile: ProfileRecord,
        valid_messages: Sequence[Any],
    ) -> ContentPolicyDecision:
        options = profile.options
        if options.ignore_bots:
            for msg in valid_messages:
                if await _is_bot_sender(msg, self._peers):
                    return ContentPolicyDecision(allow=False, skip_reason="bot_sender")
        if options.only_own_messages and not all(
            bool(getattr(msg, "out", False)) for msg in valid_messages
        ):
            return ContentPolicyDecision(allow=False, skip_reason="not_own_message")
        return evaluate_content_policy(
            valid_messages,
            only_links=options.only_links,
            only_media=options.only_media,
        )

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

        source_record = self._store.get_source_chat()
        if source_record is None or chat_id != source_record.peer_id:
            return ForwardBatchResult(chat_id, raw_ids, skipped_reason="unknown_source")

        if self._ignored_sender_ids and any(
            getattr(msg, "sender_id", None) in self._ignored_sender_ids for msg in valid_messages
        ):
            return ForwardBatchResult(chat_id, raw_ids, skipped_reason="ignored_sender")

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

        decision = await self._evaluate_profile_policy(active_profile, valid_messages)
        if not decision.allow:
            return ForwardBatchResult(
                chat_id,
                raw_ids,
                profile_name=active_profile.name,
                skipped_reason=decision.skip_reason,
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
                    drop_media_captions=decision.drop_media_captions,
                )

            if self._on_confirmation_requested is not None:
                try:
                    await self._on_confirmation_requested(pending)
                except Exception as err:
                    logger.warning("Falha ao enviar botão de confirmação no grupo: %s", err)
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
                drop_media_captions=decision.drop_media_captions,
            )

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
            f"{result.succeeded_count}/{len(result.deliveries)} entregues"
        )

    async def _execute_forward_batch(
        self,
        *,
        source_peer_id: int,
        profile: ProfileRecord,
        message_ids: Sequence[int],
        drop_media_captions: bool = False,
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
            drop_media_captions=drop_media_captions,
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
        drop_media_captions: bool = False,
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

            await self._wait_for_pacing(options.forward_delay_seconds)
            outcome, abort_batch = await self._forward_single_target(
                source=source,
                target=target_peer,
                options=options,
                message_ids=message_ids,
                drop_media_captions=drop_media_captions,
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

    async def _call_forward_rpc(
        self,
        *,
        source: ResolvedPeer,
        target: ResolvedPeer,
        options: ProfileOptions,
        payload: int | list[int],
        drop_media_captions: bool,
    ) -> None:
        # Telegram MTProto requires `drop_author=True` whenever `drop_media_captions=True`.
        effective_drop_author = options.drop_author or drop_media_captions
        if drop_media_captions:
            await self._client.forward_messages(
                entity=target.input_peer,
                messages=payload,
                from_peer=source.input_peer,
                drop_author=effective_drop_author,
                drop_media_captions=True,
            )
        else:
            await self._client.forward_messages(
                entity=target.input_peer,
                messages=payload,
                from_peer=source.input_peer,
                drop_author=effective_drop_author,
            )

    async def _retry_after_flood_wait(
        self,
        source: ResolvedPeer,
        target: ResolvedPeer,
        options: ProfileOptions,
        payload: int | list[int],
        wait_seconds: int,
        *,
        drop_media_captions: bool = False,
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
            await self._call_forward_rpc(
                source=source,
                target=target,
                options=options,
                payload=payload,
                drop_media_captions=drop_media_captions,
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
        drop_media_captions: bool = False,
    ) -> tuple[TargetDeliveryResult, bool]:
        """Forward to one target. Returns `(result, abort_remaining_targets)`."""
        payload: int | list[int] = (
            message_ids[0] if len(message_ids) == 1 else list(message_ids)
        )

        try:
            await self._call_forward_rpc(
                source=source,
                target=target,
                options=options,
                payload=payload,
                drop_media_captions=drop_media_captions,
            )
            logger.debug("Encaminhado para %s.", target.display_summary())
            return TargetDeliveryResult(target=target, ok=True), False

        except (errors.FloodWaitError, errors.SlowModeWaitError) as err:
            wait_seconds = int(getattr(err, "seconds", 0))
            result = await self._retry_after_flood_wait(
                source,
                target,
                options,
                payload,
                wait_seconds,
                drop_media_captions=drop_media_captions,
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
