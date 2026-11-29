"""Lightweight SQLite persistence for Share4All profiles, targets, and control state.

Uses Python stdlib `sqlite3` with WAL journal mode, foreign-key enforcement,
explicit transactions, and strict domain validation.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from share4all.config import ConfigError, PeerSpecKind, parse_peer_spec

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 4
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


class StorageError(ValueError):
    """Raised when a profile/target operation violates domain or storage invariants."""


class ProfileNotFoundError(StorageError):
    """Raised when a requested profile does not exist."""


class DuplicateProfileError(StorageError):
    """Raised when creating a profile whose name already exists (case-insensitive)."""


@dataclass(frozen=True, slots=True)
class SourceChatRecord:
    """Persisted control/source Telegram group where links and commands are posted."""

    peer_id: int
    raw_spec: str
    title: str


@dataclass(frozen=True, slots=True)
class ProfileOptions:
    """Per-profile forwarding rules and rate-limiting bounds."""

    ignore_links: bool = False
    drop_author: bool = True
    only_own_messages: bool = False
    ignore_bots: bool = False
    confirm_before_forward: bool = False
    forward_delay_seconds: float = 0.5
    max_flood_wait_seconds: int = 60

    def __post_init__(self) -> None:
        if not math.isfinite(self.forward_delay_seconds) or not (
            0.0 <= self.forward_delay_seconds <= 300.0
        ):
            raise StorageError("forward_delay_seconds deve estar entre 0 e 300 segundos.")
        if not (0 <= self.max_flood_wait_seconds <= 3600):
            raise StorageError("max_flood_wait_seconds deve estar entre 0 e 3600 segundos.")


@dataclass(frozen=True, slots=True)
class TargetRecord:
    """A single destination (private profile, group, or supergroup) inside a profile."""

    id: int
    profile_id: int
    peer_id: int
    raw_spec: str
    title: str
    kind: str
    is_public: bool
    username: str | None = None

    @property
    def privacy_label(self) -> str:
        if self.kind == "Mensagens Salvas":
            return "Pessoal"
        return "Público" if self.is_public else "Privado"

    def display_summary(self) -> str:
        handle = f" (@{self.username})" if self.username else ""
        return f"{self.title}{handle} [{self.kind} {self.privacy_label} | id={self.peer_id}]"


@dataclass(frozen=True, slots=True)
class ProfileRecord:
    """Named sharing profile containing per-profile options and target chats."""

    id: int
    name: str
    options: ProfileOptions
    targets: tuple[TargetRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class StoreSnapshot:
    """Consistent point-in-time view of the entire Share4All SQLite state."""

    source_chat: SourceChatRecord | None
    active_profile_id: int | None
    paused: bool
    profiles: tuple[ProfileRecord, ...]

    @property
    def active_profile(self) -> ProfileRecord | None:
        if self.active_profile_id is None:
            return None
        for profile in self.profiles:
            if profile.id == self.active_profile_id:
                return profile
        return None


def validate_profile_name(name: str) -> str:
    """Normalize and validate a profile name."""
    cleaned = name.strip()
    if not _PROFILE_NAME_RE.match(cleaned):
        raise StorageError(
            f"Nome de perfil inválido: {name!r}. Use 1-32 caracteres "
            "(letras, números, '.', '_' ou '-', iniciando com letra ou número)."
        )
    return cleaned


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _harden_permissions(path: Path, mode: int) -> None:
    if os.name != "posix" or not path.exists():
        return
    try:
        os.chmod(path, mode)
    except OSError as err:
        logger.debug("Não foi possível ajustar permissões de %s: %s", path, err)


class ShareStore:
    """SQLite repository managing the control group, profiles, options, and targets."""

    def __init__(self, db_path: Path | str) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self._db_path = Path(db_path)
        if not self._is_memory:
            parent = self._db_path.parent
            if str(parent) not in {"", "."}:
                parent.mkdir(parents=True, exist_ok=True)
                _harden_permissions(parent, 0o700)

        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        if not self._is_memory:
            _harden_permissions(self._db_path, 0o600)

    def close(self) -> None:
        """Close the underlying SQLite connection deterministically."""
        self._conn.close()

    def __enter__(self) -> ShareStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def path(self) -> Path:
        return self._db_path

    def _init_schema(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = ON;")
        if not self._is_memory:
            self._conn.execute("PRAGMA journal_mode = WAL;")

        now = _utc_now()
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    ignore_links INTEGER NOT NULL DEFAULT 0 CHECK (ignore_links IN (0, 1)),
                    drop_author INTEGER NOT NULL DEFAULT 1 CHECK (drop_author IN (0, 1)),
                    only_own_messages INTEGER NOT NULL DEFAULT 0
                        CHECK (only_own_messages IN (0, 1)),
                    ignore_bots INTEGER NOT NULL DEFAULT 0
                        CHECK (ignore_bots IN (0, 1)),
                    confirm_before_forward INTEGER NOT NULL DEFAULT 0
                        CHECK (confirm_before_forward IN (0, 1)),
                    forward_delay_seconds REAL NOT NULL DEFAULT 0.5
                        CHECK (forward_delay_seconds >= 0.0 AND forward_delay_seconds <= 300.0),
                    max_flood_wait_seconds INTEGER NOT NULL DEFAULT 60
                        CHECK (max_flood_wait_seconds >= 0 AND max_flood_wait_seconds <= 3600),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    source_chat_id INTEGER,
                    source_chat_raw TEXT,
                    source_chat_title TEXT,
                    active_profile_id INTEGER REFERENCES profiles(id) ON DELETE SET NULL,
                    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS profile_targets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    peer_id INTEGER NOT NULL,
                    raw_spec TEXT NOT NULL,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    is_public INTEGER NOT NULL DEFAULT 0 CHECK (is_public IN (0, 1)),
                    username TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(profile_id, peer_id)
                );

                CREATE INDEX IF NOT EXISTS idx_profile_targets_profile
                    ON profile_targets(profile_id);
                """
            )
            self._migrate_profiles_columns()
            self._conn.execute(
                """
                INSERT OR IGNORE INTO app_state (id, paused, updated_at)
                VALUES (1, 0, ?)
                """,
                (now,),
            )
            self._conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION};")

    def _migrate_profiles_columns(self) -> None:
        """Idempotently add newer profile columns to existing v1/v2/v3 SQLite databases."""
        existing_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(profiles)").fetchall()
        }
        if "ignore_links" not in existing_cols:
            self._conn.execute(
                "ALTER TABLE profiles ADD COLUMN ignore_links INTEGER NOT NULL DEFAULT 0 "
                "CHECK (ignore_links IN (0, 1))"
            )
            if "only_media" in existing_cols:
                self._conn.execute(
                    "UPDATE profiles SET ignore_links = 1 WHERE only_media = 1"
                )
        if "ignore_bots" not in existing_cols:
            self._conn.execute(
                "ALTER TABLE profiles ADD COLUMN ignore_bots INTEGER NOT NULL DEFAULT 0 "
                "CHECK (ignore_bots IN (0, 1))"
            )
        if "confirm_before_forward" not in existing_cols:
            self._conn.execute(
                "ALTER TABLE profiles ADD COLUMN confirm_before_forward INTEGER NOT NULL "
                "DEFAULT 0 CHECK (confirm_before_forward IN (0, 1))"
            )

    # ------------------------------------------------------------------
    # App state (control/source group, active profile, pause flag)
    # ------------------------------------------------------------------

    def get_source_chat(self) -> SourceChatRecord | None:
        row = self._conn.execute(
            "SELECT source_chat_id, source_chat_raw, source_chat_title FROM app_state WHERE id = 1"
        ).fetchone()
        if row is None or row["source_chat_id"] is None:
            return None
        return SourceChatRecord(
            peer_id=int(row["source_chat_id"]),
            raw_spec=str(row["source_chat_raw"] or row["source_chat_id"]),
            title=str(row["source_chat_title"] or row["source_chat_id"]),
        )

    def set_source_chat(self, peer_id: int, raw_spec: str, title: str) -> SourceChatRecord:
        if peer_id == 0:
            raise StorageError("ID do grupo remetente não pode ser 0.")
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                UPDATE app_state
                SET source_chat_id = ?, source_chat_raw = ?, source_chat_title = ?, updated_at = ?
                WHERE id = 1
                """,
                (peer_id, raw_spec, title, now),
            )
            # Defense in depth: remove the source group from any target list to prevent loops.
            self._conn.execute("DELETE FROM profile_targets WHERE peer_id = ?", (peer_id,))
        return SourceChatRecord(peer_id=peer_id, raw_spec=raw_spec, title=title)

    def is_paused(self) -> bool:
        row = self._conn.execute("SELECT paused FROM app_state WHERE id = 1").fetchone()
        return bool(row and row["paused"])

    def set_paused(self, paused: bool) -> bool:
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                "UPDATE app_state SET paused = ?, updated_at = ? WHERE id = 1",
                (1 if paused else 0, now),
            )
        return paused

    def toggle_paused(self) -> bool:
        now = _utc_now()
        with self._conn:
            row = self._conn.execute("SELECT paused FROM app_state WHERE id = 1").fetchone()
            new_paused = not bool(row and row["paused"])
            self._conn.execute(
                "UPDATE app_state SET paused = ?, updated_at = ? WHERE id = 1",
                (1 if new_paused else 0, now),
            )
        return new_paused

    def get_active_profile_id(self) -> int | None:
        row = self._conn.execute("SELECT active_profile_id FROM app_state WHERE id = 1").fetchone()
        if row is None or row["active_profile_id"] is None:
            return None
        return int(row["active_profile_id"])

    def get_active_profile(self) -> ProfileRecord | None:
        active_id = self.get_active_profile_id()
        if active_id is None:
            return None
        return self.get_profile_by_id(active_id)

    def set_active_profile_by_id(self, profile_id: int | None) -> ProfileRecord | None:
        target_profile: ProfileRecord | None = None
        if profile_id is not None:
            target_profile = self.get_profile_by_id(profile_id)
            if target_profile is None:
                raise ProfileNotFoundError(f"Perfil id={profile_id} não encontrado.")
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                UPDATE app_state
                SET active_profile_id = ?, paused = CASE WHEN ? IS NOT NULL THEN 0 ELSE paused END,
                    updated_at = ?
                WHERE id = 1
                """,
                (profile_id, profile_id, now),
            )
        return target_profile

    def set_active_profile_by_name(self, name: str) -> ProfileRecord:
        profile = self.get_profile_by_name(name)
        if profile is None:
            raise ProfileNotFoundError(f"Perfil {name!r} não encontrado.")
        self.set_active_profile_by_id(profile.id)
        return profile

    def snapshot(self) -> StoreSnapshot:
        """Read the full control state, profiles, and targets atomically."""
        state_row = self._conn.execute(
            """
            SELECT source_chat_id, source_chat_raw, source_chat_title, active_profile_id, paused
            FROM app_state WHERE id = 1
            """
        ).fetchone()
        source_chat: SourceChatRecord | None = None
        active_profile_id: int | None = None
        paused = False
        if state_row is not None:
            if state_row["source_chat_id"] is not None:
                source_chat = SourceChatRecord(
                    peer_id=int(state_row["source_chat_id"]),
                    raw_spec=str(state_row["source_chat_raw"] or state_row["source_chat_id"]),
                    title=str(state_row["source_chat_title"] or state_row["source_chat_id"]),
                )
            if state_row["active_profile_id"] is not None:
                active_profile_id = int(state_row["active_profile_id"])
            paused = bool(state_row["paused"])

        return StoreSnapshot(
            source_chat=source_chat,
            active_profile_id=active_profile_id,
            paused=paused,
            profiles=self.list_profiles(),
        )

    # ------------------------------------------------------------------
    # Profiles CRUD & options
    # ------------------------------------------------------------------

    def create_profile(
        self,
        name: str,
        options: ProfileOptions | None = None,
        *,
        activate_if_none: bool = True,
    ) -> ProfileRecord:
        cleaned = validate_profile_name(name)
        opts = options or ProfileOptions()
        now = _utc_now()
        try:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO profiles (
                        name, ignore_links, drop_author, only_own_messages,
                        ignore_bots, confirm_before_forward,
                        forward_delay_seconds, max_flood_wait_seconds,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cleaned,
                        1 if opts.ignore_links else 0,
                        1 if opts.drop_author else 0,
                        1 if opts.only_own_messages else 0,
                        1 if opts.ignore_bots else 0,
                        1 if opts.confirm_before_forward else 0,
                        opts.forward_delay_seconds,
                        opts.max_flood_wait_seconds,
                        now,
                        now,
                    ),
                )
                profile_id = int(cursor.lastrowid or 0)
                if activate_if_none and self.get_active_profile_id() is None:
                    self._conn.execute(
                        "UPDATE app_state SET active_profile_id = ?, updated_at = ? WHERE id = 1",
                        (profile_id, now),
                    )
        except sqlite3.IntegrityError as err:
            raise DuplicateProfileError(f"Já existe um perfil chamado {cleaned!r}.") from err

        profile = self.get_profile_by_id(profile_id)
        assert profile is not None
        return profile

    def delete_profile_by_name(self, name: str) -> ProfileRecord:
        profile = self.get_profile_by_name(name)
        if profile is None:
            raise ProfileNotFoundError(f"Perfil {name!r} não encontrado.")
        self.delete_profile_by_id(profile.id)
        return profile

    def delete_profile_by_id(self, profile_id: int) -> None:
        with self._conn:
            cursor = self._conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
            if cursor.rowcount == 0:
                raise ProfileNotFoundError(f"Perfil id={profile_id} não encontrado.")

    def update_profile_options(
        self,
        profile_id: int,
        *,
        ignore_links: bool | None = None,
        drop_author: bool | None = None,
        only_own_messages: bool | None = None,
        ignore_bots: bool | None = None,
        confirm_before_forward: bool | None = None,
        forward_delay_seconds: float | None = None,
        max_flood_wait_seconds: int | None = None,
    ) -> ProfileRecord:
        existing = self.get_profile_by_id(profile_id)
        if existing is None:
            raise ProfileNotFoundError(f"Perfil id={profile_id} não encontrado.")

        updated = ProfileOptions(
            ignore_links=existing.options.ignore_links if ignore_links is None else ignore_links,
            drop_author=existing.options.drop_author if drop_author is None else drop_author,
            only_own_messages=(
                existing.options.only_own_messages
                if only_own_messages is None
                else only_own_messages
            ),
            ignore_bots=(
                existing.options.ignore_bots if ignore_bots is None else ignore_bots
            ),
            confirm_before_forward=(
                existing.options.confirm_before_forward
                if confirm_before_forward is None
                else confirm_before_forward
            ),
            forward_delay_seconds=(
                existing.options.forward_delay_seconds
                if forward_delay_seconds is None
                else forward_delay_seconds
            ),
            max_flood_wait_seconds=(
                existing.options.max_flood_wait_seconds
                if max_flood_wait_seconds is None
                else max_flood_wait_seconds
            ),
        )
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                UPDATE profiles
                SET ignore_links = ?, drop_author = ?, only_own_messages = ?,
                    ignore_bots = ?, confirm_before_forward = ?,
                    forward_delay_seconds = ?, max_flood_wait_seconds = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    1 if updated.ignore_links else 0,
                    1 if updated.drop_author else 0,
                    1 if updated.only_own_messages else 0,
                    1 if updated.ignore_bots else 0,
                    1 if updated.confirm_before_forward else 0,
                    updated.forward_delay_seconds,
                    updated.max_flood_wait_seconds,
                    now,
                    profile_id,
                ),
            )
        refreshed = self.get_profile_by_id(profile_id)
        assert refreshed is not None
        return refreshed

    def get_profile_by_id(self, profile_id: int) -> ProfileRecord | None:
        row = self._conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if row is None:
            return None
        return self._hydrate_profile(row)

    def get_profile_by_name(self, name: str) -> ProfileRecord | None:
        row = self._conn.execute(
            "SELECT * FROM profiles WHERE name = ? COLLATE NOCASE",
            (name.strip(),),
        ).fetchone()
        if row is None:
            return None
        return self._hydrate_profile(row)

    def list_profiles(self) -> tuple[ProfileRecord, ...]:
        rows = self._conn.execute(
            "SELECT * FROM profiles ORDER BY name COLLATE NOCASE ASC"
        ).fetchall()
        return tuple(self._hydrate_profile(row) for row in rows)

    def _hydrate_profile(self, row: sqlite3.Row) -> ProfileRecord:
        profile_id = int(row["id"])
        target_rows = self._conn.execute(
            "SELECT * FROM profile_targets WHERE profile_id = ? ORDER BY id ASC",
            (profile_id,),
        ).fetchall()
        targets = tuple(
            TargetRecord(
                id=int(t["id"]),
                profile_id=profile_id,
                peer_id=int(t["peer_id"]),
                raw_spec=str(t["raw_spec"]),
                title=str(t["title"]),
                kind=str(t["kind"]),
                is_public=bool(t["is_public"]),
                username=str(t["username"]) if t["username"] else None,
            )
            for t in target_rows
        )
        return ProfileRecord(
            id=profile_id,
            name=str(row["name"]),
            options=ProfileOptions(
                ignore_links=bool(row["ignore_links"]),
                drop_author=bool(row["drop_author"]),
                only_own_messages=bool(row["only_own_messages"]),
                ignore_bots=bool(row["ignore_bots"]),
                confirm_before_forward=bool(row["confirm_before_forward"]),
                forward_delay_seconds=float(row["forward_delay_seconds"]),
                max_flood_wait_seconds=int(row["max_flood_wait_seconds"]),
            ),
            targets=targets,
        )

    # ------------------------------------------------------------------
    # Profile targets management
    # ------------------------------------------------------------------

    def add_target(
        self,
        profile_id: int,
        *,
        peer_id: int,
        raw_spec: str,
        title: str,
        kind: str,
        is_public: bool,
        username: str | None = None,
    ) -> tuple[TargetRecord, bool]:
        """Add or update a destination inside a profile. Returns `(record, created)`."""
        if self.get_profile_by_id(profile_id) is None:
            raise ProfileNotFoundError(f"Perfil id={profile_id} não encontrado.")
        source = self.get_source_chat()
        if source is not None and source.peer_id == peer_id:
            raise StorageError(
                f"Não é permitido adicionar o grupo remetente {source.title!r} ({peer_id}) "
                "como destinatário (risco de loop infinito)."
            )

        existing = self._conn.execute(
            "SELECT id FROM profile_targets WHERE profile_id = ? AND peer_id = ?",
            (profile_id, peer_id),
        ).fetchone()
        now = _utc_now()
        with self._conn:
            if existing is not None:
                self._conn.execute(
                    """
                    UPDATE profile_targets
                    SET raw_spec = ?, title = ?, kind = ?, is_public = ?, username = ?
                    WHERE id = ?
                    """,
                    (raw_spec, title, kind, 1 if is_public else 0, username, int(existing["id"])),
                )
                target_id = int(existing["id"])
                created = False
            else:
                cursor = self._conn.execute(
                    """
                    INSERT INTO profile_targets (
                        profile_id, peer_id, raw_spec, title, kind, is_public, username, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        profile_id,
                        peer_id,
                        raw_spec,
                        title,
                        kind,
                        1 if is_public else 0,
                        username,
                        now,
                    ),
                )
                target_id = int(cursor.lastrowid or 0)
                created = True

        return (
            TargetRecord(
                id=target_id,
                profile_id=profile_id,
                peer_id=peer_id,
                raw_spec=raw_spec,
                title=title,
                kind=kind,
                is_public=is_public,
                username=username,
            ),
            created,
        )

    def remove_target_by_peer_id(self, profile_id: int, peer_id: int) -> bool:
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM profile_targets WHERE profile_id = ? AND peer_id = ?",
                (profile_id, peer_id),
            )
            return cursor.rowcount > 0

    def remove_target_by_id(self, profile_id: int, target_id: int) -> bool:
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM profile_targets WHERE profile_id = ? AND id = ?",
                (profile_id, target_id),
            )
            return cursor.rowcount > 0

    def find_target_in_profile(
        self,
        profile_id: int,
        query: str,
    ) -> TargetRecord | None:
        """Find a target inside a profile by ID, `@username`, `t.me/...`, `raw_spec`, or `me`."""
        profile = self.get_profile_by_id(profile_id)
        if profile is None:
            return None
        cleaned = query.strip()
        if not cleaned:
            return None
        lowered = cleaned.lower()

        is_me_query = lowered in {"me", "self"}
        numeric_value: int | None = int(cleaned) if _INT_STR_RE.match(cleaned) else None
        normalized_handle = cleaned.lstrip("@").lower()

        try:
            spec = parse_peer_spec(cleaned)
        except ConfigError:
            spec = None
        if spec is not None:
            if spec.kind is PeerSpecKind.ME:
                is_me_query = True
            elif spec.kind is PeerSpecKind.PEER_ID and spec.peer_id is not None:
                numeric_value = spec.peer_id
            elif spec.kind is PeerSpecKind.USERNAME and spec.username is not None:
                normalized_handle = spec.username.lower()

        if is_me_query:
            for target in profile.targets:
                if target.kind == "Mensagens Salvas" or target.raw_spec.lower() in {"me", "self"}:
                    return target

        raw_abs = _strip_marked_prefix(numeric_value) if numeric_value is not None else None

        for target in profile.targets:
            if numeric_value is not None and target.peer_id == numeric_value:
                return target
            if target.username and target.username.lower() == normalized_handle:
                return target
            if target.raw_spec.strip().lower() == lowered:
                return target
        if raw_abs is not None:
            for target in profile.targets:
                if _strip_marked_prefix(target.peer_id) == raw_abs:
                    return target
        return None


_INT_STR_RE = re.compile(r"^-?\d+$")


def _strip_marked_prefix(peer_id: int) -> int:
    if peer_id > 0:
        return peer_id
    if peer_id <= -1_000_000_000_000:
        return abs(peer_id) - 1_000_000_000_000
    return abs(peer_id)
