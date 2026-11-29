"""Unit tests for the in-group BotControlPanel commands, inline buttons, and authz."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from telethon import TelegramClient, errors, types
from telethon.extensions import markdown

from share4all.bot_panel import (
    _MAX_SEARCH_TOKENS,
    BotControlPanel,
    _help_text,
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
            if not isinstance(data, bytes):
                btn_type = getattr(btn, "type", None)
                data = getattr(btn_type, "data", None)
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
                CONTROL_GROUP_ID, OTHER_USER_ID, f"tg:{profile.id}:il".encode(), [], []
            )
            await panel._on_callback(cb_evt)
            assert cb_evt.edits == []
            assert cb_evt.answers == [("Acesso restrito ao dono da conta.", True)]
            reloaded = store.get_profile_by_id(profile.id)
            assert reloaded is not None and reloaded.options.ignore_links is False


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
            cb_il = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"tg:{tech.id}:il".encode(), [], []
            )
            cb_da = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"tg:{tech.id}:da".encode(), [], []
            )
            cb_dl = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"dl:{tech.id}".encode(), [], []
            )
            await panel._on_callback(cb_il)
            await panel._on_callback(cb_da)
            await panel._on_callback(cb_dl)

            reloaded_tech = store.get_profile_by_id(tech.id)
            assert reloaded_tech is not None
            assert reloaded_tech.options.ignore_links is True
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
                payloads = _all_callback_payloads(btns)
                assert payloads
                for payload in payloads:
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
            ) -> list[Any]:
                self.forwarded.append(
                    {
                        "entity": entity,
                        "messages": messages,
                        "drop_author": drop_author,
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

            # Toggling ignore_links button flips ignore_links on and off cleanly.
            cb_il = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"tg:{profile.id}:il".encode(), [], []
            )
            await panel._on_callback(cb_il)
            after_il = store.get_profile_by_id(profile.id)
            assert after_il is not None
            assert after_il.options.ignore_links is True


def _assert_clean_telethon_markdown(text: str) -> str:
    plain, entities = markdown.parse(text)
    for stray in ("**", "__", "`"):
        assert stray not in plain, f"Stray {stray!r} in parsed text: {plain!r}"
    for line in plain.splitlines():
        assert not (line.startswith("_") or line.endswith("_")), (
            f"Unparsed single-underscore italic in line: {line!r}"
        )
    for idx, first in enumerate(entities):
        for second in entities[idx + 1 :]:
            overlaps = (
                first.offset < second.offset + second.length
                and second.offset < first.offset + first.length
            )
            if overlaps:
                assert not isinstance(first, types.MessageEntityCode)
                assert not isinstance(second, types.MessageEntityCode)
    return str(plain)


class TestBotPanelConsistencyAndEdgeCases:
    def test_all_screens_parse_cleanly_in_telethon_markdown_and_cover_all_peer_kinds(self) -> None:
        with ShareStore(":memory:") as store:
            _assert_clean_telethon_markdown(_help_text())
            empty_main, empty_btns = render_main_panel(store.snapshot())
            assert "⚪ Inativo" in _assert_clean_telethon_markdown(empty_main)
            assert _all_callback_payloads(empty_btns) == [b"rf"]

            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), "Grupo `VIP`")
            profile = store.create_profile("Tech")
            store.update_profile_options(profile.id, drop_author=False)
            no_rules_main, _ = render_main_panel(store.snapshot())
            assert "Nenhuma regra ativa" in _assert_clean_telethon_markdown(no_rules_main)

            store.update_profile_options(profile.id, ignore_links=True, drop_author=True)
            store.add_target(
                profile.id,
                peer_id=2001,
                raw_spec="2001",
                title="Perfil Privado",
                kind="Perfil",
                is_public=False,
            )
            snap = store.snapshot()
            loaded = snap.active_profile
            assert loaded is not None

            active_main, _ = render_main_panel(snap)
            assert "Grupo 'VIP'" in _assert_clean_telethon_markdown(active_main)

            _assert_clean_telethon_markdown(render_targets_panel(loaded)[0])
            _assert_clean_telethon_markdown(render_targets_panel(store.create_profile("Vazio"))[0])
            _assert_clean_telethon_markdown(render_options_panel(loaded)[0])
            _assert_clean_telethon_markdown(
                render_confirmation_prompt(
                    PendingConfirmation(
                        token=7,
                        source_chat_id=CONTROL_GROUP_ID,
                        message_ids=(1,),
                        profile_id=loaded.id,
                        profile_name=loaded.name,
                        target_count=1,
                        created_at=0.0,
                    )
                )[0]
            )

            all_kinds = [
                ResolvedPeer(1, None, PeerKind.SAVED_MESSAGES, "Eu", False),
                ResolvedPeer(2001, None, PeerKind.USER, "João", False),
                ResolvedPeer(3001, None, PeerKind.BOT, "DownloadBot", True, "dl_bot"),
                ResolvedPeer(-4001, None, PeerKind.GROUP, "Família", False),
                ResolvedPeer(-1005, None, PeerKind.SUPERGROUP, "Dev", True, "dev"),
                ResolvedPeer(-1009, None, PeerKind.CHANNEL, "News", True, "news"),
            ]
            chats_txt, chats_btns = render_chats_browser(
                profile=loaded,
                dialogs=all_kinds,
                source_peer_id=CONTROL_GROUP_ID,
                page=0,
                search_token=1,
                search_query="a`b",
            )
            parsed_chats = _assert_clean_telethon_markdown(chats_txt)
            assert "Chats da conta" in parsed_chats
            assert "busca: a'b" in parsed_chats
            btn_labels = [btn.text for row in chats_btns for btn in row]
            assert any("[MS]" in label for label in btn_labels)
            assert any("[P]" in label for label in btn_labels)
            assert any("[BOT]" in label for label in btn_labels)
            assert any("[G]" in label for label in btn_labels)
            assert any("[SG]" in label for label in btn_labels)
            assert any("[C]" in label for label in btn_labels)
            assert any(label.startswith("🟢 [P]") for label in btn_labels)
            assert any(label.startswith("⚪ [BOT]") for label in btn_labels)

            ok_res = ForwardBatchResult(
                CONTROL_GROUP_ID,
                (1,),
                "Tech",
                deliveries=(TargetDeliveryResult(all_kinds[1], True),),
            )
            fail_res = ForwardBatchResult(
                CONTROL_GROUP_ID,
                (2,),
                "Tech",
                deliveries=(TargetDeliveryResult(all_kinds[1], False, "err"),),
            )
            _assert_clean_telethon_markdown(
                BotControlPanel._format_delivery_summary("Tech", ok_res)
            )
            _assert_clean_telethon_markdown(
                BotControlPanel._format_delivery_summary("Tech", fail_res)
            )

    async def test_status_matches_panel_across_inactive_active_and_paused_states(self) -> None:
        with ShareStore(":memory:") as store:
            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), "Controle")
            bot = FakeBotClient()
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=FakePeerDirectory(_sample_peers()),  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )

            status_inactive = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/status", [])
            await panel._on_message(status_inactive)
            plain_inactive = _assert_clean_telethon_markdown(status_inactive.replies[0][0])
            assert "⚪ Inativo" in plain_inactive
            assert "🟢 Ativo" not in plain_inactive

            resume_no_profile = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/resume", [])
            await panel._on_message(resume_no_profile)
            assert "selecione um perfil" in resume_no_profile.replies[0][0]

            store.create_profile("Tech")
            status_active = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/status", [])
            await panel._on_message(status_active)
            assert "🟢 Ativo" in _assert_clean_telethon_markdown(status_active.replies[0][0])

            store.set_paused(True)
            status_paused = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/status", [])
            await panel._on_message(status_paused)
            assert "⏸ Pausado" in _assert_clean_telethon_markdown(status_paused.replies[0][0])

    async def test_chats_browser_preserves_profile_context_and_evicts_search_tokens(self) -> None:
        with ShareStore(":memory:") as store:
            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), "Controle")
            amigos = store.create_profile("Amigos")
            tech = store.create_profile("Tech")
            assert store.get_active_profile_id() == amigos.id

            bot = FakeBotClient()
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=FakePeerDirectory(_sample_peers()),  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )

            # Opening /targets -p Tech provides a Chats button bound specifically to Tech.
            t_evt = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/targets -p Tech", [])
            await panel._on_message(t_evt)
            t_payloads = _all_callback_payloads(t_evt.replies[0][1])
            assert f"ch:{tech.id}:0:0".encode() in t_payloads

            # Clicking that button opens Tech's chats browser, not active profile Amigos.
            cb_tech_chats = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"ch:{tech.id}:0:0".encode(), [], []
            )
            await panel._on_callback(cb_tech_chats)
            assert "Tech" in cb_tech_chats.edits[0][0]
            assert f"ac:{tech.id}:2001:0:0".encode() in _all_callback_payloads(
                cb_tech_chats.edits[0][1]
            )

            # Legacy 3-part payload still falls back to active profile (Amigos).
            cb_legacy = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"ch:0:0", [], [])
            await panel._on_callback(cb_legacy)
            assert "Amigos" in cb_legacy.edits[0][0]

            # /chats -p Tech <query> also targets Tech.
            c_evt = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/chats -p Tech tech", [])
            await panel._on_message(c_evt)
            assert "Tech" in c_evt.replies[0][0]

            # Search token cache must bound size and evict oldest entries.
            first_token = panel._register_search_query("first_query")
            for idx in range(_MAX_SEARCH_TOKENS + 10):
                panel._register_search_query(f"query_{idx}")
            assert len(panel._search_tokens) == _MAX_SEARCH_TOKENS
            assert first_token not in panel._search_tokens

    async def test_setgroup_errors_and_command_edge_cases_handled_cleanly(self) -> None:
        with ShareStore(":memory:") as store:
            bot = FakeBotClient()
            peers = FakePeerDirectory(_sample_peers())
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )

            # /setgroup in private chat (positive ID) is rejected cleanly.
            dm_evt = FakeMessageEvent(OWNER_ID, OWNER_ID, "/setgroup", [])
            await panel._on_message(dm_evt)
            assert dm_evt.replies[0][0].startswith("✕ ")

            # /setgroup for an unresolvable group replies with ✕ instead of raising.
            bad_group_evt = FakeMessageEvent(-999999, OWNER_ID, "/setgroup", [])
            await panel._on_message(bad_group_evt)
            assert bad_group_evt.replies[0][0].startswith("✕ ")

            # Bind valid control group and test /add, /remove, /delprofile, and malformed callbacks.
            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), "Controle")
            store.create_profile("Tech")

            empty_add = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/add , ,", [])
            await panel._on_message(empty_add)
            assert "Uso:" in empty_add.replies[0][0]

            failed_add = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/add 99999999", [])
            await panel._on_message(failed_add)
            assert "Nenhum destino adicionado" in failed_add.replies[0][0]

            ok_add = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/add 2001,2000000009", [])
            await panel._on_message(ok_add)
            assert "Destinos atualizados" in ok_add.replies[0][0]

            comma_rm = FakeMessageEvent(
                CONTROL_GROUP_ID, OWNER_ID, "/remove 2001,2000000009", []
            )
            await panel._on_message(comma_rm)
            assert comma_rm.replies[0][0].startswith("✓ Removido(s)")
            assert comma_rm.replies[0][1] is not None
            reloaded = store.get_profile_by_name("Tech")
            assert reloaded is not None and reloaded.targets == ()

            del_evt = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/delprofile Tech", [])
            await panel._on_message(del_evt)
            assert del_evt.replies[0][0].startswith("✓ Perfil")

            # Malformed callback data returns alert without raising unexpected error.
            bad_cb = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"u:not_an_int", [], [])
            await panel._on_callback(bad_cb)
            assert bad_cb.answers == [("Ação não reconhecida.", True)]

    async def test_confirm_skip_reason_is_translated_to_portuguese(self) -> None:
        class _EditedLinkClient:
            async def get_messages(self, entity: Any, *, ids: list[int]) -> list[Any]:
                @dataclass
                class _EditedMsg:
                    id: int
                    raw_text: str

                return [_EditedMsg(id=ids[0], raw_text="https://example.com")]

            async def forward_messages(self, **kwargs: Any) -> list[Any]:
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
            store.update_profile_options(
                profile.id,
                ignore_links=True,
                confirm_before_forward=True,
            )
            store.add_target(
                profile.id,
                peer_id=2001,
                raw_spec="2001",
                title="Perfil Privado",
                kind="Perfil",
                is_public=False,
            )
            bot = FakeBotClient()
            peers = FakePeerDirectory(_sample_peers())
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )
            engine = ForwardingEngine(
                client=_EditedLinkClient(),
                store=store,
                peers=peers,  # type: ignore[arg-type]
                on_confirmation_requested=panel.request_confirmation,
                sleep=_noop_sleep,
            )
            panel.attach_engine(engine)

            res = await engine.handle_messages(CONTROL_GROUP_ID, (_Msg(id=700, raw_text="Oi"),))
            assert res.pending_token == 1

            cb = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"cf:1", [], [])
            await panel._on_callback(cb)
            notice = _assert_clean_telethon_markdown(bot.sent_messages[-1]["message"])
            assert "link_ignored" not in notice
            assert "Ignorar links" in notice

    async def test_markdown_injection_in_titles_and_errors_cannot_corrupt_rendering(self) -> None:
        tricky_title = "Dev ` **VIP** __Chat__ ~~Old~~ [Click](https://evil.com)"
        tricky_peer = ResolvedPeer(
            peer_id=-1003000000001,
            input_peer=types.InputPeerChannel(3000000001, 9),
            kind=PeerKind.SUPERGROUP,
            title=tricky_title,
            is_public=False,
        )
        with ShareStore(":memory:") as store:
            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), tricky_title)
            profile = store.create_profile("Tech")
            store.add_target(
                profile.id,
                peer_id=tricky_peer.peer_id,
                raw_spec=str(tricky_peer.peer_id),
                title=tricky_title,
                kind="Supergrupo",
                is_public=False,
            )
            bot = FakeBotClient()
            peers = FakePeerDirectory([*_sample_peers(), tricky_peer])
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )

            targets_txt, _ = render_targets_panel(store.get_profile_by_id(profile.id) or profile)
            plain_t, ents_t = markdown.parse(targets_txt)
            assert "`" not in plain_t
            assert not any(isinstance(e, types.MessageEntityTextUrl) for e in ents_t)
            assert not any(isinstance(e, types.MessageEntityStrike) for e in ents_t)

            check_evt = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/check", [])
            await panel._on_message(check_evt)
            plain_ck, ents_ck = markdown.parse(check_evt.replies[0][0])
            assert "`" not in plain_ck
            assert not any(isinstance(e, types.MessageEntityTextUrl) for e in ents_ck)
            assert not any(isinstance(e, types.MessageEntityStrike) for e in ents_ck)

            # Total failure uses ✕, partial failure uses ⚠, both shield title & error text.
            all_fail = ForwardBatchResult(
                CONTROL_GROUP_ID,
                (1,),
                "Tech",
                deliveries=(
                    TargetDeliveryResult(
                        target=tricky_peer,
                        ok=False,
                        error="Bad ` [link](https://evil.com)",
                    ),
                ),
            )
            partial_fail = ForwardBatchResult(
                CONTROL_GROUP_ID,
                (2,),
                "Tech",
                deliveries=(
                    TargetDeliveryResult(target=_sample_peers()[1], ok=True),
                    TargetDeliveryResult(target=tricky_peer, ok=False, error="err"),
                ),
            )
            summary_all = BotControlPanel._format_delivery_summary("Tech", all_fail)
            summary_part = BotControlPanel._format_delivery_summary("Tech", partial_fail)
            assert summary_all.startswith("✕ ")
            assert summary_part.startswith("⚠ ")
            plain_fail, ents_fail = markdown.parse(summary_all)
            assert "`" not in plain_fail
            assert not any(isinstance(e, types.MessageEntityTextUrl) for e in ents_fail)

    async def test_cross_bot_commands_missing_profile_flag_and_unbound_unknown_cmd(self) -> None:
        with ShareStore(":memory:") as store:
            bot = FakeBotClient()
            peers = FakePeerDirectory(_sample_peers())
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
                bot_username="Share4AllBot",
            )

            # Command for another bot is ignored even before /setgroup.
            other_bot_cmd = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/start@DownloadBot", [])
            await panel._on_message(other_bot_cmd)
            assert other_bot_cmd.replies == []

            # Unknown command for another bot without @mention before /setgroup is ignored too.
            unknown_cmd = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/dl https://x.com", [])
            await panel._on_message(unknown_cmd)
            assert unknown_cmd.replies == []

            # Known command before /setgroup still gives setup hint.
            known_unbound = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/menu", [])
            await panel._on_message(known_unbound)
            assert "/setgroup" in known_unbound.replies[0][0]

            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), "Controle")
            store.create_profile("Tech")

            # Command explicitly addressed to this bot works; to another bot is ignored.
            self_cmd = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/help@share4allbot", [])
            await panel._on_message(self_cmd)
            assert len(self_cmd.replies) == 1

            ignored_in_group = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/help@OtherBot", [])
            await panel._on_message(ignored_in_group)
            assert ignored_in_group.replies == []

            # Missing profile name after `-p` raises clean validation error on all commands.
            for cmd in (
                "/targets -p",
                "/check -p",
                "/chats -p",
                "/add -p",
                "/remove -p",
                "/config -p",
            ):
                evt = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, cmd, [])
                await panel._on_message(evt)
                assert evt.replies, f"Expected reply for {cmd}"
                assert evt.replies[0][0].startswith("✕ ")
                assert "-p" in evt.replies[0][0]

    async def test_check_limits_warm_retries_4096_cap_and_profile_bound_ck_callback(self) -> None:
        class _CountingPeerDir(FakePeerDirectory):
            def __init__(self, peers_list: list[ResolvedPeer]) -> None:
                super().__init__(peers_list)
                self.refresh_calls = 0

            async def resolve_peer_id(
                self,
                peer_id: int,
                *,
                use_cached: bool = True,
                refresh_on_miss: bool = True,
            ) -> ResolvedPeer:
                if refresh_on_miss:
                    self.refresh_calls += 1
                return await super().resolve_peer_id(
                    peer_id,
                    use_cached=use_cached,
                    refresh_on_miss=refresh_on_miss,
                )

        with ShareStore(":memory:") as store:
            store.set_source_chat(CONTROL_GROUP_ID, str(CONTROL_GROUP_ID), "Controle")
            amigos = store.create_profile("Amigos")
            tech = store.create_profile("Tech")

            # Main panel binds ck:<active.id>.
            _, main_btns = render_main_panel(store.snapshot())
            assert f"ck:{amigos.id}".encode() in _all_callback_payloads(main_btns)

            # Add 60 targets with long titles (some missing) to test 4096 cap & warm retry cap.
            for i in range(60):
                store.add_target(
                    tech.id,
                    peer_id=900000 + i,
                    raw_spec=str(900000 + i),
                    title=f"Grupo Extremamente Longo Para Teste De Limite Telegram #{i:02d}",
                    kind="Grupo",
                    is_public=False,
                )

            counting_peers = _CountingPeerDir(_sample_peers())
            panel = BotControlPanel(
                bot_client=FakeBotClient(),
                store=store,
                peers=counting_peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )

            # Clicking ck:<tech.id> validates Tech even though Amigos is active!
            cb_ck = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, f"ck:{tech.id}".encode(), [], [])
            await panel._on_callback(cb_ck)
            report = cb_ck.edits[0][0]
            assert "Tech" in report
            assert "Resumo:" in report
            assert len(report) <= 4096
            assert counting_peers.refresh_calls == 1

            # Legacy `ck` payload still validates the active profile (Amigos).
            cb_legacy_ck = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"ck", [], [])
            await panel._on_callback(cb_legacy_ck)
            assert "Amigos" in cb_legacy_ck.edits[0][0]

    async def test_remove_dedup_missing_header_ps_inactive_toast_toggle_toast_and_deleted_confirm(
        self,
    ) -> None:
        class _DeletedMsgClient:
            async def get_messages(self, entity: Any, *, ids: list[int]) -> list[Any]:
                return [None]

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
            peers = FakePeerDirectory(_sample_peers())
            panel = BotControlPanel(
                bot_client=bot,
                store=store,
                peers=peers,  # type: ignore[arg-type]
                owner_user_id=OWNER_ID,
            )

            # Duplicate query in /remove does not report the same target as missing.
            rm_dup = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/remove 2001 2001", [])
            await panel._on_message(rm_dup)
            assert "✓ Removido(s)" in rm_dup.replies[0][0]
            assert "Não encontrado" not in rm_dup.replies[0][0]

            # All-missing /remove includes profile header and warning icon.
            rm_miss = FakeMessageEvent(CONTROL_GROUP_ID, OWNER_ID, "/remove 999999", [])
            await panel._on_message(rm_miss)
            assert "Nenhum destino removido" in rm_miss.replies[0][0]
            assert "Tech" in rm_miss.replies[0][0]
            _assert_clean_telethon_markdown(rm_miss.replies[0][0])

            # Toggle chat on then off -> removal toast includes target title.
            cb_add = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"ac:{profile.id}:2001:0:0".encode(), [], []
            )
            await panel._on_callback(cb_add)
            assert cb_add.answers[-1][0] == "Adicionado: Perfil Privado"
            cb_rem = FakeCallbackEvent(
                CONTROL_GROUP_ID, OWNER_ID, f"ac:{profile.id}:2001:0:0".encode(), [], []
            )
            await panel._on_callback(cb_rem)
            assert cb_rem.answers[-1][0] == "Removido: Perfil Privado"

            # Deleted message before confirmation sends notice with reply_to=None.
            store.add_target(
                profile.id,
                peer_id=2001,
                raw_spec="2001",
                title="Perfil Privado",
                kind="Perfil",
                is_public=False,
            )
            store.update_profile_options(profile.id, confirm_before_forward=True)
            engine = ForwardingEngine(
                client=_DeletedMsgClient(),
                store=store,
                peers=peers,  # type: ignore[arg-type]
                on_confirmation_requested=panel.request_confirmation,
                sleep=_noop_sleep,
            )
            panel.attach_engine(engine)
            await engine.handle_messages(CONTROL_GROUP_ID, (_Msg(id=888, raw_text="Oi"),))
            cb_cf = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"cf:1", [], [])
            await panel._on_callback(cb_cf)
            assert bot.sent_messages[-1]["reply_to"] is None
            assert "mensagem apagada" in bot.sent_messages[-1]["message"]

            # Tapping `ps` to unpause when no active profile gives honest inactive toast.
            store.set_paused(True)
            store.delete_profile_by_id(profile.id)
            cb_unpause = FakeCallbackEvent(CONTROL_GROUP_ID, OWNER_ID, b"ps", [], [])
            await panel._on_callback(cb_unpause)
            assert cb_unpause.answers[-1] == ("Pausa removida (selecione um perfil)", False)
