"""Unit tests for dynamic SQLite-backed ForwardingEngine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from telethon import errors, events
from telethon.tl import types

from share4all.forwarder import (
    ForwardBatchResult,
    ForwardingEngine,
    PendingConfirmation,
    sync_migrated_source_chat,
)
from share4all.peers import PeerKind, PeerResolutionError, ResolvedPeer
from share4all.storage import ProfileOptions, ProfileRecord, ShareStore

SOURCE_ID = -1001000000001
BOT_USER_ID = 99999


@dataclass
class FakeMessage:
    id: int
    raw_text: str = ""
    out: bool = False
    sender_id: int | None = 111
    sender: Any = None
    fetched_sender: Any = None
    grouped_id: int | None = None
    entities: list[Any] | None = None
    web_page: Any = None
    media: Any = None
    reply_markup: Any = None
    reactions: Any = None
    action: Any = None

    async def get_sender(self) -> Any:
        return self.fetched_sender if self.fetched_sender is not None else self.sender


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

    def __init__(
        self,
        target_behaviors: dict[int, list[Exception | None]] | None = None,
    ) -> None:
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
        drop_media_captions: bool = False,
    ) -> list[Any]:
        target_id = self._extract_peer_id(entity)
        self.calls.append(
            {
                "entity": entity,
                "target_id": target_id,
                "messages": messages,
                "from_peer": from_peer,
                "drop_author": drop_author,
                "drop_media_captions": drop_media_captions,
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


class FakePeerDir:
    def __init__(self, missing_ids: set[int] | None = None) -> None:
        self._missing = missing_ids or set()
        self._peers: dict[int, ResolvedPeer] = {
            SOURCE_ID: ResolvedPeer(
                peer_id=SOURCE_ID,
                input_peer=types.InputPeerChannel(channel_id=1000000001, access_hash=1),
                kind=PeerKind.SUPERGROUP,
                title="Grupo Origem",
                is_public=False,
            ),
            2001: ResolvedPeer(
                peer_id=2001,
                input_peer=types.InputPeerUser(user_id=2001, access_hash=2),
                kind=PeerKind.USER,
                title="Perfil Privado",
                is_public=False,
            ),
            -3002: ResolvedPeer(
                peer_id=-3002,
                input_peer=types.InputPeerChat(chat_id=3002),
                kind=PeerKind.GROUP,
                title="Grupo Privado",
                is_public=False,
            ),
            -1004000000003: ResolvedPeer(
                peer_id=-1004000000003,
                input_peer=types.InputPeerChannel(channel_id=4000000003, access_hash=3),
                kind=PeerKind.SUPERGROUP,
                title="Supergrupo Público",
                is_public=True,
                username="sg_publico",
            ),
        }

    async def resolve_peer_id(
        self,
        peer_id: int,
        *,
        use_cached: bool = True,
        refresh_on_miss: bool = True,
    ) -> ResolvedPeer:
        if peer_id in self._missing or peer_id not in self._peers:
            raise PeerResolutionError(f"Peer {peer_id} indisponível")
        return self._peers[peer_id]


def _seed_store(options: ProfileOptions | None = None) -> ShareStore:
    store = ShareStore(":memory:")
    store.set_source_chat(SOURCE_ID, str(SOURCE_ID), "Grupo Origem")
    profile = store.create_profile("Padrao", options=options)
    for pid, title, kind, pub in (
        (2001, "Perfil Privado", "Perfil", False),
        (-3002, "Grupo Privado", "Grupo", False),
        (-1004000000003, "Supergrupo Público", "Supergrupo", True),
    ):
        store.add_target(
            profile.id,
            peer_id=pid,
            raw_spec=str(pid),
            title=title,
            kind=kind,
            is_public=pub,
        )
    return store


async def _noop_sleep(_: float) -> None:
    return None


class TestForwardingEngine:
    async def test_forwards_message_with_pacing_and_notifies_callback(self) -> None:
        opts = ProfileOptions(ignore_links=False, drop_author=True, forward_delay_seconds=0.5)
        with _seed_store(opts) as store:
            client = FakeForwardClient()
            sleeps: list[float] = []
            notified: list[tuple[ProfileRecord, ForwardBatchResult]] = []
            now = [100.0]

            async def fake_sleep(seconds: float) -> None:
                sleeps.append(seconds)
                now[0] += seconds

            async def on_done(profile: ProfileRecord, res: ForwardBatchResult) -> None:
                notified.append((profile, res))

            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                on_batch_completed=on_done,
                sleep=fake_sleep,
                clock=lambda: now[0],
            )

            msg = FakeMessage(id=50, raw_text="Olha isso: https://example.com/post")
            result = await engine.handle_messages(chat_id=SOURCE_ID, messages=(msg,))

            assert result.skipped_reason is None
            assert result.profile_name == "Padrao"
            assert result.succeeded_count == 3
            assert result.failed_count == 0
            assert [c["target_id"] for c in client.calls] == [2001, -3002, -1004000000003]
            assert all(c["drop_author"] is True for c in client.calls)
            assert sleeps == [0.5, 0.5]
            assert len(notified) == 1
            assert engine.stats.batches_forwarded == 1
            assert engine.stats.deliveries_succeeded == 3

    async def test_hot_switches_active_profile_and_ignore_links_toggle_live(self) -> None:
        opts_a = ProfileOptions(ignore_links=True, drop_author=True, forward_delay_seconds=0.0)
        opts_b = ProfileOptions(ignore_links=False, drop_author=False, forward_delay_seconds=0.0)
        with _seed_store(opts_a) as store:
            p2 = store.create_profile("ComLinks", options=opts_b)
            store.add_target(
                p2.id,
                peer_id=2001,
                raw_spec="2001",
                title="Perfil Privado",
                kind="Perfil",
                is_public=False,
            )

            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )

            # Under profile 1 (ignore_links=True), links anywhere are ignored completely.
            for idx, bad_text in enumerate(
                (
                    "https://example.com inicio",
                    "meio https://example.com meio",
                    "fim https://example.com",
                    "vt.tiktok.com/abc",
                ),
                start=1,
            ):
                r_skip = await engine.handle_messages(
                    SOURCE_ID,
                    (FakeMessage(id=idx, raw_text=bad_text, media=types.MessageMediaPhoto()),),
                )
                assert r_skip.skipped_reason == "link_ignored"
            assert client.calls == []

            # Message without link forwards under profile 1.
            r_clean = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=10, raw_text="Foto sem link", media=types.MessageMediaPhoto()),),
            )
            assert r_clean.succeeded_count == 3

            # Switch active profile in SQLite live -> links now forward to profile 2 only.
            client.calls.clear()
            store.set_active_profile_by_name("ComLinks")
            r_link = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=11, raw_text="Veja https://example.com"),),
            )
            assert r_link.profile_name == "ComLinks"
            assert r_link.succeeded_count == 1
            assert [c["target_id"] for c in client.calls] == [2001]
            assert client.calls[0]["drop_author"] is False

    async def test_ignores_bot_messages_commands_and_paused_state(self) -> None:
        with _seed_store(ProfileOptions(ignore_links=False, forward_delay_seconds=0.0)) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            r_bot = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=10, raw_text="https://example.com", sender_id=BOT_USER_ID),),
            )
            assert r_bot.skipped_reason == "ignored_sender"

            r_cmd = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=11, raw_text="/add https://t.me/+SecretHash"),),
            )
            assert r_cmd.skipped_reason == "command"

            store.set_paused(True)
            r_paused = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=12, raw_text="https://example.com"),),
            )
            assert r_paused.skipped_reason == "paused"
            assert client.calls == []

    async def test_respects_only_own_messages_and_albums_deduplication(self) -> None:
        with _seed_store(
            ProfileOptions(ignore_links=False, only_own_messages=True, forward_delay_seconds=0.0)
        ) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )

            r_in = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=10, raw_text="Oi", out=False),)
            )
            assert r_in.skipped_reason == "not_own_message"

            album = [
                FakeMessage(id=101, raw_text="", out=True),
                FakeMessage(id=102, raw_text="Legenda", out=True),
            ]
            r_ok = await engine.handle_messages(SOURCE_ID, album)
            assert r_ok.succeeded_count == 3
            assert all(c["messages"] == [101, 102] for c in client.calls)

            r_dup = await engine.handle_messages(SOURCE_ID, album)
            assert r_dup.skipped_reason == "duplicate"

    async def test_flood_wait_retry_partial_failure_and_batch_abort(self) -> None:
        flood_ok = errors.FloodWaitError(request=None, capture=4)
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

        with _seed_store(
            ProfileOptions(forward_delay_seconds=0.0, max_flood_wait_seconds=60)
        ) as store:
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=fake_sleep,
            )
            res = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=77, raw_text="Mensagem"),)
            )
            assert sleeps == [5.0]
            assert res.succeeded_count == 2
            assert res.failed_count == 1
            assert res.deliveries[0].retried_after_flood_wait is True

        with _seed_store(ProfileOptions(forward_delay_seconds=0.0)) as store:
            client2 = FakeForwardClient()
            engine2 = ForwardingEngine(
                client=client2,
                store=store,
                peers=FakePeerDir(missing_ids={2001}),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )
            res2 = await engine2.handle_messages(
                SOURCE_ID, (FakeMessage(id=78, raw_text="Mensagem"),)
            )
            assert res2.succeeded_count == 2
            assert res2.failed_count == 1

        for err in (
            errors.ChatForwardsRestrictedError(request=None),
            errors.PeerFloodError(request=None),
        ):
            with _seed_store(ProfileOptions(forward_delay_seconds=0.0)) as store:
                client3 = FakeForwardClient(target_behaviors={2001: [err]})
                engine3 = ForwardingEngine(
                    client=client3,
                    store=store,
                    peers=FakePeerDir(),  # type: ignore[arg-type]
                    sleep=_noop_sleep,
                )
                res3 = await engine3.handle_messages(
                    SOURCE_ID, (FakeMessage(id=79, raw_text="Mensagem"),)
                )
                assert len(client3.calls) == 1
                assert res3.failed_count == 3

    async def test_register_handlers_routes_single_and_album_without_double_forwarding(
        self,
    ) -> None:
        with _seed_store(ProfileOptions(forward_delay_seconds=0.0)) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )
            engine.register_handlers()
            assert len(client.handlers) == 4

            new_msg_cb, new_msg_event = client.handlers[0]
            album_cb, album_event = client.handlers[1]
            reaction_cb, reaction_event = client.handlers[2]
            edited_cb, edited_event = client.handlers[3]
            assert isinstance(new_msg_event, events.NewMessage)
            assert isinstance(album_event, events.Album)
            assert isinstance(reaction_event, events.Raw)
            assert reaction_event.types is types.UpdateMessageReactions
            assert isinstance(edited_event, events.MessageEdited)
            assert callable(reaction_cb) and callable(edited_cb)

            bot_client = FakeForwardClient()
            engine.register_bot_reaction_handler(bot_client)
            assert len(bot_client.handlers) == 1
            _, bot_reaction_event = bot_client.handlers[0]
            assert isinstance(bot_reaction_event, events.Raw)
            assert bot_reaction_event.types is types.UpdateBotMessageReaction

            grouped_msg = FakeMessage(id=200, raw_text="Foto", grouped_id=999)
            await new_msg_cb(FakeNewMessageEvent(chat_id=SOURCE_ID, message=grouped_msg))
            assert client.calls == []

            await album_cb(
                FakeAlbumEvent(
                    chat_id=SOURCE_ID,
                    messages=[grouped_msg, FakeMessage(id=201, grouped_id=999)],
                )
            )
            assert len(client.calls) == 3
            assert all(c["messages"] == [200, 201] for c in client.calls)

    async def test_ignore_bots_option_filters_bot_senders_and_allows_humans(self) -> None:
        other_bot = types.User(id=55555, first_name="RssBot", bot=True)
        human = types.User(id=111, first_name="Pessoa", bot=False)

        with _seed_store(ProfileOptions(ignore_bots=True, forward_delay_seconds=0.0)) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            bot_msg = FakeMessage(id=1, raw_text="Oi", sender_id=55555, sender=other_bot)
            r_bot = await engine.handle_messages(SOURCE_ID, (bot_msg,))
            assert r_bot.skipped_reason == "bot_sender"

            r_bot_async = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=2, raw_text="Oi", sender_id=55555, fetched_sender=other_bot),),
            )
            assert r_bot_async.skipped_reason == "bot_sender"
            assert client.calls == []

            r_human = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=3, raw_text="Oi", sender_id=111, sender=human),),
            )
            assert r_human.succeeded_count == 3

        with _seed_store(ProfileOptions(ignore_bots=False, forward_delay_seconds=0.0)) as store:
            client2 = FakeForwardClient()
            engine2 = ForwardingEngine(
                client=client2,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )
            other_bot_msg = FakeMessage(id=4, raw_text="Oi", sender_id=55555, sender=other_bot)
            r_other_bot = await engine2.handle_messages(SOURCE_ID, (other_bot_msg,))
            assert r_other_bot.succeeded_count == 3

            r_own_bot = await engine2.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=5, raw_text="Oi", sender_id=BOT_USER_ID),),
            )
            assert r_own_bot.skipped_reason == "ignored_sender"

    async def test_confirm_before_forward_holds_until_confirmed_or_cancelled(self) -> None:
        with _seed_store(
            ProfileOptions(confirm_before_forward=True, forward_delay_seconds=0.0)
        ) as store:
            client = FakeForwardClient()
            requested: list[PendingConfirmation] = []

            async def on_confirm_req(pending: PendingConfirmation) -> None:
                requested.append(pending)

            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                on_confirmation_requested=on_confirm_req,
                sleep=_noop_sleep,
                max_pending_confirmations=2,
            )

            res = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=301, raw_text="Rascunho"),)
            )
            assert res.skipped_reason == "awaiting_confirmation"
            assert res.pending_token == 1
            assert client.calls == []
            assert len(requested) == 1
            assert requested[0].message_ids == (301,)

            pending, profile, fwd_res = await engine.confirm_pending(1)
            assert pending is not None and profile is not None and fwd_res is not None
            assert fwd_res.succeeded_count == 3
            assert len(client.calls) == 3

            again = await engine.confirm_pending(1)
            assert again == (None, None, None)
            assert len(client.calls) == 3

            res2 = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=302, raw_text="Cancelar"),)
            )
            assert res2.pending_token == 2
            cancelled = engine.cancel_pending(2)
            assert cancelled is not None and cancelled.message_ids == (302,)
            assert engine.cancel_pending(2) is None
            assert len(client.calls) == 3

    async def test_pacing_applies_across_consecutive_confirmed_and_single_target_posts(
        self,
    ) -> None:
        with ShareStore(":memory:") as store:
            store.set_source_chat(SOURCE_ID, str(SOURCE_ID), "Origem")
            profile = store.create_profile(
                "ComDelay",
                options=ProfileOptions(confirm_before_forward=True, forward_delay_seconds=5.0),
            )
            store.add_target(
                profile.id,
                peer_id=2001,
                raw_spec="2001",
                title="Perfil Privado",
                kind="Perfil",
                is_public=False,
            )

            client = FakeForwardClient()
            sleeps: list[float] = []
            now = [10.0]

            async def fake_sleep(seconds: float) -> None:
                sleeps.append(seconds)
                now[0] += seconds

            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=fake_sleep,
                clock=lambda: now[0],
            )

            r1 = await engine.handle_messages(SOURCE_ID, (FakeMessage(id=401, raw_text="Post 1"),))
            r2 = await engine.handle_messages(SOURCE_ID, (FakeMessage(id=402, raw_text="Post 2"),))
            r3 = await engine.handle_messages(SOURCE_ID, (FakeMessage(id=403, raw_text="Post 3"),))
            assert r1.pending_token == 1 and r2.pending_token == 2 and r3.pending_token == 3

            await engine.confirm_pending(1)
            assert sleeps == []

            now[0] += 1.5
            await engine.confirm_pending(2)
            assert sleeps == [3.5]

            now[0] += 20.0
            await engine.confirm_pending(3)
            assert sleeps == [3.5]
            assert len(client.calls) == 3

    async def test_slow_mode_wait_error_is_retried_within_limit(self) -> None:
        slow_mode = errors.SlowModeWaitError(request=None, capture=3)
        client = FakeForwardClient(target_behaviors={-1004000000003: [slow_mode, None]})
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        with _seed_store(
            ProfileOptions(forward_delay_seconds=0.0, max_flood_wait_seconds=60)
        ) as store:
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=fake_sleep,
            )
            res = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=505, raw_text="Post lento"),)
            )
            assert sleeps == [4.0]
            assert res.succeeded_count == 3
            assert res.deliveries[2].retried_after_flood_wait is True

    async def test_confirm_blocks_edited_message_if_link_added_while_ignore_links_on(
        self,
    ) -> None:
        class _LiveForwardClient(FakeForwardClient):
            def __init__(self, live_messages: dict[int, Any]) -> None:
                super().__init__()
                self._live_messages = live_messages

            async def get_messages(self, entity: Any, *, ids: list[int]) -> list[Any]:
                return [self._live_messages.get(msg_id) for msg_id in ids]

        opts = ProfileOptions(
            ignore_links=True,
            confirm_before_forward=True,
            forward_delay_seconds=0.0,
        )
        with _seed_store(opts) as store:
            live: dict[int, Any] = {
                801: FakeMessage(id=801, raw_text="Agora com https://example.com")
            }
            client = _LiveForwardClient(live_messages=live)
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )

            r1 = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=801, raw_text="Sem link inicialmente"),),
            )
            assert r1.pending_token == 1

            _, _, fwd = await engine.confirm_pending(1)
            assert fwd is not None
            assert fwd.skipped_reason == "link_ignored"
            assert client.calls == []


class _ReactionForwardClient(FakeForwardClient):
    """Fake Telethon client supporting get_messages, self-repost return values, and raw RPCs."""

    OWNER_ID = 111

    def __init__(
        self,
        messages_by_id: dict[int, FakeMessage],
        *,
        full_reactions_rpc: dict[int, types.MessageReactions] | None = None,
    ) -> None:
        super().__init__()
        self.messages_by_id = dict(messages_by_id)
        self._full_reactions_rpc = full_reactions_rpc or {}
        self._next_id = max(messages_by_id.keys(), default=1000) + 100
        self.owner_user = types.User(id=self.OWNER_ID, first_name="Dono", bot=False)

    async def get_messages(self, entity: Any, *, ids: int | list[int]) -> Any:
        if isinstance(ids, list):
            return [self.messages_by_id.get(msg_id) for msg_id in ids]
        return self.messages_by_id.get(ids)

    async def __call__(self, request: Any) -> Any:
        msg_ids = list(getattr(request, "id", ()))
        updates: list[Any] = []
        for msg_id in msg_ids:
            reactions = self._full_reactions_rpc.get(msg_id)
            if reactions is not None:
                updates.append(
                    types.UpdateMessageReactions(
                        peer=types.PeerChannel(channel_id=1000000001),
                        msg_id=msg_id,
                        reactions=reactions,
                    )
                )
        return types.Updates(updates=updates, users=[], chats=[], date=0, seq=0)

    async def forward_messages(
        self,
        *,
        entity: Any,
        messages: int | list[int],
        from_peer: Any,
        drop_author: bool,
        drop_media_captions: bool = False,
    ) -> Any:
        await super().forward_messages(
            entity=entity,
            messages=messages,
            from_peer=from_peer,
            drop_author=drop_author,
            drop_media_captions=drop_media_captions,
        )
        target_id = self._extract_peer_id(entity)
        if target_id != SOURCE_ID:
            return []

        single = isinstance(messages, int)
        src_ids = [messages] if isinstance(messages, int) else list(messages)
        new_group_id = (self._next_id * 10) if len(src_ids) > 1 else None
        created: list[FakeMessage] = []
        for src_id in src_ids:
            original = self.messages_by_id[src_id]
            self._next_id += 1
            strip_caption = drop_media_captions and original.media is not None
            repost = FakeMessage(
                id=self._next_id,
                raw_text="" if strip_caption else original.raw_text,
                out=True,
                sender_id=self.OWNER_ID,
                sender=self.owner_user,
                grouped_id=new_group_id,
                entities=None if strip_caption else original.entities,
                web_page=None if strip_caption else original.web_page,
                media=original.media,
                reply_markup=None if strip_caption else original.reply_markup,
            )
            self.messages_by_id[repost.id] = repost
            created.append(repost)
        return created[0] if single else created


def _reaction_update(
    *,
    msg_id: int,
    emojis: list[str],
    chosen: set[str] | None = None,
    my_emojis: set[str] | None = None,
    min_flag: bool = False,
    channel_id: int = 1000000001,
) -> types.UpdateMessageReactions:
    chosen_set = chosen if chosen is not None else set(emojis)
    my_set = my_emojis if my_emojis is not None else set(chosen_set)
    results = [
        types.ReactionCount(
            reaction=types.ReactionEmoji(emoticon=em),
            count=1,
            chosen_order=(idx if (not min_flag and em in chosen_set) else None),
        )
        for idx, em in enumerate(emojis)
    ]
    recent = [
        types.MessagePeerReaction(
            peer_id=types.PeerUser(user_id=111 if em in my_set else 777),
            date=None,
            reaction=types.ReactionEmoji(emoticon=em),
            my=(True if (not min_flag and em in my_set) else None),
        )
        for em in emojis
    ]
    return types.UpdateMessageReactions(
        peer=types.PeerChannel(channel_id=channel_id),
        msg_id=msg_id,
        reactions=types.MessageReactions(
            results=results,
            min=True if min_flag else None,
            recent_reactions=recent,
        ),
    )


class TestReactionRepost:
    async def test_reaction_on_bot_media_reposts_without_tag_and_forwards(self) -> None:
        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        bot_media = FakeMessage(
            id=500,
            raw_text="Vídeo baixado",
            sender_id=55555,
            sender=downloader_bot,
            media=types.MessageMediaEmpty(),
        )
        opts = ProfileOptions(
            ignore_links=True,
            ignore_bots=True,
            confirm_before_forward=False,
            forward_delay_seconds=0.0,
        )
        with _seed_store(opts) as store:
            client = _ReactionForwardClient({500: bot_media})
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # Original bot message is ignored because ignore_bots=True.
            initial = await engine.handle_messages(SOURCE_ID, (bot_media,))
            assert initial.skipped_reason == "bot_sender"
            assert client.calls == []

            # Owner reacts 👍 -> reposted to control group with drop_author=True and forwarded!
            result = await engine.handle_reaction_update(
                _reaction_update(msg_id=500, emojis=["👍"])
            )
            assert result is not None
            assert result.skipped_reason is None
            assert result.succeeded_count == 3

            # First call is the self-repost into control group with drop_author + no caption.
            assert len(client.calls) == 4
            repost_call = client.calls[0]
            assert repost_call["target_id"] == SOURCE_ID
            assert repost_call["messages"] == 500
            assert repost_call["drop_author"] is True
            assert repost_call["drop_media_captions"] is True

            # Subsequent 3 calls forward the NEW reposted message ID (caption already stripped).
            reposted_id = result.message_ids[0]
            assert reposted_id != 500
            assert client.messages_by_id[reposted_id].raw_text == ""
            assert all(c["messages"] == reposted_id for c in client.calls[1:])

            # If Telethon also pushes a NewMessage for the reposted ID, dedup prevents double-send.
            dup = await engine.handle_messages(
                SOURCE_ID,
                (client.messages_by_id[reposted_id],),
            )
            assert dup.skipped_reason == "duplicate"
            assert len(client.calls) == 4

    async def test_reaction_on_bot_media_respects_confirm_before_forward(self) -> None:
        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        bot_media = FakeMessage(
            id=510,
            raw_text="Clipe",
            sender_id=55555,
            sender=downloader_bot,
            media=types.MessageMediaEmpty(),
        )
        opts = ProfileOptions(
            ignore_links=True,
            ignore_bots=True,
            confirm_before_forward=True,
            forward_delay_seconds=0.0,
        )
        requested: list[PendingConfirmation] = []

        async def on_confirm(pending: PendingConfirmation) -> None:
            requested.append(pending)

        with _seed_store(opts) as store:
            client = _ReactionForwardClient({510: bot_media})
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                on_confirmation_requested=on_confirm,
                sleep=_noop_sleep,
            )

            result = await engine.handle_reaction_update(
                _reaction_update(msg_id=510, emojis=["🔥"])
            )
            assert result is not None
            assert result.skipped_reason == "awaiting_confirmation"
            assert result.pending_token == 1
            assert len(requested) == 1
            # Only the repost into the control group ran so far — NOT sent to targets yet!
            assert len(client.calls) == 1
            assert client.calls[0]["target_id"] == SOURCE_ID
            assert client.calls[0]["drop_author"] is True
            assert client.calls[0]["drop_media_captions"] is True

            # User can confirm (or cancel) the reposted message.
            _, _, fwd = await engine.confirm_pending(1)
            assert fwd is not None
            assert fwd.succeeded_count == 3
            assert len(client.calls) == 4

    async def test_reaction_strips_link_caption_on_media_but_ignores_text_only_link(
        self,
    ) -> None:
        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        bot_media_with_link_caption = FakeMessage(
            id=520,
            raw_text="Baixado via https://example.com/bot",
            sender_id=55555,
            sender=downloader_bot,
            media=types.MessageMediaEmpty(),
        )
        bot_text_only_with_link = FakeMessage(
            id=521,
            raw_text="Apenas texto https://example.com/bot",
            sender_id=55555,
            sender=downloader_bot,
            media=None,
        )
        opts = ProfileOptions(
            ignore_links=True,
            ignore_bots=True,
            forward_delay_seconds=0.0,
        )
        with _seed_store(opts) as store:
            client = _ReactionForwardClient(
                {520: bot_media_with_link_caption, 521: bot_text_only_with_link}
            )
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # Media caption containing a link is stripped on repost -> passes ignore_links!
            res_media = await engine.handle_reaction_update(
                _reaction_update(msg_id=520, emojis=["👍"])
            )
            assert res_media is not None
            assert res_media.skipped_reason is None
            assert res_media.succeeded_count == 3
            assert client.calls[0]["target_id"] == SOURCE_ID
            assert client.calls[0]["drop_author"] is True
            assert client.calls[0]["drop_media_captions"] is True
            assert client.messages_by_id[res_media.message_ids[0]].raw_text == ""

            # Text-only message keeps its link text -> ignore_links still blocks forwarding.
            res_text = await engine.handle_reaction_update(
                _reaction_update(msg_id=521, emojis=["👍"])
            )
            assert res_text is not None
            assert res_text.skipped_reason == "link_ignored"
            assert len(client.calls) == 5  # 4 from media + 1 repost (0 target forwards for text)

    async def test_reaction_on_bot_album_reposts_full_album(self) -> None:
        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        m1 = FakeMessage(
            id=601, raw_text="Álbum", sender_id=55555, sender=downloader_bot, grouped_id=77
        )
        m2 = FakeMessage(
            id=602, raw_text="", sender_id=55555, sender=downloader_bot, grouped_id=77
        )
        m3 = FakeMessage(
            id=603, raw_text="", sender_id=55555, sender=downloader_bot, grouped_id=77
        )
        unrelated = FakeMessage(id=604, raw_text="Outro", sender_id=55555, sender=downloader_bot)

        opts = ProfileOptions(ignore_links=True, ignore_bots=True, forward_delay_seconds=0.0)
        with _seed_store(opts) as store:
            client = _ReactionForwardClient({601: m1, 602: m2, 603: m3, 604: unrelated})
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # Owner reacts on the second photo of the album.
            result = await engine.handle_reaction_update(
                _reaction_update(msg_id=602, emojis=["👍"])
            )
            assert result is not None
            assert result.succeeded_count == 3
            assert client.calls[0]["target_id"] == SOURCE_ID
            assert client.calls[0]["messages"] == [601, 602, 603]
            assert client.calls[0]["drop_author"] is True
            assert client.calls[0]["drop_media_captions"] is True
            assert len(result.message_ids) == 3

    async def test_reaction_guards_ignore_removal_other_users_own_bot_and_non_bots(self) -> None:
        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        own_control_bot = types.User(id=BOT_USER_ID, first_name="Share4AllBot", bot=True)
        human = types.User(id=111, first_name="Dono", bot=False)

        messages = {
            701: FakeMessage(
                id=701, raw_text="Bot externo", sender_id=55555, sender=downloader_bot
            ),
            702: FakeMessage(
                id=702, raw_text="Painel", sender_id=BOT_USER_ID, sender=own_control_bot
            ),
            703: FakeMessage(id=703, raw_text="Minha msg", out=True, sender_id=111, sender=human),
            704: FakeMessage(id=704, raw_text="/menu", sender_id=55555, sender=downloader_bot),
        }
        opts = ProfileOptions(ignore_links=True, ignore_bots=True, forward_delay_seconds=0.0)
        with _seed_store(opts) as store:
            client = _ReactionForwardClient(messages)
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # Another user reacts (owner has no reaction) -> ignored.
            r_other = await engine.handle_reaction_update(
                _reaction_update(msg_id=701, emojis=["❤️"], chosen=set(), my_emojis=set())
            )
            assert r_other is None
            assert client.calls == []

            # Owner reacts 👍 -> triggers once.
            r_first = await engine.handle_reaction_update(
                _reaction_update(msg_id=701, emojis=["👍"])
            )
            assert r_first is not None and r_first.succeeded_count == 3
            assert len(client.calls) == 4

            # Someone else adds ❤️ while owner's 👍 stays -> must NOT re-trigger.
            r_extra = await engine.handle_reaction_update(
                _reaction_update(
                    msg_id=701,
                    emojis=["👍", "❤️"],
                    chosen={"👍"},
                    my_emojis={"👍"},
                )
            )
            assert r_extra is None
            assert len(client.calls) == 4

            # Owner removes 👍 -> must NOT trigger.
            r_removed = await engine.handle_reaction_update(
                _reaction_update(msg_id=701, emojis=[], chosen=set(), my_emojis=set())
            )
            assert r_removed is None
            assert len(client.calls) == 4

            # Share4All's own bot message, human message, and slash command -> all ignored.
            for ignored_id in (702, 703, 704):
                ignored_res = await engine.handle_reaction_update(
                    _reaction_update(msg_id=ignored_id, emojis=["👍"])
                )
                assert ignored_res is None
            assert len(client.calls) == 4

            # Different chat or paused -> ignored.
            other_chat = await engine.handle_reaction_update(
                _reaction_update(msg_id=701, emojis=["🔥"], channel_id=9999999999)
            )
            assert other_chat is None
            store.set_paused(True)
            paused_res = await engine.handle_reaction_update(
                _reaction_update(msg_id=701, emojis=["🔥"])
            )
            assert paused_res is None
            assert len(client.calls) == 4

    async def test_min_reaction_update_fetches_full_reactions_before_reposting(self) -> None:
        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        full_reactions = types.MessageReactions(
            results=[
                types.ReactionCount(
                    reaction=types.ReactionEmoji(emoticon="👍"),
                    count=1,
                    chosen_order=0,
                )
            ],
            recent_reactions=[],
        )
        bot_msg = FakeMessage(
            id=810,
            raw_text="Arquivo",
            sender_id=55555,
            sender=downloader_bot,
            reactions=types.MessageReactions(results=[], min=True),
        )
        opts = ProfileOptions(ignore_links=True, ignore_bots=True, forward_delay_seconds=0.0)
        with _seed_store(opts) as store:
            client = _ReactionForwardClient(
                {810: bot_msg},
                full_reactions_rpc={810: full_reactions},
            )
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # Supergroup pushes min=True without chosen_order/my; engine fetches full reactions.
            res = await engine.handle_reaction_update(
                _reaction_update(msg_id=810, emojis=["👍"], min_flag=True)
            )
            assert res is not None
            assert res.succeeded_count == 3
            assert client.calls[0]["target_id"] == SOURCE_ID
            assert client.calls[0]["drop_author"] is True
            assert client.calls[0]["drop_media_captions"] is True

    async def test_migrated_basic_group_auto_syncs_and_processes_reaction(self) -> None:
        legacy_basic_id = -5550001
        migrated_supergroup_id = SOURCE_ID

        class _MigratedPeerDir(FakePeerDir):
            async def resolve_peer_id(
                self,
                peer_id: int,
                *,
                use_cached: bool = True,
                refresh_on_miss: bool = True,
            ) -> ResolvedPeer:
                if peer_id == legacy_basic_id:
                    return self._peers[migrated_supergroup_id]
                return await super().resolve_peer_id(
                    peer_id,
                    use_cached=use_cached,
                    refresh_on_miss=refresh_on_miss,
                )

        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        bot_media = FakeMessage(
            id=4,
            raw_text="Com link https://example.com",
            sender_id=55555,
            sender=downloader_bot,
            media=types.MessageMediaEmpty(),
        )
        opts = ProfileOptions(ignore_links=True, ignore_bots=True, forward_delay_seconds=0.0)
        with _seed_store(opts) as store:
            # Simulate SQLite still holding the legacy basic-group ID after migration.
            store.set_source_chat(legacy_basic_id, str(legacy_basic_id), "Grupo Origem")
            peers = _MigratedPeerDir()
            client = _ReactionForwardClient({4: bot_media})
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # Reaction arrives from the migrated supergroup -> auto-syncs SQLite & reposts cleanly!
            res = await engine.handle_reaction_update(
                _reaction_update(msg_id=4, emojis=["👏"])
            )
            assert res is not None
            assert res.succeeded_count == 3
            synced = store.get_source_chat()
            assert synced is not None
            assert synced.peer_id == migrated_supergroup_id
            assert client.calls[0]["target_id"] == migrated_supergroup_id
            assert client.calls[0]["drop_author"] is True
            assert client.calls[0]["drop_media_captions"] is True

        # Also verify startup sync helper directly.
        with _seed_store(opts) as store2:
            store2.set_source_chat(legacy_basic_id, str(legacy_basic_id), "Grupo Origem")
            synced2 = await sync_migrated_source_chat(
                store2,
                _MigratedPeerDir(),  # type: ignore[arg-type]
            )
            assert synced2 is not None
            assert synced2.peer_id == migrated_supergroup_id
            stored = store2.get_source_chat()
            assert stored is not None and stored.peer_id == migrated_supergroup_id

    async def test_edited_event_and_bot_reaction_update_repost_without_duplicates(self) -> None:
        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        reactions_obj = types.MessageReactions(
            results=[
                types.ReactionCount(
                    reaction=types.ReactionEmoji(emoticon="🔥"),
                    count=1,
                    chosen_order=0,
                )
            ],
            recent_reactions=[],
        )
        msg_edit = FakeMessage(
            id=901,
            raw_text="Legenda spam",
            sender_id=55555,
            sender=downloader_bot,
            media=types.MessageMediaEmpty(),
            reactions=reactions_obj,
        )
        msg_bot_upd = FakeMessage(
            id=902,
            raw_text="Outra legenda",
            sender_id=55555,
            sender=downloader_bot,
            media=types.MessageMediaEmpty(),
        )
        opts = ProfileOptions(ignore_links=True, ignore_bots=True, forward_delay_seconds=0.0)
        with _seed_store(opts) as store:
            client = _ReactionForwardClient({901: msg_edit, 902: msg_bot_upd})
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # Path 1: MessageEdited carrying new reaction triggers once.
            edit_res = await engine.handle_edited_message_reactions(
                FakeNewMessageEvent(chat_id=SOURCE_ID, message=msg_edit)
            )
            assert edit_res is not None
            assert edit_res.succeeded_count == 3
            assert len(client.calls) == 4

            # Duplicate UpdateMessageReactions for same emoji on msg 901 must NOT re-trigger.
            dup_raw = await engine.handle_reaction_update(
                _reaction_update(msg_id=901, emojis=["🔥"])
            )
            assert dup_raw is None
            assert len(client.calls) == 4

            # Path 2: UpdateBotMessageReaction from another actor is ignored.
            other_actor_upd = types.UpdateBotMessageReaction(
                peer=types.PeerChannel(channel_id=1000000001),
                msg_id=902,
                date=None,
                actor=types.PeerUser(user_id=777),
                old_reactions=[],
                new_reactions=[types.ReactionEmoji(emoticon="👍")],
                qts=1,
            )
            assert await engine.handle_bot_reaction_update(other_actor_upd) is None
            assert len(client.calls) == 4

            # Path 2: UpdateBotMessageReaction from owner triggers repost once.
            owner_bot_upd = types.UpdateBotMessageReaction(
                peer=types.PeerChannel(channel_id=1000000001),
                msg_id=902,
                date=None,
                actor=types.PeerUser(user_id=111),
                old_reactions=[],
                new_reactions=[types.ReactionEmoji(emoticon="👍")],
                qts=2,
            )
            bot_res = await engine.handle_bot_reaction_update(owner_bot_upd)
            assert bot_res is not None
            assert bot_res.succeeded_count == 3
            assert len(client.calls) == 8

            # Subsequent UpdateMessageReactions for same reaction on msg 902 is deduplicated.
            dup_after_bot = await engine.handle_reaction_update(
                _reaction_update(msg_id=902, emojis=["👍"])
            )
            assert dup_after_bot is None
            assert len(client.calls) == 8

    async def test_reaction_skips_repost_when_no_active_profile_or_no_targets(self) -> None:
        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        bot_media = FakeMessage(
            id=950,
            raw_text="Vídeo",
            sender_id=55555,
            sender=downloader_bot,
            media=types.MessageMediaEmpty(),
        )
        with ShareStore(":memory:") as store:
            store.set_source_chat(SOURCE_ID, str(SOURCE_ID), "Grupo Origem")
            client = _ReactionForwardClient({950: bot_media})
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # No active profile -> must not spam repost into control group.
            assert (
                await engine.handle_reaction_update(_reaction_update(msg_id=950, emojis=["👍"]))
                is None
            )
            assert client.calls == []

            # Active profile with zero targets -> must not spam repost either.
            store.create_profile("Vazio")
            assert (
                await engine.handle_reaction_update(_reaction_update(msg_id=950, emojis=["🔥"]))
                is None
            )
            assert client.calls == []

    async def test_source_failure_service_messages_and_injected_clock_for_pending(self) -> None:
        with _seed_store(ProfileOptions(forward_delay_seconds=0.0)) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(missing_ids={SOURCE_ID}),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )

            # Service message is skipped before forwarding.
            svc = FakeMessage(id=1, action=types.MessageActionPinMessage())
            r_svc = await engine.handle_messages(SOURCE_ID, (svc,))
            assert r_svc.skipped_reason == "service_message"

            # Source resolution failure does not increment bogus 0/0 stats.
            r_fail = await engine.handle_messages(SOURCE_ID, (FakeMessage(id=2, raw_text="Oi"),))
            assert r_fail.skipped_reason == "source_resolution_failed"
            assert engine.stats.batches_forwarded == 0
            assert engine.stats.last_summary is None

        with _seed_store(
            ProfileOptions(confirm_before_forward=True, forward_delay_seconds=0.0)
        ) as store:
            engine2 = ForwardingEngine(
                client=FakeForwardClient(),
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
                clock=lambda: 1234.5,
            )
            r_pend = await engine2.handle_messages(
                SOURCE_ID, (FakeMessage(id=3, raw_text="Draft"),)
            )
            assert r_pend.pending_token == 1
            pending = engine2.get_pending(1)
            assert pending is not None
            assert pending.created_at == 1234.5

    async def test_reaction_baseline_stays_synced_across_pause_resume_and_cleared_edit(
        self,
    ) -> None:
        downloader_bot = types.User(id=55555, first_name="DownloaderBot", bot=True)
        bot_msg = FakeMessage(
            id=960,
            raw_text="Vídeo",
            sender_id=55555,
            sender=downloader_bot,
            media=types.MessageMediaEmpty(),
        )
        opts = ProfileOptions(ignore_links=True, ignore_bots=True, forward_delay_seconds=0.0)
        with _seed_store(opts) as store:
            client = _ReactionForwardClient({960: bot_msg})
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                owner_user_id=111,
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # 1. React 👍 while active -> reposts.
            first = await engine.handle_reaction_update(
                _reaction_update(msg_id=960, emojis=["👍"])
            )
            assert first is not None and first.succeeded_count == 3
            assert engine.stats.last_summary == "3/3 entregue(s)"
            calls_after_first = len(client.calls)

            # 2. Pause, remove 👍 while paused, resume, re-add 👍 -> must repost!
            store.set_paused(True)
            assert (
                await engine.handle_reaction_update(
                    _reaction_update(msg_id=960, emojis=[], chosen=set(), my_emojis=set())
                )
                is None
            )
            store.set_paused(False)
            second = await engine.handle_reaction_update(
                _reaction_update(msg_id=960, emojis=["👍"])
            )
            assert second is not None and second.succeeded_count == 3
            assert len(client.calls) > calls_after_first
            calls_after_second = len(client.calls)

            # 3. Pause, owner adds 🔥 while paused (ignored, baseline updated), resume,
            #    then ANOTHER user reacts ❤️ -> must NOT spontaneously repost!
            store.set_paused(True)
            assert (
                await engine.handle_reaction_update(
                    _reaction_update(
                        msg_id=960,
                        emojis=["👍", "🔥"],
                        chosen={"👍", "🔥"},
                        my_emojis={"👍", "🔥"},
                    )
                )
                is None
            )
            store.set_paused(False)
            spurious = await engine.handle_reaction_update(
                _reaction_update(
                    msg_id=960,
                    emojis=["👍", "🔥", "❤️"],
                    chosen={"👍", "🔥"},
                    my_emojis={"👍", "🔥"},
                )
            )
            assert spurious is None
            assert len(client.calls) == calls_after_second

            # 4. MessageEdited with reactions=None clears baseline so 👍 triggers again.
            @dataclass
            class _EditEvent:
                chat_id: int
                message: Any

            cleared_msg = FakeMessage(
                id=960,
                raw_text="Vídeo",
                sender_id=55555,
                sender=downloader_bot,
                reactions=None,
            )
            assert (
                await engine.handle_edited_message_reactions(
                    _EditEvent(chat_id=SOURCE_ID, message=cleared_msg)
                )
                is None
            )
            third = await engine.handle_reaction_update(
                _reaction_update(msg_id=960, emojis=["👍"])
            )
            assert third is not None and third.succeeded_count == 3

    async def test_migrated_target_loop_guard_partial_album_delete_and_confirm_failure(
        self,
    ) -> None:
        legacy_target_id = -77777

        class _LoopPeerDir(FakePeerDir):
            async def resolve_peer_id(
                self,
                peer_id: int,
                *,
                use_cached: bool = True,
                refresh_on_miss: bool = True,
            ) -> ResolvedPeer:
                if peer_id == legacy_target_id:
                    return self._peers[SOURCE_ID]
                return await super().resolve_peer_id(
                    peer_id,
                    use_cached=use_cached,
                    refresh_on_miss=refresh_on_miss,
                )

        with ShareStore(":memory:") as store:
            store.set_source_chat(SOURCE_ID, str(SOURCE_ID), "Grupo Origem")
            profile = store.create_profile("LoopCheck", ProfileOptions(forward_delay_seconds=0.0))
            store.add_target(
                profile.id,
                peer_id=legacy_target_id,
                raw_spec=str(legacy_target_id),
                title="Migrado Para Origem",
                kind="Grupo",
                is_public=False,
            )
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=_LoopPeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )
            res = await engine.handle_messages(SOURCE_ID, (FakeMessage(id=50, raw_text="Oi"),))
            assert res.deliveries == ()
            assert client.calls == []

        class _PartialAlbumClient(FakeForwardClient):
            async def get_messages(self, entity: Any, *, ids: list[int]) -> list[Any]:
                return [FakeMessage(id=10, raw_text="A"), None, FakeMessage(id=12, raw_text="C")]

        with _seed_store(
            ProfileOptions(confirm_before_forward=True, forward_delay_seconds=0.0)
        ) as store:
            album_client = _PartialAlbumClient()
            engine_ok = ForwardingEngine(
                client=album_client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )
            queued = await engine_ok.handle_messages(
                SOURCE_ID,
                (
                    FakeMessage(id=10, raw_text="A"),
                    FakeMessage(id=11, raw_text="B"),
                    FakeMessage(id=12, raw_text="C"),
                ),
            )
            assert queued.pending_token == 1
            _, _, confirmed = await engine_ok.confirm_pending(1)
            assert confirmed is not None
            assert confirmed.message_ids == (10, 12)
            assert all(call["messages"] == [10, 12] for call in album_client.calls)

            async def _failing_prompt(_: Any) -> None:
                raise RuntimeError("bot sem permissão")

            engine_fail = ForwardingEngine(
                client=FakeForwardClient(),
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                on_confirmation_requested=_failing_prompt,
                sleep=_noop_sleep,
            )
            failed_prompt = await engine_fail.handle_messages(
                SOURCE_ID, (FakeMessage(id=20, raw_text="X"),)
            )
            assert failed_prompt.skipped_reason == "confirmation_request_failed"
            assert engine_fail.pending_count == 0
