"""MTProto peer/entity resolution for private profiles, groups, and supergroups.

Handles entity cache warm-up (dialogs + contacts) so numeric IDs, phone numbers,
and private invite links resolve reliably via MTProto `InputPeer` access hashes.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from telethon import errors, functions, utils
from telethon.tl import types

from share4all.config import PeerSpec, PeerSpecKind

logger = logging.getLogger(__name__)


class PeerResolutionError(RuntimeError):
    """Raised when one or more configured peers cannot be resolved or are invalid."""


class PeerKind(StrEnum):
    """Human-facing classification of a resolved Telegram entity."""

    SAVED_MESSAGES = "Mensagens Salvas"
    USER = "Perfil"
    BOT = "Bot"
    GROUP = "Grupo"
    SUPERGROUP = "Supergrupo"
    CHANNEL = "Canal"


@dataclass(frozen=True, slots=True)
class ResolvedPeer:
    """Resolved Telegram entity paired with its MTProto `InputPeer`."""

    peer_id: int
    input_peer: Any
    kind: PeerKind
    title: str
    is_public: bool
    username: str | None = None
    spec: PeerSpec | None = None

    @property
    def privacy_label(self) -> str:
        if self.kind is PeerKind.SAVED_MESSAGES:
            return "Pessoal"
        return "Público" if self.is_public else "Privado"

    def display_summary(self) -> str:
        handle = f" (@{self.username})" if self.username else ""
        return f"{self.title}{handle} [{self.kind.value} {self.privacy_label} | id={self.peer_id}]"


@dataclass(frozen=True, slots=True)
class ResolvedRouting:
    """Validated, loop-free routing table from the single source chat to target chats."""

    source: ResolvedPeer
    targets: tuple[ResolvedPeer, ...]

    def __post_init__(self) -> None:
        if not self.targets:
            raise PeerResolutionError("Nenhum destinatário foi resolvido.")

        if any(target.peer_id == self.source.peer_id for target in self.targets):
            raise PeerResolutionError(
                "Configuração inválida (risco de loop infinito): o chat remetente "
                f"{self.source.display_summary()} também aparece na lista de destinos."
            )

    def matches_source(self, peer_id: int) -> bool:
        return peer_id == self.source.peer_id


@dataclass(slots=True)
class EntityWarmCache:
    """In-memory lookup index built from account dialogs and contacts."""

    entities_by_id: dict[int, Any]
    users_by_phone: dict[str, Any]


def _extract_primary_username(entity: Any) -> str | None:
    username = getattr(entity, "username", None)
    if isinstance(username, str) and username:
        return username
    usernames = getattr(entity, "usernames", None)
    if usernames:
        for item in usernames:
            if getattr(item, "active", True) and getattr(item, "username", None):
                return str(item.username)
    return None


def _classify_user(
    entity: types.User,
    peer_id: int,
    input_peer: Any,
    username: str | None,
    spec: PeerSpec | None,
) -> ResolvedPeer:
    full_name = " ".join(
        part for part in (entity.first_name or "", entity.last_name or "") if part
    ).strip()
    if getattr(entity, "is_self", False):
        return ResolvedPeer(
            peer_id=peer_id,
            input_peer=input_peer,
            kind=PeerKind.SAVED_MESSAGES,
            title=full_name or "Mensagens Salvas",
            is_public=False,
            username=username,
            spec=spec,
        )
    if getattr(entity, "bot", False):
        return ResolvedPeer(
            peer_id=peer_id,
            input_peer=input_peer,
            kind=PeerKind.BOT,
            title=full_name or (f"@{username}" if username else f"Bot {entity.id}"),
            is_public=username is not None,
            username=username,
            spec=spec,
        )
    return ResolvedPeer(
        peer_id=peer_id,
        input_peer=input_peer,
        kind=PeerKind.USER,
        title=full_name or (f"@{username}" if username else f"Usuário {entity.id}"),
        is_public=username is not None,
        username=username,
        spec=spec,
    )


def classify_entity(entity: Any, input_peer: Any, spec: PeerSpec | None = None) -> ResolvedPeer:
    """Convert a Telethon entity (`User`, `Chat`, `Channel`) into a `ResolvedPeer`."""
    peer_id = int(utils.get_peer_id(entity))
    username = _extract_primary_username(entity)

    if isinstance(entity, types.User):
        return _classify_user(entity, peer_id, input_peer, username, spec)

    if isinstance(entity, types.Chat):
        return ResolvedPeer(
            peer_id=peer_id,
            input_peer=input_peer,
            kind=PeerKind.GROUP,
            title=getattr(entity, "title", None) or f"Grupo {entity.id}",
            is_public=False,
            username=None,
            spec=spec,
        )

    if isinstance(entity, types.Channel):
        is_supergroup = bool(
            getattr(entity, "megagroup", False) or getattr(entity, "gigagroup", False)
        )
        return ResolvedPeer(
            peer_id=peer_id,
            input_peer=input_peer,
            kind=PeerKind.SUPERGROUP if is_supergroup else PeerKind.CHANNEL,
            title=getattr(entity, "title", None) or f"Canal {entity.id}",
            is_public=username is not None,
            username=username,
            spec=spec,
        )

    raise PeerResolutionError(
        f"Tipo de entidade Telegram não suportado: {type(entity).__name__} (id={peer_id})"
    )


def _normalize_phone_digits(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = "".join(ch for ch in phone if ch.isdigit())
    return digits or None


async def warm_entity_cache(client: Any) -> EntityWarmCache:
    """Populate Telethon's session cache from dialogs and Telegram contacts.

    MTProto requires an `access_hash` to address private users and private
    supergroups by numeric ID. Iterating dialogs and contacts ensures Telethon
    caches these access hashes locally.
    """
    entities_by_id: dict[int, Any] = {}
    users_by_phone: dict[str, Any] = {}

    dialog_count = 0
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        if entity is None:
            continue
        dialog_count += 1
        peer_id = int(utils.get_peer_id(entity))
        entities_by_id[peer_id] = entity
        if isinstance(entity, types.User):
            phone_digits = _normalize_phone_digits(getattr(entity, "phone", None))
            if phone_digits:
                users_by_phone[phone_digits] = entity

    contact_count = 0
    try:
        contacts_result = await client(functions.contacts.GetContactsRequest(hash=0))
        if isinstance(contacts_result, types.contacts.Contacts):
            for user in contacts_result.users:
                contact_count += 1
                peer_id = int(utils.get_peer_id(user))
                entities_by_id.setdefault(peer_id, user)
                phone_digits = _normalize_phone_digits(getattr(user, "phone", None))
                if phone_digits:
                    users_by_phone[phone_digits] = user
    except errors.RPCError as err:
        logger.warning("Não foi possível carregar lista de contatos (continuando): %s", err)

    logger.info(
        "Cache MTProto aquecido: %d diálogos e %d contatos indexados.",
        dialog_count,
        contact_count,
    )
    return EntityWarmCache(entities_by_id=entities_by_id, users_by_phone=users_by_phone)


def _extract_raw_peer_id(peer_id: int) -> int:
    """Strip Telegram's marked-ID prefix (`-` or `-100...`) to obtain the positive raw ID."""
    if peer_id > 0:
        return peer_id
    if peer_id <= -1_000_000_000_000:
        return abs(peer_id) - 1_000_000_000_000
    return abs(peer_id)


