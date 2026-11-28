"""Core MTProto forwarding engine with deduplication, pacing, and failure isolation."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from telethon import errors, events, utils

from share4all.links import any_message_has_link
from share4all.peers import ResolvedPeer, ResolvedRouting

logger = logging.getLogger(__name__)

SleepFn = Callable[[float], Awaitable[None]]

_DEFAULT_DEDUP_CACHE_SIZE = 2048


@dataclass(frozen=True, slots=True)
class ForwardOptions:
    """Behavior toggles and safety bounds for message forwarding."""

    only_links: bool = True
    drop_author: bool = True
    only_own_messages: bool = False
    forward_delay_seconds: float = 0.5
    max_flood_wait_seconds: int = 60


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
    skipped_reason: str | None = None
    deliveries: tuple[TargetDeliveryResult, ...] = ()

    @property
    def succeeded_count(self) -> int:
        return sum(1 for item in self.deliveries if item.ok)

    @property
    def failed_count(self) -> int:
        return sum(1 for item in self.deliveries if not item.ok)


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


class ForwardingEngine:
    """Listens to source Telegram chats and forwards qualifying messages to targets."""

    def __init__(
        self,
        client: Any,
        routing: ResolvedRouting,
        options: ForwardOptions,
        *,
        sleep: SleepFn = asyncio.sleep,
        dedup_cache_size: int = _DEFAULT_DEDUP_CACHE_SIZE,
    ) -> None:
        self._client = client
        self._routing = routing
        self._options = options
        self._sleep = sleep
        self._seen = _BoundedSeenMessages(max_size=dedup_cache_size)
        # Serialize forwarding batches to preserve order and enforce pacing across
        # concurrent updates on a personal Telegram account.
        self._dispatch_lock = asyncio.Lock()

    @property
    def routing(self) -> ResolvedRouting:
        return self._routing

    @property
    def options(self) -> ForwardOptions:
        return self._options

    def register_handlers(self) -> None:
        """Attach Telethon NewMessage and Album listeners for the configured source."""
        # Convert marked ID to an exact Peer object so Telethon's `_into_id_set`
        # does not expand positive user IDs into chat/channel variants.
        source_peers = [utils.get_peer(self._routing.source.peer_id)]

        async def _on_new_message(event: Any) -> None:
            message = getattr(event, "message", None)
            if message is None:
                return
            # Albums are handled atomically by `events.Album` to avoid splitting media.
            if getattr(message, "grouped_id", None) is not None:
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

        self._client.add_event_handler(
            _on_new_message,
            events.NewMessage(chats=source_peers),
        )
        self._client.add_event_handler(
            _on_album,
            events.Album(chats=source_peers),
        )

    async def handle_messages(
        self,
        chat_id: int,
        messages: Sequence[Any],
    ) -> ForwardBatchResult:
        """Evaluate filters and forward a message or album to all configured targets."""
        valid_messages = [msg for msg in messages if isinstance(getattr(msg, "id", None), int)]
        raw_ids = tuple(int(msg.id) for msg in valid_messages)

        if not valid_messages:
            return ForwardBatchResult(
                source_chat_id=chat_id,
                message_ids=(),
                skipped_reason="empty_batch",
            )

        if not self._routing.matches_source(chat_id):
            return ForwardBatchResult(
                source_chat_id=chat_id,
                message_ids=raw_ids,
                skipped_reason="unknown_source",
            )
        source = self._routing.source

        if self._options.only_own_messages and not all(
            bool(getattr(msg, "out", False)) for msg in valid_messages
        ):
            logger.debug(
                "Ignorando mensagem(ns) %s de %s (ONLY_OWN_MESSAGES=true).",
                raw_ids,
                source.title,
            )
            return ForwardBatchResult(
                source_chat_id=chat_id,
                message_ids=raw_ids,
                skipped_reason="not_own_message",
            )

        if self._options.only_links and not any_message_has_link(valid_messages):
            logger.debug(
                "Ignorando mensagem(ns) %s de %s (sem link detectado).",
                raw_ids,
                source.title,
            )
            return ForwardBatchResult(
                source_chat_id=chat_id,
                message_ids=raw_ids,
                skipped_reason="no_link",
            )

        async with self._dispatch_lock:
            unseen_ids = self._seen.filter_unseen_and_mark(source.peer_id, raw_ids)
            if not unseen_ids:
                logger.debug(
                    "Ignorando mensagem(ns) duplicada(s) %s de %s.",
                    raw_ids,
                    source.title,
                )
                return ForwardBatchResult(
                    source_chat_id=chat_id,
                    message_ids=raw_ids,
                    skipped_reason="duplicate",
                )

            deliveries = await self._dispatch_to_targets(source=source, message_ids=unseen_ids)

        result = ForwardBatchResult(
            source_chat_id=source.peer_id,
            message_ids=tuple(unseen_ids),
            deliveries=tuple(deliveries),
        )
        logger.info(
            "Compartilhamento de %s (msg=%s): %d/%d destinatário(s) entregues.",
            source.title,
            list(result.message_ids),
            result.succeeded_count,
            len(result.deliveries),
        )
        return result

    async def _dispatch_to_targets(
        self,
        source: ResolvedPeer,
        message_ids: Sequence[int],
    ) -> list[TargetDeliveryResult]:
        deliveries: list[TargetDeliveryResult] = []
        total = len(self._routing.targets)

        for idx, target in enumerate(self._routing.targets):
            outcome, abort_batch = await self._forward_single_target(
                source=source,
                target=target,
                message_ids=message_ids,
            )
            deliveries.append(outcome)

            if abort_batch:
                remaining = self._routing.targets[idx + 1 :]
                for skipped_target in remaining:
                    deliveries.append(
                        TargetDeliveryResult(
                            target=skipped_target,
                            ok=False,
                            error=outcome.error,
                        )
                    )
                break

            if idx < total - 1 and self._options.forward_delay_seconds > 0:
                await self._sleep(self._options.forward_delay_seconds)

        return deliveries

    async def _retry_after_flood_wait(
        self,
        source: ResolvedPeer,
        target: ResolvedPeer,
        payload: int | list[int],
        wait_seconds: int,
    ) -> TargetDeliveryResult:
        if wait_seconds > self._options.max_flood_wait_seconds:
            reason = (
                f"FloodWait de {wait_seconds}s excede MAX_FLOOD_WAIT_SECONDS="
                f"{self._options.max_flood_wait_seconds}s"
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
                drop_author=self._options.drop_author,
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
        source: ResolvedPeer,
        target: ResolvedPeer,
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
                drop_author=self._options.drop_author,
            )
            logger.debug("Encaminhado para %s.", target.display_summary())
            return TargetDeliveryResult(target=target, ok=True), False

        except errors.FloodWaitError as err:
            wait_seconds = int(getattr(err, "seconds", 0))
            result = await self._retry_after_flood_wait(source, target, payload, wait_seconds)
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
