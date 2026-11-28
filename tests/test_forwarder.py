"""Unit tests for ForwardingEngine filtering, pacing, retries, albums, and isolation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from telethon import errors, events
from telethon.tl import types

from share4all.forwarder import ForwardingEngine, ForwardOptions
from share4all.peers import PeerKind, ResolvedPeer, ResolvedRouting


@dataclass
class FakeMessage:
    id: int
    raw_text: str = ""
    out: bool = False
    grouped_id: int | None = None
    entities: list[Any] | None = None
    web_page: Any = None
    media: Any = None
    reply_markup: Any = None


@dataclass
class FakeNewMessageEvent:
    chat_id: int
    message: FakeMessage


@dataclass
class FakeAlbumEvent:
    chat_id: int
    messages: list[FakeMessage]


class FakeForwardClient:
    """In-memory Telethon client double tracking forwarded messages and event handlers."""

    def __init__(self, target_behaviors: dict[int, list[Exception | None]] | None = None) -> None:
        self._behaviors: dict[int, list[Exception | None]] = {
            peer_id: list(seq) for peer_id, seq in (target_behaviors or {}).items()
        }
        self.calls: list[dict[str, Any]] = []
        self.handlers: list[tuple[Any, Any]] = []

    def add_event_handler(self, callback: Any, event: Any) -> None:
        self.handlers.append((callback, event))

    async def forward_messages(
        self,
        *,
        entity: Any,
        messages: int | list[int],
        from_peer: Any,
        drop_author: bool,
    ) -> list[Any]:
        target_id = self._extract_peer_id(entity)
        self.calls.append(
            {
                "entity": entity,
                "target_id": target_id,
                "messages": messages,
                "from_peer": from_peer,
                "drop_author": drop_author,
            }
        )
        queue = self._behaviors.get(target_id)
        if queue:
            action = queue.pop(0)
            if action is not None:
                raise action
        return []

    @staticmethod
    def _extract_peer_id(input_peer: Any) -> int:
        if isinstance(input_peer, types.InputPeerUser):
            return int(input_peer.user_id)
        if isinstance(input_peer, types.InputPeerChat):
            return -int(input_peer.chat_id)
        if isinstance(input_peer, types.InputPeerChannel):
            return -(1_000_000_000_000 + int(input_peer.channel_id))
        raise AssertionError(f"Unsupported input_peer: {input_peer!r}")


def _make_routing() -> ResolvedRouting:
    source = ResolvedPeer(
        peer_id=-1001000000001,
        input_peer=types.InputPeerChannel(channel_id=1000000001, access_hash=1),
        kind=PeerKind.SUPERGROUP,
        title="Grupo Origem",
        is_public=False,
    )
    targets = (
        ResolvedPeer(
            peer_id=2001,
            input_peer=types.InputPeerUser(user_id=2001, access_hash=2),
            kind=PeerKind.USER,
            title="Perfil Privado",
            is_public=False,
        ),
        ResolvedPeer(
            peer_id=-3002,
            input_peer=types.InputPeerChat(chat_id=3002),
            kind=PeerKind.GROUP,
            title="Grupo Privado",
            is_public=False,
        ),
        ResolvedPeer(
            peer_id=-1004000000003,
            input_peer=types.InputPeerChannel(channel_id=4000000003, access_hash=3),
            kind=PeerKind.SUPERGROUP,
            title="Supergrupo Público",
            is_public=True,
            username="sg_publico",
        ),
    )
    return ResolvedRouting(source=source, targets=targets)


class TestForwardingEngine:
    async def test_forwards_link_message_to_all_targets_with_drop_author_and_pacing(self) -> None:
        client = FakeForwardClient()
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        engine = ForwardingEngine(
            client=client,
            routing=_make_routing(),
            options=ForwardOptions(
                only_links=True,
                drop_author=True,
                forward_delay_seconds=0.5,
            ),
            sleep=fake_sleep,
        )

        msg = FakeMessage(id=50, raw_text="Olha isso: https://example.com/post")
        result = await engine.handle_messages(chat_id=-1001000000001, messages=(msg,))

        assert result.skipped_reason is None
        assert result.succeeded_count == 3
        assert result.failed_count == 0
        assert [c["target_id"] for c in client.calls] == [2001, -3002, -1004000000003]
        assert all(c["messages"] == 50 for c in client.calls)
        assert all(c["drop_author"] is True for c in client.calls)
        # Pacing happens BETWEEN targets only (N - 1 sleeps).
        assert sleeps == [0.5, 0.5]

    async def test_skips_non_link_message_when_only_links_enabled_and_forwards_when_disabled(
        self,
    ) -> None:
        client = FakeForwardClient()

        async def noop_sleep(_: float) -> None:
            return None

        engine_links = ForwardingEngine(
            client=client,
            routing=_make_routing(),
            options=ForwardOptions(only_links=True, drop_author=False, forward_delay_seconds=0.0),
            sleep=noop_sleep,
        )
        res_skip = await engine_links.handle_messages(
            chat_id=-1001000000001,
            messages=(FakeMessage(id=1, raw_text="Bom dia!"),),
        )
        assert res_skip.skipped_reason == "no_link"
        assert client.calls == []

        engine_all = ForwardingEngine(
            client=client,
            routing=_make_routing(),
            options=ForwardOptions(only_links=False, drop_author=False, forward_delay_seconds=0.0),
            sleep=noop_sleep,
        )
        res_all = await engine_all.handle_messages(
            chat_id=-1001000000001,
            messages=(FakeMessage(id=1, raw_text="Bom dia!"),),
        )
        assert res_all.succeeded_count == 3
        assert all(c["drop_author"] is False for c in client.calls)

    async def test_respects_only_own_messages_filter(self) -> None:
        client = FakeForwardClient()

        async def noop_sleep(_: float) -> None:
            return None

        engine = ForwardingEngine(
            client=client,
            routing=_make_routing(),
            options=ForwardOptions(only_own_messages=True, forward_delay_seconds=0.0),
            sleep=noop_sleep,
        )

        incoming = FakeMessage(id=10, raw_text="https://example.com", out=False)
        res_in = await engine.handle_messages(chat_id=-1001000000001, messages=(incoming,))
        assert res_in.skipped_reason == "not_own_message"
        assert client.calls == []

        outgoing = FakeMessage(id=11, raw_text="https://example.com", out=True)
        res_out = await engine.handle_messages(chat_id=-1001000000001, messages=(outgoing,))
        assert res_out.succeeded_count == 3

    async def test_forwards_album_atomically_and_deduplicates_redeliveries(self) -> None:
        client = FakeForwardClient()

        async def noop_sleep(_: float) -> None:
            return None

        engine = ForwardingEngine(
            client=client,
            routing=_make_routing(),
            options=ForwardOptions(only_links=True, forward_delay_seconds=0.0),
            sleep=noop_sleep,
            dedup_cache_size=4,
        )

        album = [
            FakeMessage(id=101, raw_text=""),
            FakeMessage(id=102, raw_text="Veja https://example.org/album"),
            FakeMessage(id=103, raw_text=""),
        ]
        res1 = await engine.handle_messages(chat_id=-1001000000001, messages=album)
        assert res1.succeeded_count == 3
        assert all(c["messages"] == [101, 102, 103] for c in client.calls)

        # Duplicate redelivery must be ignored.
        res2 = await engine.handle_messages(chat_id=-1001000000001, messages=album)
        assert res2.skipped_reason == "duplicate"
        assert len(client.calls) == 3

    async def test_flood_wait_retry_within_and_above_limit(self) -> None:
        flood_ok = errors.FloodWaitError(request=None, capture=5)
        flood_too_long = errors.FloodWaitError(request=None, capture=120)
        client = FakeForwardClient(
            target_behaviors={
                2001: [flood_ok, None],
                -3002: [flood_too_long],
            }
        )
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        engine = ForwardingEngine(
            client=client,
            routing=_make_routing(),
            options=ForwardOptions(
                forward_delay_seconds=0.0,
                max_flood_wait_seconds=60,
            ),
            sleep=fake_sleep,
        )

        result = await engine.handle_messages(
            chat_id=-1001000000001,
            messages=(FakeMessage(id=77, raw_text="https://example.com"),),
        )
        assert sleeps == [6.0]
        assert result.succeeded_count == 2
        assert result.failed_count == 1
        assert result.deliveries[0].ok is True
        assert result.deliveries[0].retried_after_flood_wait is True
        assert result.deliveries[1].ok is False
        assert "MAX_FLOOD_WAIT_SECONDS" in (result.deliveries[1].error or "")
        assert result.deliveries[2].ok is True

    async def test_partial_failure_does_not_block_remaining_targets(self) -> None:
        client = FakeForwardClient(
            target_behaviors={
                2001: [errors.UserIsBlockedError(request=None)],
                -3002: [errors.ChatWriteForbiddenError(request=None)],
            }
        )

        async def noop_sleep(_: float) -> None:
            return None

        engine = ForwardingEngine(
            client=client,
            routing=_make_routing(),
            options=ForwardOptions(forward_delay_seconds=0.0),
            sleep=noop_sleep,
        )

        result = await engine.handle_messages(
            chat_id=-1001000000001,
            messages=(FakeMessage(id=88, raw_text="https://example.com"),),
        )
        assert result.succeeded_count == 1
        assert result.failed_count == 2
        assert result.deliveries[2].target.peer_id == -1004000000003
        assert result.deliveries[2].ok is True

    async def test_aborts_batch_immediately_on_chat_forwards_restricted_or_peer_flood(
        self,
    ) -> None:
        for err in (
            errors.ChatForwardsRestrictedError(request=None),
            errors.PeerFloodError(request=None),
        ):
            client = FakeForwardClient(target_behaviors={2001: [err]})

            async def noop_sleep(_: float) -> None:
                return None

            engine = ForwardingEngine(
                client=client,
                routing=_make_routing(),
                options=ForwardOptions(forward_delay_seconds=0.0),
                sleep=noop_sleep,
            )

            result = await engine.handle_messages(
                chat_id=-1001000000001,
                messages=(FakeMessage(id=99, raw_text="https://example.com"),),
            )
            assert len(client.calls) == 1
            assert result.succeeded_count == 0
            assert result.failed_count == 3

    async def test_register_handlers_routes_single_and_album_without_double_forwarding(
        self,
    ) -> None:
        client = FakeForwardClient()

        async def noop_sleep(_: float) -> None:
            return None

        engine = ForwardingEngine(
            client=client,
            routing=_make_routing(),
            options=ForwardOptions(forward_delay_seconds=0.0),
            sleep=noop_sleep,
        )
        engine.register_handlers()
        assert len(client.handlers) == 2

        new_msg_cb, new_msg_event = client.handlers[0]
        album_cb, album_event = client.handlers[1]
        assert isinstance(new_msg_event, events.NewMessage)
        assert isinstance(album_event, events.Album)
        assert new_msg_event.chats == [types.PeerChannel(channel_id=1000000001)]

        # Grouped message sent to NewMessage handler must be ignored (handled by Album).
        grouped_msg = FakeMessage(id=200, raw_text="https://example.com", grouped_id=999)
        await new_msg_cb(FakeNewMessageEvent(chat_id=-1001000000001, message=grouped_msg))
        assert client.calls == []

        # Album handler forwards the whole group once.
        await album_cb(
            FakeAlbumEvent(
                chat_id=-1001000000001,
                messages=[grouped_msg, FakeMessage(id=201, grouped_id=999)],
            )
        )
        assert len(client.calls) == 3
        assert all(c["messages"] == [200, 201] for c in client.calls)