def _alternate_marked_ids(peer_id: int) -> tuple[int, ...]:
    """Return alternative Telegram marked IDs sharing the same raw numeric ID."""
    raw_id = _extract_raw_peer_id(peer_id)
    if raw_id <= 0:
        return ()
    candidates = (
        int(utils.get_peer_id(types.PeerChannel(raw_id))),
        int(utils.get_peer_id(types.PeerChat(raw_id))),
        int(utils.get_peer_id(types.PeerUser(raw_id))),
    )
    return tuple(cid for cid in candidates if cid != peer_id)


def _find_alternate_cached_entity(peer_id: int, cache: EntityWarmCache) -> Any | None:
    """Resolve an unmarked or differently-prefixed numeric ID when uniquely present in cache."""
    matches = [
        (cid, cache.entities_by_id[cid])
        for cid in _alternate_marked_ids(peer_id)
        if cid in cache.entities_by_id
    ]
    if not matches:
        return None

    active_matches = [
        (cid, entity)
        for cid, entity in matches
        if not (
            isinstance(entity, types.Chat)
            and (
                getattr(entity, "migrated_to", None) is not None
                or getattr(entity, "deactivated", False)
            )
        )
    ]
    effective = active_matches or matches
    if len(effective) == 1:
        canonical_id, entity = effective[0]
        label = getattr(entity, "title", None) or getattr(entity, "first_name", "") or str(
            canonical_id
        )
        logger.warning(
            "ID %s resolvido automaticamente para %r (ID canônico %s). "
            "Prefira informar %s diretamente para evitar ambiguidades.",
            peer_id,
            label,
            canonical_id,
            canonical_id,
        )
        return entity

    descriptions = ", ".join(
        f"{getattr(entity, 'title', None) or getattr(entity, 'first_name', 'chat')} (id={cid})"
        for cid, entity in effective
    )
    raise PeerResolutionError(
        f"O ID {peer_id} é ambíguo e corresponde a múltiplos chats da sua conta: {descriptions}. "
        "Informe o ID completo (com prefixo '-' ou '-100')."
    )


