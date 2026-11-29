"""Unit tests for dynamic SQLite-backed ForwardingEngine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from telethon import errors, events
from telethon.tl import types

from share4all.forwarder import ForwardBatchResult, ForwardingEngine, PendingConfirmation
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
    async def test_forwards_link_message_with_pacing_and_notifies_callback(self) -> None:
        opts = ProfileOptions(only_links=True, drop_author=True, forward_delay_seconds=0.5)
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

    async def test_hot_switches_active_profile_and_per_profile_options_live(self) -> None:
        opts_a = ProfileOptions(only_links=True, drop_author=True, forward_delay_seconds=0.0)
        opts_b = ProfileOptions(only_links=False, drop_author=False, forward_delay_seconds=0.0)
        with _seed_store(opts_a) as store:
            p2 = store.create_profile("SemFiltro", options=opts_b)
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

            # Under profile 1 (only_links=True), plain text is skipped.
            r1 = await engine.handle_messages(SOURCE_ID, (FakeMessage(id=1, raw_text="Oi"),))
            assert r1.skipped_reason == "no_link"
            assert client.calls == []

            # Switch active profile in SQLite live -> plain text now forwards to profile 2 only!
            store.set_active_profile_by_name("SemFiltro")
            r2 = await engine.handle_messages(SOURCE_ID, (FakeMessage(id=2, raw_text="Oi"),))
            assert r2.profile_name == "SemFiltro"
            assert r2.succeeded_count == 1
            assert [c["target_id"] for c in client.calls] == [2001]
            assert client.calls[0]["drop_author"] is False

    async def test_ignores_bot_messages_commands_and_paused_state(self) -> None:
        with _seed_store(ProfileOptions(only_links=False, forward_delay_seconds=0.0)) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # Message sent by control bot (even with link) must be ignored.
            r_bot = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=10, raw_text="https://example.com", sender_id=BOT_USER_ID),),
            )
            assert r_bot.skipped_reason == "ignored_sender"

            # Slash command containing URL must NEVER be forwarded.
            r_cmd = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=11, raw_text="/add https://t.me/+SecretHash"),),
            )
            assert r_cmd.skipped_reason == "command"

            # Paused state skips forwarding cleanly.
            store.set_paused(True)
            r_paused = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=12, raw_text="https://example.com"),),
            )
            assert r_paused.skipped_reason == "paused"
            assert client.calls == []

    async def test_respects_only_own_messages_and_albums_deduplication(self) -> None:
        with _seed_store(
            ProfileOptions(only_links=True, only_own_messages=True, forward_delay_seconds=0.0)
        ) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )

            r_in = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=10, raw_text="https://example.com", out=False),)
            )
            assert r_in.skipped_reason == "not_own_message"

            album = [
                FakeMessage(id=101, raw_text="", out=True),
                FakeMessage(id=102, raw_text="https://example.org/album", out=True),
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
                SOURCE_ID, (FakeMessage(id=77, raw_text="https://example.com"),)
            )
            assert sleeps == [5.0]
            assert res.succeeded_count == 2
            assert res.failed_count == 1
            assert res.deliveries[0].retried_after_flood_wait is True

        # Unresolvable target does not block remaining targets.
        with _seed_store(ProfileOptions(forward_delay_seconds=0.0)) as store:
            client2 = FakeForwardClient()
            engine2 = ForwardingEngine(
                client=client2,
                store=store,
                peers=FakePeerDir(missing_ids={2001}),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )
            res2 = await engine2.handle_messages(
                SOURCE_ID, (FakeMessage(id=78, raw_text="https://example.com"),)
            )
            assert res2.succeeded_count == 2
            assert res2.failed_count == 1

        # ChatForwardsRestrictedError & PeerFloodError abort batch immediately.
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
                    SOURCE_ID, (FakeMessage(id=79, raw_text="https://example.com"),)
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
            assert len(client.handlers) == 2

            new_msg_cb, new_msg_event = client.handlers[0]
            album_cb, album_event = client.handlers[1]
            assert isinstance(new_msg_event, events.NewMessage)
            assert isinstance(album_event, events.Album)

            grouped_msg = FakeMessage(id=200, raw_text="https://example.com", grouped_id=999)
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

        with _seed_store(
            ProfileOptions(only_links=True, ignore_bots=True, forward_delay_seconds=0.0)
        ) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )

            # Direct sender.bot=True is skipped.
            bot_msg = FakeMessage(
                id=1, raw_text="https://example.com", sender_id=55555, sender=other_bot
            )
            r_bot = await engine.handle_messages(SOURCE_ID, (bot_msg,))
            assert r_bot.skipped_reason == "bot_sender"

            # Async get_sender() fallback also detects bot sender.
            r_bot_async = await engine.handle_messages(
                SOURCE_ID,
                (
                    FakeMessage(
                        id=2,
                        raw_text="https://example.com",
                        sender_id=55555,
                        fetched_sender=other_bot,
                    ),
                ),
            )
            assert r_bot_async.skipped_reason == "bot_sender"
            assert client.calls == []

            # Human message forwards normally.
            r_human = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=3, raw_text="https://example.com", sender_id=111, sender=human),),
            )
            assert r_human.succeeded_count == 3

        # With ignore_bots=False, other bots are allowed while our own control bot stays ignored.
        with _seed_store(
            ProfileOptions(only_links=True, ignore_bots=False, forward_delay_seconds=0.0)
        ) as store:
            client2 = FakeForwardClient()
            engine2 = ForwardingEngine(
                client=client2,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                ignored_sender_ids=frozenset({BOT_USER_ID}),
                sleep=_noop_sleep,
            )
            other_bot_msg = FakeMessage(
                id=4, raw_text="https://example.com", sender_id=55555, sender=other_bot
            )
            r_other_bot = await engine2.handle_messages(SOURCE_ID, (other_bot_msg,))
            assert r_other_bot.succeeded_count == 3

            r_own_bot = await engine2.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=5, raw_text="https://example.com", sender_id=BOT_USER_ID),),
            )
            assert r_own_bot.skipped_reason == "ignored_sender"

    async def test_confirm_before_forward_holds_until_confirmed_or_cancelled(self) -> None:
        with _seed_store(
            ProfileOptions(
                only_links=True,
                confirm_before_forward=True,
                forward_delay_seconds=0.0,
            )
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

            # Message is held instead of immediately forwarded.
            res = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=301, raw_text="https://example.com/draft"),)
            )
            assert res.skipped_reason == "awaiting_confirmation"
            assert res.pending_token == 1
            assert client.calls == []
            assert len(requested) == 1
            assert requested[0].message_ids == (301,)

            # Confirm forwards once and atomically consumes the token.
            pending, profile, fwd_res = await engine.confirm_pending(1)
            assert pending is not None and profile is not None and fwd_res is not None
            assert fwd_res.succeeded_count == 3
            assert len(client.calls) == 3

            # Double-confirm is an atomic no-op (zero duplicate sends).
            again = await engine.confirm_pending(1)
            assert again == (None, None, None)
            assert len(client.calls) == 3

            # Cancel discards pending entry without forwarding.
            res2 = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=302, raw_text="https://example.com/cancel"),)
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
                options=ProfileOptions(
                    only_links=True,
                    confirm_before_forward=True,
                    forward_delay_seconds=5.0,
                ),
            )
            # Even with a single target, consecutive posts must respect the delay.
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

            r1 = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=401, raw_text="https://example.com/1"),)
            )
            r2 = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=402, raw_text="https://example.com/2"),)
            )
            r3 = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=403, raw_text="https://example.com/3"),)
            )
            assert r1.pending_token == 1 and r2.pending_token == 2 and r3.pending_token == 3

            # Confirm post 1 -> sends immediately at t=10.0.
            await engine.confirm_pending(1)
            assert sleeps == []

            # Confirm post 2 after 1.5s (t=11.5) -> must sleep remaining 3.5s before sending!
            now[0] += 1.5
            await engine.confirm_pending(2)
            assert sleeps == [3.5]

            # Confirm post 3 after 20s idle (t=35.0) -> no extra sleep needed.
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
                SOURCE_ID, (FakeMessage(id=505, raw_text="https://example.com/slow"),)
            )
            assert sleeps == [4.0]
            assert res.succeeded_count == 3
            assert res.deliveries[2].retried_after_flood_wait is True

    async def test_vt_tiktok_and_youtube_si_block_text_and_strip_media_captions(self) -> None:
        # Even when profile has drop_author=False, stripping media caption forces drop_author=True.
        opts = ProfileOptions(only_links=False, drop_author=False, forward_delay_seconds=0.0)
        with _seed_store(opts) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )

            # Plain text starting with vt.tiktok.com -> never processed.
            r_tt_txt = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=601, raw_text="vt.tiktok.com/ZSN12345/"),),
            )
            assert r_tt_txt.skipped_reason == "blocked_vt_tiktok"

            # Plain text containing YouTube ?si= -> never processed.
            r_yt_txt = await engine.handle_messages(
                SOURCE_ID,
                (FakeMessage(id=602, raw_text="Olha https://youtu.be/abc?si=track123"),),
            )
            assert r_yt_txt.skipped_reason == "blocked_youtube_si"
            assert client.calls == []

            # Media with vt.tiktok.com caption -> forwarded with caption stripped!
            r_tt_media = await engine.handle_messages(
                SOURCE_ID,
                (
                    FakeMessage(
                        id=603,
                        raw_text="Vídeo https://vt.tiktok.com/ZSN12345/",
                        media=types.MessageMediaDocument(),
                    ),
                ),
            )
            assert r_tt_media.succeeded_count == 3
            assert all(c["drop_media_captions"] is True for c in client.calls)
            assert all(c["drop_author"] is True for c in client.calls)

            # Media with YouTube ?si= caption -> forwarded with caption stripped!
            client.calls.clear()
            r_yt_media = await engine.handle_messages(
                SOURCE_ID,
                (
                    FakeMessage(
                        id=604,
                        raw_text="Clipe https://www.youtube.com/watch?v=abc&si=xyz",
                        media=types.MessageMediaPhoto(),
                    ),
                ),
            )
            assert r_yt_media.succeeded_count == 3
            assert all(c["drop_media_captions"] is True for c in client.calls)
            assert all(c["drop_author"] is True for c in client.calls)

            # Normal media without blocked links keeps caption and profile's drop_author=False.
            client.calls.clear()
            r_normal_media = await engine.handle_messages(
                SOURCE_ID,
                (
                    FakeMessage(
                        id=605,
                        raw_text="Clipe limpo https://youtu.be/abc",
                        media=types.MessageMediaPhoto(),
                    ),
                ),
            )
            assert r_normal_media.succeeded_count == 3
            assert all(c["drop_media_captions"] is False for c in client.calls)
            assert all(c["drop_author"] is False for c in client.calls)

    async def test_only_media_mode_ignores_all_links_and_forwards_only_clean_media(self) -> None:
        opts = ProfileOptions(only_links=False, only_media=True, forward_delay_seconds=0.0)
        with _seed_store(opts) as store:
            client = FakeForwardClient()
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )

            r_text = await engine.handle_messages(
                SOURCE_ID, (FakeMessage(id=701, raw_text="Oi sem mídia"),)
            )
            assert r_text.skipped_reason == "media_only"

            r_media_link = await engine.handle_messages(
                SOURCE_ID,
                (
                    FakeMessage(
                        id=702,
                        raw_text="foto com https://example.com no meio",
                        media=types.MessageMediaPhoto(),
                    ),
                ),
            )
            assert r_media_link.skipped_reason == "link_blocked_media_only"
            assert client.calls == []

            r_clean_media = await engine.handle_messages(
                SOURCE_ID,
                (
                    FakeMessage(
                        id=703,
                        raw_text="Foto limpa sem link",
                        media=types.MessageMediaPhoto(),
                    ),
                ),
            )
            assert r_clean_media.succeeded_count == 3
            assert all(c["drop_media_captions"] is False for c in client.calls)

    async def test_confirm_reevaluates_edited_message_before_forwarding(self) -> None:
        class _LiveForwardClient(FakeForwardClient):
            def __init__(self, live_messages: dict[int, Any]) -> None:
                super().__init__()
                self._live_messages = live_messages

            async def get_messages(self, entity: Any, *, ids: list[int]) -> list[Any]:
                return [self._live_messages.get(msg_id) for msg_id in ids]

        opts = ProfileOptions(
            only_links=False,
            drop_author=False,
            confirm_before_forward=True,
            forward_delay_seconds=0.0,
        )
        with _seed_store(opts) as store:
            live: dict[int, Any] = {
                801: FakeMessage(
                    id=801,
                    raw_text="Descrição editada sem link!",
                    media=types.MessageMediaPhoto(),
                )
            }
            client = _LiveForwardClient(live_messages=live)
            engine = ForwardingEngine(
                client=client,
                store=store,
                peers=FakePeerDir(),  # type: ignore[arg-type]
                sleep=_noop_sleep,
            )

            # Originally sent with vt.tiktok.com caption -> pending has drop_media_captions=True.
            r1 = await engine.handle_messages(
                SOURCE_ID,
                (
                    FakeMessage(
                        id=801,
                        raw_text="https://vt.tiktok.com/abc",
                        media=types.MessageMediaPhoto(),
                    ),
                ),
            )
            assert r1.pending_token == 1
            pending = engine.get_pending(1)
            assert pending is not None and pending.drop_media_captions is True

            # User edited caption to remove vt.tiktok.com before confirming -> caption preserved!
            _, _, fwd = await engine.confirm_pending(1)
            assert fwd is not None and fwd.succeeded_count == 3
            assert all(c["drop_media_captions"] is False for c in client.calls)
