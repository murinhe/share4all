"""Unit tests for MTProto peer classification, cache warming, and routing validation."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from telethon import errors, functions, utils
from telethon.tl import types

from share4all.config import parse_peer_spec
from share4all.peers import (
    EntityWarmCache,
    PeerKind,
    PeerResolutionError,
    classify_entity,
    list_account_dialogs,
    resolve_peer,
    resolve_routing,
    warm_entity_cache,
)


def _ch_id(raw_channel_id: int) -> int:
    """Return the exact Telethon marked peer ID for a channel/supergroup."""
    return int(utils.get_peer_id(types.PeerChannel(raw_channel_id)))


@dataclass
class FakeDialog:
    entity: Any
    input_entity: Any


class FakeTelegramClient:
    """Minimal in-memory MTProto client double for peer resolution tests."""

    def __init__(
        self,
        *,
        me: types.User,
        dialogs: list[Any] | None = None,
        contacts: list[types.User] | None = None,
        entities: dict[Any, Any] | None = None,
        invites: dict[str, Any] | None = None,
        contacts_error: Exception | None = None,
    ) -> None:
        self._me = me
        self._dialogs = dialogs or []
        self._contacts = contacts or []
        self._entities = entities or {}
        self._invites = invites or {}
        self._contacts_error = contacts_error

    async def get_me(self) -> types.User:
        return self._me

    async def iter_dialogs(self) -> AsyncIterator[FakeDialog]:
        for entity in self._dialogs:
            yield FakeDialog(entity=entity, input_entity=self._make_input_peer(entity))

    async def get_entity(self, key: Any) -> Any:
        if isinstance(key, types.InputChannel):
            marked_id = _ch_id(key.channel_id)
            if marked_id in self._entities:
                return self._entities[marked_id]
        if key in self._entities:
            return self._entities[key]
        raise ValueError(f"Could not find entity {key!r}")

    async def get_input_entity(self, entity: Any) -> Any:
        return self._make_input_peer(entity)

    async def __call__(self, request: Any) -> Any:
        if isinstance(request, functions.contacts.GetContactsRequest):
            if self._contacts_error is not None:
                raise self._contacts_error
            return types.contacts.Contacts(
                contacts=[],
                saved_count=len(self._contacts),
                users=self._contacts,
            )
        if isinstance(request, functions.messages.CheckChatInviteRequest):
            if request.hash in self._invites:
                return self._invites[request.hash]
            raise errors.InviteHashInvalidError(request=request)
        raise AssertionError(f"Unexpected request: {request!r}")

    @staticmethod
    def _make_input_peer(entity: Any) -> Any:
        if isinstance(entity, types.User):
            return types.InputPeerUser(user_id=entity.id, access_hash=entity.access_hash or 0)
        if isinstance(entity, types.Chat):
            return types.InputPeerChat(chat_id=entity.id)
        if isinstance(entity, types.Channel):
            return types.InputPeerChannel(
                channel_id=entity.id,
                access_hash=entity.access_hash or 0,
            )
        return entity


def _make_user(
    user_id: int,
    *,
    first_name: str = "Alice",
    last_name: str | None = None,
    username: str | None = None,
    phone: str | None = None,
    is_self: bool = False,
    bot: bool = False,
    usernames: list[types.Username] | None = None,
) -> types.User:
    return types.User(
        id=user_id,
        access_hash=user_id * 10,
        first_name=first_name,
        last_name=last_name,
        username=username,
        phone=phone,
        is_self=is_self,
        bot=bot,
        usernames=usernames,
    )


def _make_basic_group(
    chat_id: int,
    title: str = "Grupo Privado",
    *,
    migrated_to: types.InputChannel | None = None,
    left: bool = False,
    deactivated: bool = False,
) -> types.Chat:
    return types.Chat(
        id=chat_id,
        title=title,
        photo=types.ChatPhotoEmpty(),
        participants_count=5,
        date=None,
        version=1,
        migrated_to=migrated_to,
        left=left,
        deactivated=deactivated,
    )


def _make_channel(
    channel_id: int,
    title: str = "Supergrupo",
    *,
    megagroup: bool = True,
    broadcast: bool = False,
    username: str | None = None,
    left: bool = False,
    noforwards: bool = False,
) -> types.Channel:
    return types.Channel(
        id=channel_id,
        title=title,
        photo=types.ChatPhotoEmpty(),
        date=None,
        access_hash=channel_id * 10,
        megagroup=megagroup,
        broadcast=broadcast,
        username=username,
        left=left,
        noforwards=noforwards,
    )


class TestClassifyEntity:
    def test_classifies_all_supported_entity_types(self) -> None:
        me = _make_user(1, first_name="Eu", is_self=True)
        private_user = _make_user(2, first_name="João", last_name="Silva")
        public_user = _make_user(
            3,
            first_name="Maria",
            usernames=[types.Username(username="maria_vip", editable=True, active=True)],
        )
        basic_group = _make_basic_group(400, "Família")
        private_sg = _make_channel(5000000001, "Links SG", megagroup=True)
        public_sg = _make_channel(6000000002, "Comunidade", megagroup=True, username="comunidade")
        public_channel = _make_channel(
            7000000003,
            "Notícias",
            megagroup=False,
            broadcast=True,
            username="news",
        )

        p_me = classify_entity(me, types.InputPeerSelf())
        assert p_me.kind is PeerKind.SAVED_MESSAGES
        assert p_me.privacy_label == "Pessoal"

        p_priv = classify_entity(private_user, types.InputPeerUser(2, 20))
        assert p_priv.kind is PeerKind.USER
        assert p_priv.is_public is False
        assert p_priv.title == "João Silva"

        p_pub = classify_entity(public_user, types.InputPeerUser(3, 30))
        assert p_pub.kind is PeerKind.USER
        assert p_pub.is_public is True
        assert p_pub.username == "maria_vip"

        p_grp = classify_entity(basic_group, types.InputPeerChat(400))
        assert p_grp.kind is PeerKind.GROUP
        assert p_grp.peer_id == -400
        assert p_grp.is_public is False

        p_psg = classify_entity(private_sg, types.InputPeerChannel(5000000001, 50))
        assert p_psg.kind is PeerKind.SUPERGROUP
        assert p_psg.peer_id == _ch_id(5000000001)
        assert p_psg.is_public is False

        p_pubsg = classify_entity(public_sg, types.InputPeerChannel(6000000002, 60))
        assert p_pubsg.kind is PeerKind.SUPERGROUP
        assert p_pubsg.is_public is True
        assert p_pubsg.username == "comunidade"

        p_ch = classify_entity(public_channel, types.InputPeerChannel(7000000003, 70))
        assert p_ch.kind is PeerKind.CHANNEL
        assert p_ch.is_public is True


class TestResolveRouting:
    async def test_resolves_private_profiles_groups_supergroups_and_invites(self) -> None:
        me = _make_user(10, first_name="Eu", is_self=True)
        source_sg = _make_channel(1111111111, "Origem Privada", megagroup=True)
        private_friend = _make_user(2020, first_name="Amigo Privado")
        contact_only_friend = _make_user(
            3030, first_name="Contato Sem Chat", phone="5511988887777"
        )
        private_group = _make_basic_group(4040, "Grupo Basico Privado")
        public_sg = _make_channel(
            5050505050, "Supergrupo Publico", megagroup=True, username="public_sg"
        )
        invite_sg = _make_channel(6060606060, "Supergrupo Convite", megagroup=True)

        client = FakeTelegramClient(
            me=me,
            dialogs=[source_sg, private_friend, private_group],
            contacts=[contact_only_friend],
            entities={"public_sg": public_sg},
            invites={"SecretHash123": types.ChatInviteAlready(chat=invite_sg)},
        )

        routing = await resolve_routing(
            client,
            source_spec=parse_peer_spec(str(_ch_id(1111111111))),
            target_specs=[
                parse_peer_spec("2020"),
                parse_peer_spec("+55 11 98888-7777"),
                parse_peer_spec("-4040"),
                parse_peer_spec("@public_sg"),
                parse_peer_spec("https://t.me/+SecretHash123"),
                parse_peer_spec("me"),
            ],
        )

        assert routing.source.peer_id == _ch_id(1111111111)
        assert [t.peer_id for t in routing.targets] == [
            2020,
            3030,
            -4040,
            _ch_id(5050505050),
            _ch_id(6060606060),
            10,
        ]

    async def test_rejects_loop_when_source_and_target_resolve_to_same_peer(self) -> None:
        me = _make_user(10, first_name="Eu", is_self=True)
        sg = _make_channel(1999999999, "Mesmo Grupo", megagroup=True, username="mesmo_grupo")
        client = FakeTelegramClient(me=me, dialogs=[sg], entities={"mesmo_grupo": sg})

        with pytest.raises(PeerResolutionError, match="loop infinito"):
            await resolve_routing(
                client,
                source_spec=parse_peer_spec(str(_ch_id(1999999999))),
                target_specs=[parse_peer_spec("@mesmo_grupo")],
            )

    async def test_rejects_unjoined_private_invite_link(self) -> None:
        me = _make_user(10, first_name="Eu", is_self=True)
        not_joined = types.ChatInvite(
            title="Grupo Fechado",
            photo=types.PhotoEmpty(id=0),
            participants_count=10,
            color=0,
        )
        client = FakeTelegramClient(me=me, invites={"NotJoinedHash": not_joined})
        cache = await warm_entity_cache(client)

        with pytest.raises(PeerResolutionError, match="ainda não é membro"):
            await resolve_peer(client, parse_peer_spec("https://t.me/+NotJoinedHash"), cache)

    async def test_follows_migrated_basic_group_to_supergroup(self) -> None:
        me = _make_user(10, first_name="Eu", is_self=True)
        migrated_sg = _make_channel(1777777777, "Supergrupo Migrado", megagroup=True)
        old_group = _make_basic_group(
            555,
            "Grupo Antigo",
            migrated_to=types.InputChannel(channel_id=1777777777, access_hash=17777777770),
        )
        client = FakeTelegramClient(
            me=me,
            dialogs=[old_group],
            entities={_ch_id(1777777777): migrated_sg},
        )
        cache = await warm_entity_cache(client)
        resolved = await resolve_peer(client, parse_peer_spec("-555"), cache)
        assert resolved.peer_id == _ch_id(1777777777)
        assert resolved.kind is PeerKind.SUPERGROUP

    async def test_auto_resolves_unmarked_or_differently_prefixed_group_ids(self) -> None:
        me = _make_user(10, first_name="Eu", is_self=True)
        supergroup = _make_channel(2000000001, "Supergrupo Privado", megagroup=True)
        basic_group = _make_basic_group(5000000002, "Grupo Basico Privado")
        client = FakeTelegramClient(me=me, dialogs=[supergroup, basic_group])
        cache = await warm_entity_cache(client)

        # Positive raw supergroup ID (without -100) resolves to canonical supergroup.
        resolved_pos = await resolve_peer(client, parse_peer_spec("2000000001"), cache)
        assert resolved_pos.peer_id == _ch_id(2000000001)
        assert resolved_pos.kind is PeerKind.SUPERGROUP

        # Telegram Web style negative ID without -100 also resolves to canonical supergroup.
        resolved_neg = await resolve_peer(client, parse_peer_spec("-2000000001"), cache)
        assert resolved_neg.peer_id == _ch_id(2000000001)

        # Basic group written with -100 prefix resolves to canonical basic group ID.
        resolved_basic = await resolve_peer(client, parse_peer_spec("-1005000000002"), cache)
        assert resolved_basic.peer_id == -5000000002
        assert resolved_basic.kind is PeerKind.GROUP

    async def test_rejects_ambiguous_unmarked_id_when_multiple_peers_share_raw_id(self) -> None:
        me = _make_user(10, first_name="Eu", is_self=True)
        sg = _make_channel(424242, "Supergrupo", megagroup=True)
        grp = _make_basic_group(424242, "Grupo Basico")
        client = FakeTelegramClient(me=me, dialogs=[sg, grp])
        cache = await warm_entity_cache(client)

        with pytest.raises(PeerResolutionError, match="ambíguo"):
            await resolve_peer(client, parse_peer_spec("424242"), cache)

    async def test_rejects_left_deactivated_or_forbidden_chats(self) -> None:
        me = _make_user(10, first_name="Eu", is_self=True)
        left_sg = _make_channel(1888888888, "Saí Daqui", megagroup=True, left=True)
        deactivated_grp = _make_basic_group(777, "Encerrado", deactivated=True)
        forbidden = types.ChatForbidden(id=999, title="Bloqueado")
        client = FakeTelegramClient(
            me=me,
            entities={
                _ch_id(1888888888): left_sg,
                -777: deactivated_grp,
                -999: forbidden,
            },
        )
        cache = EntityWarmCache(entities_by_id={}, users_by_phone={})

        with pytest.raises(PeerResolutionError, match="não participa"):
            await resolve_peer(client, parse_peer_spec(str(_ch_id(1888888888))), cache)
        with pytest.raises(PeerResolutionError, match="não participa"):
            await resolve_peer(client, parse_peer_spec("-777"), cache)
        with pytest.raises(PeerResolutionError, match="Sem acesso"):
            await resolve_peer(client, parse_peer_spec("-999"), cache)

    async def test_warm_cache_tolerates_contacts_rpc_failure(self) -> None:
        me = _make_user(10, first_name="Eu", is_self=True)
        sg = _make_channel(123456789, "SG", megagroup=True)
        client = FakeTelegramClient(
            me=me,
            dialogs=[sg],
            contacts_error=errors.RPCError(request=None, message="TEMP_FAIL"),
        )
        cache = await warm_entity_cache(client)
        assert _ch_id(123456789) in cache.entities_by_id


class TestListAccountDialogs:
    async def test_filters_and_limits_dialogs(self) -> None:
        me = _make_user(10, first_name="Eu", is_self=True)
        u1 = _make_user(11, first_name="Ana", last_name="Costa")
        sg1 = _make_channel(1200000001, "Ofertas Tech", megagroup=True, username="ofertas_tech")
        migrated = _make_basic_group(
            13,
            "Migrado",
            migrated_to=types.InputChannel(channel_id=1200000001, access_hash=120),
        )
        client = FakeTelegramClient(me=me, dialogs=[u1, sg1, migrated])

        all_dialogs = await list_account_dialogs(client)
        assert [d.peer_id for d in all_dialogs] == [11, _ch_id(1200000001)]

        filtered = await list_account_dialogs(client, search="ofertas")
        assert [d.peer_id for d in filtered] == [_ch_id(1200000001)]

        limited = await list_account_dialogs(client, limit=1)
        assert len(limited) == 1