async def _resolve_by_peer_id(
    client: Any,
    peer_id: int,
    cache: EntityWarmCache,
    *,
    bypass_cache: bool = False,
) -> Any:
    if not bypass_cache:
        cached = cache.entities_by_id.get(peer_id)
        if cached is not None:
            return cached

        alternate = _find_alternate_cached_entity(peer_id, cache)
        if alternate is not None:
            return alternate

    try:
        return await client.get_entity(peer_id)
    except (KeyError, ValueError) as err:
        if bypass_cache:
            alternate = _find_alternate_cached_entity(peer_id, cache)
            if alternate is not None:
                canonical_id = int(utils.get_peer_id(alternate))
                try:
                    return await client.get_entity(canonical_id)
                except (KeyError, ValueError, errors.RPCError) as alt_err:
                    raise PeerResolutionError(
                        f"Não foi possível resolver o ID {peer_id}. "
                        "Confirme se sua conta participa do chat ou se há conversa/contato "
                        "com o perfil (use `/chats` ou `share4all list-chats`)."
                    ) from alt_err
        raise PeerResolutionError(
            f"Não foi possível resolver o ID {peer_id}. "
            "Confirme se sua conta participa do chat ou se há conversa/contato com o perfil "
            "(use `/chats` ou `share4all list-chats`)."
        ) from err
    except errors.RPCError as err:
        raise PeerResolutionError(
            f"Não foi possível resolver o ID {peer_id}. "
            "Confirme se sua conta participa do chat ou se há conversa/contato com o perfil "
            "(use `/chats` ou `share4all list-chats`)."
        ) from err


async def _resolve_by_phone(
    client: Any,
    spec: PeerSpec,
    phone: str,
    cache: EntityWarmCache,
) -> Any:
    digits = _normalize_phone_digits(phone)
    if digits and digits in cache.users_by_phone:
        return cache.users_by_phone[digits]
    try:
        return await client.get_entity(phone)
    except (ValueError, errors.RPCError) as err:
        raise PeerResolutionError(
            f"Não foi possível resolver o telefone {spec.safe_label()}. "
            "O número precisa estar nos seus contatos do Telegram ou possuir conversa aberta."
        ) from err


async def _resolve_by_invite(
    client: Any,
    spec: PeerSpec,
    invite_hash: str,
) -> Any:
    try:
        invite = await client(functions.messages.CheckChatInviteRequest(hash=invite_hash))
    except errors.RPCError as err:
        raise PeerResolutionError(
            f"Link de convite inválido ou expirado ({spec.safe_label()}): {err}"
        ) from err
    if isinstance(invite, types.ChatInviteAlready):
        return invite.chat
    title = (
        getattr(invite, "title", None)
        or getattr(getattr(invite, "chat", None), "title", None)
        or "grupo privado"
    )
    raise PeerResolutionError(
        f"Sua conta ainda não é membro de {title!r} ({spec.safe_label()}). "
        "Entre no grupo/supergrupo pelo app do Telegram antes de usá-lo no Share4All."
    )


async def _resolve_raw_entity(
    client: Any,
    spec: PeerSpec,
    cache: EntityWarmCache,
    *,
    bypass_cache: bool = False,
) -> Any:
    if spec.kind is PeerSpecKind.ME:
        try:
            me = await client.get_me()
        except errors.RPCError as err:
            raise PeerResolutionError(
                f"Não foi possível resolver Mensagens Salvas (`me`): {err}"
            ) from err
        if me is None:
            raise PeerResolutionError("Não foi possível resolver Mensagens Salvas (`me`).")
        return me
    if spec.kind is PeerSpecKind.PEER_ID and spec.peer_id is not None:
        return await _resolve_by_peer_id(client, spec.peer_id, cache, bypass_cache=bypass_cache)
    if spec.kind is PeerSpecKind.USERNAME and spec.username is not None:
        try:
            return await client.get_entity(spec.username)
        except (KeyError, ValueError, errors.RPCError) as err:
            raise PeerResolutionError(
                f"Não foi possível resolver o username @{spec.username}: {err}"
            ) from err
    if spec.kind is PeerSpecKind.PHONE and spec.phone is not None:
        return await _resolve_by_phone(client, spec, spec.phone, cache)
    if spec.kind is PeerSpecKind.INVITE_LINK and spec.invite_hash is not None:
        return await _resolve_by_invite(client, spec, spec.invite_hash)
    raise PeerResolutionError(f"Especificação de peer inválida: {spec.safe_label()}")


