"""Unit tests for the in-group BotControlPanel commands, inline buttons, and authz."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from telethon import TelegramClient, errors, types

from share4all.bot_panel import (
    BotControlPanel,
    render_chats_browser,
    render_confirmation_prompt,
    render_main_panel,
    render_options_panel,
    render_targets_panel,
)
from share4all.config import PeerSpec
from share4all.forwarder import (
    ForwardBatchResult,
    ForwardingEngine,
    ForwardStats,
    PendingConfirmation,
    TargetDeliveryResult,
)
from share4all.peers import PeerKind, PeerResolutionError, ResolvedPeer
from share4all.storage import ShareStore

OWNER_ID = 777
OTHER_USER_ID = 888
CONTROL_GROUP_ID = -5000000001


@dataclass
class FakeMessageEvent:
    chat_id: int
    sender_id: int
    raw_text: str
    replies: list[tuple[str, Any]]

    async def reply(self, text: str, *, buttons: Any = None) -> None:
        self.replies.append((text, buttons))


@dataclass
class FakeCallbackEvent:
    chat_id: int
    sender_id: int
    data: bytes
    edits: list[tuple[str, Any]]
    answers: list[tuple[str | None, bool]]
    deleted: bool = False

    async def edit(self, text: str, *, buttons: Any = None) -> None:
        # Enforce Telegram's real editMessage constraint: passing `buttons=[]`
        # causes Telethon to build ReplyKeyboardMarkup, which Telegram rejects!
        markup = TelegramClient.build_reply_markup(buttons)
        if isinstance(markup, types.ReplyKeyboardMarkup):
            raise errors.ReplyMarkupInvalidError(request=None)
        self.edits.append((text, buttons))

    async def delete(self) -> None:
        self.deleted = True

    async def answer(self, text: str | None = None, *, alert: bool = False) -> None:
        self.answers.append((text, alert))


class FakeBotClient:
    def __init__(self) -> None:
        self.handlers: list[tuple[Any, Any]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.requests: list[Any] = []

    def add_event_handler(self, callback: Any, event: Any) -> None:
        self.handlers.append((callback, event))

    async def send_message(
        self,
        entity: Any,
        message: str,
        *,
        buttons: Any = None,
        reply_to: int | None = None,
    ) -> None:
        self.sent_messages.append(
            {"entity": entity, "message": message, "buttons": buttons, "reply_to": reply_to}
        )

    async def __call__(self, request: Any) -> None:
        self.requests.append(request)


class FakePeerDirectory:
    def __init__(
        self,
        peers: list[ResolvedPeer],
        *,
        noforwards_ids: set[int] | None = None,
    ) -> None:
        self._by_id = {peer.peer_id: peer for peer in peers}
        self._by_username = {
            peer.username.lower(): peer for peer in peers if peer.username is not None
        }
        self._noforwards = noforwards_ids or set()

    async def resolve(self, spec: PeerSpec, *, refresh_on_miss: bool = True) -> ResolvedPeer:
        if spec.peer_id is not None:
            if spec.peer_id in self._by_id:
                return self._by_id[spec.peer_id]
            for peer in self._by_id.values():
                if peer.peer_id == -(1_000_000_000_000 + abs(spec.peer_id)):
                    return peer
        if spec.username and spec.username.lower() in self._by_username:
            return self._by_username[spec.username.lower()]
        raise PeerResolutionError(f"Não encontrado: {spec.safe_label()}")

    async def resolve_peer_id(
        self,
        peer_id: int,
        *,
        use_cached: bool = True,
        refresh_on_miss: bool = True,
    ) -> ResolvedPeer:
        if peer_id in self._by_id:
            return self._by_id[peer_id]
        raise PeerResolutionError(f"Não encontrado: {peer_id}")

    def has_noforwards(self, peer_id: int) -> bool:
        return peer_id in self._noforwards

    async def list_dialogs(
        self,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[ResolvedPeer]:
        q = search.lower() if search else None
        result = [
            peer
            for peer in self._by_id.values()
            if q is None or q in peer.title.lower() or q in str(peer.peer_id)
        ]
        return result[:limit] if limit else result


def _sample_peers() -> list[ResolvedPeer]:
    return [
        ResolvedPeer(
            peer_id=CONTROL_GROUP_ID,
            input_peer=types.InputPeerChat(5000000001),
            kind=PeerKind.GROUP,
            title="Share4All Controle",
            is_public=False,
        ),
        ResolvedPeer(
            peer_id=2001,
            input_peer=types.InputPeerUser(2001, 2),
            kind=PeerKind.USER,
            title="Perfil Privado",
            is_public=False,
        ),
        ResolvedPeer(
            peer_id=-1002000000009,
            input_peer=types.InputPeerChannel(2000000009, 3),
            kind=PeerKind.SUPERGROUP,
            title="Supergrupo Tech",
            is_public=True,
            username="tech_sg",
        ),
    ]


def _all_callback_payloads(buttons: list[list[Any]]) -> list[bytes]:
    payloads: list[bytes] = []
    for row in buttons:
        for btn in row:
            data = getattr(btn, "data", None)
            if isinstance(data, bytes):
                payloads.append(data)
    return payloads


class TestBotPanelAuthorization:
    async def test_rejects_non_owner_commands_and_button_clicks(self) -> None:
        with ShareStore(":memory:") as store:
            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), "Controle")
            profile = store.create_profile("Amigos")
            bot = FakeBotClient()
            peers = FakePeerDirectory(_sample_peers())
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )

            # Non-owner command must be ignored completely.
            msg_evt = FakeMessageEvent(CONTROL_GROUP_ID, OTHER_USER_ID, "/newprofile Hacked", [])
            await panel._on_message(msg_evt)
            assert msg_evt.replies == []
            assert store.get_profile_by_name("Hacked") is None

            # Non-owner button click gets alert and mutates nothing.
            cb_evt = FakeCallbackEvent(
                CONTROL_GROUP_ID, OTHER_USER_ID, f"tg:{profile.id}:ol".encode(), [], []
            )
            await panel._on_callback(cb_evt)
            assert cb_evt.edits == []
            assert cb_evt.answers == [("Acesso restrito ao dono da conta.", True)]
            reloaded = store.get_profile_by_id(profile.id)
            assert reloaded is not None and reloaded.options.only_links is True


class TestBotPanelWorkflows:
    async def test_setgroup_profiles_buttons_options_and_chats_browser(self) -> None:
        with ShareStore(":memory:") as store:
            bot = FakeBotClient()
            peers = FakePeerDirectory(_sample_peers())
            stats = ForwardStats(batches_forwarded=3, deliveries_succeeded=5, deliveries_failed=1)
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
                stats_provider=lambda: stats,
            )

            # 1. /setgroup binds the control group.
            set_evt = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/setgroup", [])
            await panel._on_message(set_evt)
            assert store.get_source_chat() is not None
            assert store.get_source_chat().peer_id == CONTROL_GROUP_ID  # type: ignore[union-attr]
            assert "Grupo remetente definido" in set_evt.replies[0][0]

            # 2. Create two profiles via commands.
            for cmd in ("/newprofile Amigos", "/newprofile Tech"):
                evt = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, cmd, [])
                await panel._on_message(evt)
                assert "criado" in evt.replies[0][0]

            amigos = store.get_profile_by_name("Amigos")
            tech = store.get_profile_by_name("Tech")
            assert amigos is not None and tech is not None
            assert store.get_active_profile_id() == amigos.id

            # 3. Switch active profile via inline button click!
            cb_use = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"u:{tech.id}".encode(), [], []
            )
            await panel._on_callback(cb_use)
            assert store.get_active_profile_id() == tech.id
            assert cb_use.edits
            assert all(len(d) <= 64 for d in _all_callback_payloads(cb_use.edits[0][1]))

            # 4. Add targets via /add (including unmarked supergroup ID + private user).
            add_evt = FakeMessageEvent(
                CONTROL_GROUP_ID, OWNER_ID, "/add 2001 2000000009", []
            )
            await panel._on_message(add_evt)
            reloaded_tech = store.get_profile_by_id(tech.id)
            assert reloaded_tech is not None
            assert {t.peer_id for t in reloaded_tech.targets} == {2001, -1002000000009}

            # 5. Toggle per-profile options via inline buttons.
            cb_ol = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"tg:{tech.id}:ol".encode(), [], []
            )
            cb_da = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"tg:{tech.id}:da".encode(), [], []
            )
            cb_dl = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"dl:{tech.id}".encode(), [], []
            )
            await panel._on_callback(cb_ol)
            await panel._on_callback(cb_da)
            await panel._on_callback(cb_dl)

            reloaded_tech = store.get_profile_by_id(tech.id)
            assert reloaded_tech is not None
            assert reloaded_tech.options.only_links is False
            assert reloaded_tech.options.drop_author is False
            assert reloaded_tech.options.forward_delay_seconds == 1.0

            # 6. Toggle chat membership via 1-tap account chats browser.
            cb_toggle_off = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"ac:{tech.id}:2001:0:0".encode(), [], []
            )
            await panel._on_callback(cb_toggle_off)
            reloaded_tech = store.get_profile_by_id(tech.id)
            assert reloaded_tech is not None
            assert [t.peer_id for t in reloaded_tech.targets] == [-1002000000009]

            # 7. Pause via button and check /status and /check.
            cb_pause = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"ps", [], [])
            await panel._on_callback(cb_pause)
            assert store.is_paused() is True

            status_evt = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/status", [])
            await panel._on_message(status_evt)
            assert "3 envio(s)" in status_evt.replies[0][0]
            assert "Pausado" in status_evt.replies[0][0]

            check_evt = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/check", [])
            await panel._on_message(check_evt)
            assert "1/1" in check_evt.replies[0][0]

    async def test_notify_delivery_formats_success_and_partial_failure(self) -> None:
        with ShareStore(":memory:") as store:
            profile = store.create_profile("Tech")
            bot = FakeBotClient()
            peers = FakePeerDirectory(_sample_peers())
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )
            target = _sample_peers()[1]

            ok_res = ForwardBatchResult(
                source_chat_id=CONTROL_GROUP_ID,
                message_ids=(42,),
                profile_name="Tech",
                deliveries=(TargetDeliveryResult(target=target, ok=True),),
            )
            await panel.notify_delivery(profile, ok_res)
            assert "1/1" in bot.sent_messages[-1]["message"]
            assert bot.sent_messages[-1]["reply_to"] == 42

            fail_res = ForwardBatchResult(
                source_chat_id=CONTROL_GROUP_ID,
                message_ids=(43,),
                profile_name="Tech",
                deliveries=(TargetDeliveryResult(target=target, ok=False, error="blocked"),),
            )
            await panel.notify_delivery(profile, fail_res)
            assert "0/1" in bot.sent_messages[-1]["message"]
            assert "blocked" in bot.sent_messages[-1]["message"]

    def test_all_renderers_keep_callback_data_within_64_byte_telegram_limit(self) -> None:
        with ShareStore(":memory:") as store:
            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), "Controle")
            profile = store.create_profile("PerfilMuitoLongoParaTeste123456")
            store.add_target(
                profile.id,
                peer_id=-1002000000009,
                raw_spec="-1002000000009",
                title="Supergrupo Tech",
                kind="Supergrupo",
                is_public=True,
            )
            snap = store.snapshot()
            loaded = snap.active_profile
            assert loaded is not None

            for _, btns in (
                render_main_panel(snap),
                render_targets_panel(loaded, page=0),
                render_options_panel(loaded),
                render_confirmation_prompt(
                    PendingConfirmation(
                        token=999999,
                        source_chat_id=CONTROL_GROUP_ID,
                        message_ids=(10, 11),
                        profile_id=loaded.id,
                        profile_name=loaded.name,
                        target_count=1,
                        created_at=0.0,
                    )
                ),
                render_chats_browser(
                    profile=loaded,
                    dialogs=_sample_peers(),
                    source_peer_id=CONTROL_GROUP_ID,
                    page=0,
                    search_token=1,
                    search_query="tech",
                ),
            ):
                for payload in _all_callback_payloads(btns):
                    assert len(payload) <= 64

    async def test_options_toggles_and_end_to_end_confirmation_buttons(self) -> None:
        class _DummyUserClient:
            def __init__(self) -> None:
                self.forwarded: list[dict[str, Any]] = []

            async def forward_messages(
                self,
                *,
                entity: Any,
                messages: int | list[int],
                from_peer: Any,
                drop_author: bool,
                drop_media_captions: bool = False,
            ) -> list[Any]:
                self.forwarded.append(
                    {
                        "entity": entity,
                        "messages": messages,
                        "drop_author": drop_author,
                        "drop_media_captions": drop_media_captions,
                    }
                )
                return []

        @dataclass
        class _Msg:
            id: int
            raw_text: str
            out: bool = True
            sender_id: int = OWNER_ID

        async def _noop_sleep(_: float) -> None:
            return None

        with ShareStore(":memory:") as store:
            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), "Controle")
            profile = store.create_profile("Tech")
            store.add_target(
                profile.id,
                peer_id=2001,
                raw_spec="2001",
                title="Perfil Privado",
                kind="Perfil",
                is_public=False,
            )

            bot = FakeBotClient()
            user_client = _DummyUserClient()
            peers = FakePeerDirectory(_sample_peers())
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )
            engine = ForwardingEngine(
                client=user_client,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                on_confirmation_requested=panel.request_confirmation,
                sleep=_noop_sleep,
            )
            panel.attach_engine(engine)

            # Toggle ignore_bots and confirm_before_forward via inline option buttons.
            cb_ib = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"tg:{profile.id}:ib".encode(), [], []
            )
            cb_cf = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"tg:{profile.id}:cf".encode(), [], []
            )
            await panel._on_callback(cb_ib)
            await panel._on_callback(cb_cf)

            reloaded = store.get_profile_by_id(profile.id)
            assert reloaded is not None
            assert reloaded.options.ignore_bots is True
            assert reloaded.options.confirm_before_forward is True

            # New link message triggers confirmation prompt instead of immediate forward.
            res = await engine.handle_messages(
                CONTROL_GROUP_ID, (_Msg(id=500, raw_text="https://example.com/editable"),)
            )
            assert res.skipped_reason == "awaiting_confirmation"
            assert res.pending_token == 1
            assert user_client.forwarded == []
            assert len(bot.sent_messages) == 1
            assert bot.sent_messages[0]["reply_to"] == 500
            assert "editar sua mensagem" in bot.sent_messages[0]["message"]

            # Non-owner tapping confirm is denied.
            cb_other = FakeCallbackEvent(CONTROL_GROUP_ID, OTHER_USER_ID, b"cf:1", [], [])
            await panel._on_callback(cb_other)
            assert cb_other.answers == [("Acesso restrito ao dono da conta.", True)]
            assert user_client.forwarded == []

            # Owner tapping confirm deletes the button message and starts forwarding.
            cb_ok = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"cf:1", [], [])
            await panel._on_callback(cb_ok)
            assert cb_ok.deleted is True
            assert len(user_client.forwarded) == 1
            assert user_client.forwarded[0]["messages"] == 500
            assert "1/1" in bot.sent_messages[-1]["message"]
            assert bot.sent_messages[-1]["reply_to"] == 500

            # Stale/repeated click on already-confirmed token deletes safely without re-sending.
            cb_repeat = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"cf:1", [], [])
            await panel._on_callback(cb_repeat)
            assert cb_repeat.deleted is True
            assert len(user_client.forwarded) == 1

            # Second message cancelled via Cancel deletes button message without forwarding.
            res2 = await engine.handle_messages(
                CONTROL_GROUP_ID, (_Msg(id=501, raw_text="https://example.com/nope"),)
            )
            assert res2.pending_token == 2
            cb_cancel = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"cx:2", [], [])
            await panel._on_callback(cb_cancel)
            assert cb_cancel.deleted is True
            assert len(user_client.forwarded) == 1
            assert cb_cancel.answers[-1] == ("Envio cancelado", False)

            # Toggling only_media button automatically disables only_links.
            cb_om = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"tg:{profile.id}:om".encode(), [], []
            )
            await panel._on_callback(cb_om)
            after_om = store.get_profile_by_id(profile.id)
            assert after_om is not None
            assert after_om.options.only_media is True
            assert after_om.options.only_links is False
