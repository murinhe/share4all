"""Core MTProto forwarding engine with SQLite active-profile routing and failure isolation."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from telethon import errors, events

from share4all.links import any_message_has_link
from share4all.peers import PeerDirectory, PeerKind, PeerResolutionError, ResolvedPeer
from share4all.storage import ProfileOptions, ProfileRecord, ShareStore, TargetRecord

logger = logging.getLogger(__name__)

SleepFn = Callable[[float], Awaitable[None]]
BatchCallback = Callable[[ProfileRecord, "ForwardBatchResult"], Awaitable[None]]

_DEFAULT_DEDUP_CACHE_SIZE = 2048


@dataclass(frozen=True, slots=True)
class TargetDeliveryResult:
    """Outcome of forwarding a message batch to a single recipient."""

    target: ResolvedPeer
    ok: bool
    error: str | None = None
    retried_after_flood_wait: bool = False


@dataclass(frozen=True, slots=True)
class ForwardBatchResult:
    """Structured outcome for processing a single message or media album."""

    source_chat_id: int
    message_ids: tuple[int, ...]
    profile_name: str | None = None
    skipped_reason: str | None = None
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
        sleep: SleepFn = asyncio.sleep,
        dedup_cache_size: int = _DEFAULT_DEDUP_CACHE_SIZE,
    ) -> None:
        self._client = client
        self._store = store
        self._peers = peers
        self._ignored_sender_ids = ignored_sender_ids
        self._on_batch_completed = on_batch_completed
        self._sleep = sleep
        self._seen = _BoundedSeenMessages(max_size=dedup_cache_size)
        self._dispatch_lock = asyncio.Lock()
        self._stats = ForwardStats()

    @property
    def stats(self) -> ForwardStats:
        return self._stats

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

    async def handle_messages(
        self,
        chat_id: int,
        messages: Sequence[Any],
    ) -> ForwardBatchResult:
        """Evaluate guards, active profile rules, and forward qualifying messages."""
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

        options = active_profile.options
        if options.only_own_messages and not all(
            bool(getattr(msg, "out", False)) for msg in valid_messages
        ):
            return ForwardBatchResult(
                chat_id,
                raw_ids,
                profile_name=active_profile.name,
                skipped_reason="not_own_message",
            )

        if options.only_links and not any_message_has_link(valid_messages):
            return ForwardBatchResult(
                chat_id,
                raw_ids,
                profile_name=active_profile.name,
                skipped_reason="no_link",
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
    ) -> ForwardBatchResult:
        try:
            source_peer = await self._peers.resolve_peer_id(source_peer_id)
        except PeerResolutionError as err:
            logger.error("Não foi possível resolver grupo remetente %s: %s", source_peer_id, err)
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
        total = len(safe_records)

        for idx, record in enumerate(safe_records):
            try:
                target_peer = await self._peers.resolve_peer_id(record.peer_id)
            except PeerResolutionError as err:
                fallback = _fallback_peer_from_record(record)
                logger.warning("Destinatário %s indisponível: %s", fallback.display_summary(), err)
                deliveries.append(TargetDeliveryResult(target=fallback, ok=False, error=str(err)))
                continue

            outcome, abort_batch = await self._forward_single_target(
                source=source,
                target=target_peer,
                options=options,
                message_ids=message_ids,
            )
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

            if idx < total - 1 and options.forward_delay_seconds > 0:
                await self._sleep(options.forward_delay_seconds)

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

        except errors.FloodWaitError as err:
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