async def _follow_group_migration(client: Any, entity: Any) -> Any:
    """If a legacy basic group was migrated to a supergroup, resolve the supergroup."""
    if not isinstance(entity, types.Chat):
        return entity
    migrated_to = getattr(entity, "migrated_to", None)
    if migrated_to is None:
        return entity
    old_id = utils.get_peer_id(entity)
    try:
        new_entity = await client.get_entity(migrated_to)
    except (KeyError, ValueError, errors.RPCError) as err:
        raise PeerResolutionError(
            f"Grupo básico {old_id} foi migrado para supergrupo, "
            f"mas não foi possível resolver o novo supergrupo: {err}"
        ) from err
    new_id = utils.get_peer_id(new_entity)
    logger.warning(
        "Grupo básico %s foi migrado para supergrupo %s; usando o supergrupo.",
        old_id,
        new_id,
    )
    return new_entity


async def resolve_peer(
    client: Any,
    spec: PeerSpec,
    cache: EntityWarmCache,
    *,
    bypass_cache: bool = False,
) -> ResolvedPeer:
    """Resolve a single `PeerSpec` into a `ResolvedPeer` with cached `InputPeer`."""
    raw_entity = await _resolve_raw_entity(client, spec, cache, bypass_cache=bypass_cache)
    if (
        bypass_cache
        and isinstance(raw_entity, types.Chat)
        and getattr(raw_entity, "migrated_to", None) is not None
    ):
        cache.entities_by_id[int(utils.get_peer_id(raw_entity))] = raw_entity
    entity = await _follow_group_migration(client, raw_entity)

    if isinstance(entity, (types.ChatForbidden, types.ChannelForbidden)):
        title = getattr(entity, "title", str(entity.id))
        raise PeerResolutionError(
            f"Sem acesso ao chat {title!r} ({spec.safe_label()}): a conta não possui permissão."
        )

    if isinstance(entity, types.Chat) and (
        getattr(entity, "deactivated", False) or getattr(entity, "left", False)
    ):
        raise PeerResolutionError(
            f"Sua conta não participa mais do grupo {entity.title!r} ({spec.safe_label()})."
        )

    if isinstance(entity, types.Channel) and getattr(entity, "left", False):
        raise PeerResolutionError(
            f"Sua conta não participa do supergrupo/canal {entity.title!r} ({spec.safe_label()})."
        )

    if spec.kind is PeerSpecKind.ME:
        input_peer: Any = types.InputPeerSelf()
    else:
        try:
            input_peer = await client.get_input_entity(entity)
        except (KeyError, ValueError, errors.RPCError) as err:
            raise PeerResolutionError(
                f"Não foi possível obter acesso MTProto para {spec.safe_label()}: {err}"
            ) from err
    resolved = classify_entity(entity=entity, input_peer=input_peer, spec=spec)
    cache.entities_by_id[resolved.peer_id] = entity
    return resolved


async def _resolve_unique_peers(
    client: Any,
    specs: Sequence[PeerSpec],
    cache: EntityWarmCache,
) -> tuple[ResolvedPeer, ...]:
    resolved: list[ResolvedPeer] = []
    seen_ids: set[int] = set()
    for spec in specs:
        peer = await resolve_peer(client, spec, cache)
        if peer.peer_id in seen_ids:
            logger.debug("Peer duplicado ignorado após resolução: %s", peer.display_summary())
            continue
        seen_ids.add(peer.peer_id)
        resolved.append(peer)
    return tuple(resolved)


async def resolve_routing(
    client: Any,
    source_spec: PeerSpec,
    target_specs: Sequence[PeerSpec],
    cache: EntityWarmCache | None = None,
) -> ResolvedRouting:
    """Warm cache (if needed), resolve source/targets, and validate loop-freedom."""
    warm_cache = cache if cache is not None else await warm_entity_cache(client)
    source = await resolve_peer(client, source_spec, warm_cache)
    targets = await _resolve_unique_peers(client, target_specs, warm_cache)

    raw_source = warm_cache.entities_by_id.get(source.peer_id)
    if raw_source is not None and getattr(raw_source, "noforwards", False):
        logger.warning(
            "Remetente %s possui proteção de conteúdo (noforwards) ativada; "
            "o Telegram bloqueará encaminhamentos a partir deste chat.",
            source.display_summary(),
        )

    for target in targets:
        if target.kind is PeerKind.CHANNEL:
            logger.warning(
                "Destinatário %s é um canal de transmissão; verifique se sua conta tem "
                "permissão para publicar nele.",
                target.display_summary(),
            )

    return ResolvedRouting(source=source, targets=targets)


async def list_account_dialogs(
    client: Any,
    search: str | None = None,
    limit: int | None = None,
) -> list[ResolvedPeer]:
    """List dialogs visible to the authenticated personal account."""
    query = search.strip().lower() if search else None
    results: list[ResolvedPeer] = []

    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        if entity is None or isinstance(entity, (types.ChatForbidden, types.ChannelForbidden)):
            continue
        if isinstance(entity, types.Chat) and getattr(entity, "migrated_to", None) is not None:
            continue
        try:
            peer = classify_entity(entity=entity, input_peer=dialog.input_entity)
        except PeerResolutionError:
            continue

        if query:
            username_terms = [peer.username, f"@{peer.username}"] if peer.username else []
            haystack = " ".join(
                filter(None, [peer.title, *username_terms, str(peer.peer_id), peer.kind.value])
            ).lower()
            if query not in haystack:
                continue

        results.append(peer)
        if limit is not None and len(results) >= limit:
            break

    return results


class PeerDirectory:
    """Shared runtime peer cache and resolver bound to the personal MTProto client."""

    def __init__(self, client: Any, cache: EntityWarmCache | None = None) -> None:
        self._client = client
        self._cache: EntityWarmCache | None = cache
        self._resolved_by_id: dict[int, ResolvedPeer] = {}

    @property
    def cache(self) -> EntityWarmCache | None:
        return self._cache

    async def warm(self) -> EntityWarmCache:
        """Warm dialogs and contacts cache from Telegram MTProto."""
        self._cache = await warm_entity_cache(self._client)
        self._resolved_by_id.clear()
        return self._cache

    async def ensure_cache(self) -> EntityWarmCache:
        if self._cache is None:
            return await self.warm()
        return self._cache

    async def resolve(
        self,
        spec: PeerSpec,
        *,
        refresh_on_miss: bool = True,
        bypass_cache: bool = False,
    ) -> ResolvedPeer:
        """Resolve a `PeerSpec`, optionally refreshing dialogs once on cache miss."""
        cache = await self.ensure_cache()
        try:
            peer = await resolve_peer(self._client, spec, cache, bypass_cache=bypass_cache)
        except PeerResolutionError:
            if not refresh_on_miss:
                raise
            cache = await self.warm()
            peer = await resolve_peer(self._client, spec, cache, bypass_cache=bypass_cache)
        self._resolved_by_id[peer.peer_id] = peer
        return peer

    async def resolve_peer_id(
        self,
        peer_id: int,
        *,
        use_cached: bool = True,
        refresh_on_miss: bool = True,
    ) -> ResolvedPeer:
        """Resolve a canonical numeric peer ID using fast in-memory lookup when available."""
        if use_cached and peer_id in self._resolved_by_id:
            return self._resolved_by_id[peer_id]
        spec = PeerSpec(kind=PeerSpecKind.PEER_ID, raw=str(peer_id), peer_id=peer_id)
        try:
            return await self.resolve(
                spec,
                refresh_on_miss=refresh_on_miss,
                bypass_cache=not use_cached,
            )
        except PeerResolutionError:
            if not use_cached:
                self._resolved_by_id.pop(peer_id, None)
            raise

    def has_noforwards(self, peer_id: int) -> bool:
        """Return True if the cached entity for `peer_id` has content protection enabled."""
        if self._cache is None:
            return False
        raw = self._cache.entities_by_id.get(peer_id)
        return bool(raw is not None and getattr(raw, "noforwards", False))

    async def list_dialogs(
        self,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[ResolvedPeer]:
        """List personal-account dialogs and update the in-memory resolved peer cache."""
        dialogs = await list_account_dialogs(self._client, search=search, limit=limit)
        for peer in dialogs:
            self._resolved_by_id[peer.peer_id] = peer
        return dialogs

