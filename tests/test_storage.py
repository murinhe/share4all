"""Unit tests for the SQLite ShareStore (profiles, per-profile options, targets, and state)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from share4all.storage import (
    DuplicateProfileError,
    ProfileNotFoundError,
    ProfileOptions,
    ShareStore,
    StorageError,
    validate_profile_name,
)


class TestProfileValidationAndOptions:
    @pytest.mark.parametrize("name", ["amigos", "Tech_2026", "grupo-1.vip", "A"])
    def test_valid_profile_names(self, name: str) -> None:
        assert validate_profile_name(f"  {name}  ") == name

    @pytest.mark.parametrize("name", ["", "   ", "-bad", "com espaco", "a" * 33, "nome/ruim"])
    def test_invalid_profile_names_rejected(self, name: str) -> None:
        with pytest.raises(StorageError):
            validate_profile_name(name)

    def test_profile_options_bounds_enforced(self) -> None:
        with pytest.raises(StorageError):
            ProfileOptions(forward_delay_seconds=-0.1)
        with pytest.raises(StorageError):
            ProfileOptions(forward_delay_seconds=float("nan"))
        with pytest.raises(StorageError):
            ProfileOptions(max_flood_wait_seconds=4000)


class TestShareStore:
    def test_creates_hardened_file_database_and_persists_state(self, tmp_path: Path) -> None:
        db_path = tmp_path / "data" / "share4all.db"
        with ShareStore(db_path) as store:
            store.set_source_chat(-5000000001, "-5000000001", "Grupo Controle")
            p = store.create_profile("Amigos")
            store.add_target(
                p.id,
                peer_id=1001,
                raw_spec="1001",
                title="João",
                kind="Perfil",
                is_public=False,
            )

        assert db_path.exists()
        if os.name == "posix":
            assert (db_path.stat().st_mode & 0o777) == 0o600
            assert (db_path.parent.stat().st_mode & 0o777) == 0o700

        with ShareStore(db_path) as reopened:
            snap = reopened.snapshot()
            assert snap.source_chat is not None
            assert snap.source_chat.peer_id == -5000000001
            assert snap.active_profile is not None
            assert snap.active_profile.name == "Amigos"
            assert len(snap.active_profile.targets) == 1

    def test_profile_lifecycle_case_insensitive_and_cascade_delete(self) -> None:
        with ShareStore(":memory:") as store:
            p1 = store.create_profile("Tech")
            p2 = store.create_profile("Familia")

            # First created profile is auto-activated.
            assert store.get_active_profile_id() == p1.id

            with pytest.raises(DuplicateProfileError):
                store.create_profile("tech")

            store.add_target(
                p1.id,
                peer_id=-1002000000001,
                raw_spec="-1002000000001",
                title="Dev Group",
                kind="Supergrupo",
                is_public=True,
                username="dev_group",
            )
            # Same destination is allowed in another profile.
            _, created_p2 = store.add_target(
                p2.id,
                peer_id=-1002000000001,
                raw_spec="-1002000000001",
                title="Dev Group",
                kind="Supergrupo",
                is_public=True,
                username="dev_group",
            )
            assert created_p2 is True

            # Deleting active profile clears active_profile_id and cascades its targets only.
            store.delete_profile_by_name("TECH")
            assert store.get_active_profile_id() is None
            reloaded_p2 = store.get_profile_by_id(p2.id)
            assert reloaded_p2 is not None
            assert len(reloaded_p2.targets) == 1

            with pytest.raises(ProfileNotFoundError):
                store.delete_profile_by_name("inexistente")

    def test_per_profile_options_independent_and_updatable(self) -> None:
        with ShareStore(":memory:") as store:
            p1 = store.create_profile("Padrao")
            p2 = store.create_profile("SemLinks")

            updated = store.update_profile_options(
                p2.id,
                ignore_links=True,
                drop_author=False,
                only_own_messages=True,
                ignore_bots=True,
                confirm_before_forward=True,
                forward_delay_seconds=2.5,
                max_flood_wait_seconds=120,
            )
            assert updated.options == ProfileOptions(
                ignore_links=True,
                drop_author=False,
                only_own_messages=True,
                ignore_bots=True,
                confirm_before_forward=True,
                forward_delay_seconds=2.5,
                max_flood_wait_seconds=120,
            )
            # p1 retains its own default options untouched.
            p1_after = store.get_profile_by_id(p1.id)
            assert p1_after is not None
            assert p1_after.options == ProfileOptions()

    def test_loop_prevention_and_target_lookup_variants(self) -> None:
        with ShareStore(":memory:") as store:
            p = store.create_profile("Geral")
            store.add_target(
                p.id,
                peer_id=-5000000001,
                raw_spec="-5000000001",
                title="Origem Futura",
                kind="Grupo",
                is_public=False,
            )
            store.add_target(
                p.id,
                peer_id=-1002000000009,
                raw_spec="-1002000000009",
                title="Supergrupo",
                kind="Supergrupo",
                is_public=True,
                username="sg_test",
            )

            # Setting source chat strips it from any existing target lists.
            store.set_source_chat(-5000000001, "-5000000001", "Origem Futura")
            reloaded = store.get_profile_by_id(p.id)
            assert reloaded is not None
            assert [t.peer_id for t in reloaded.targets] == [-1002000000009]

            # Adding source chat back as target is rejected.
            with pytest.raises(StorageError, match="loop infinito"):
                store.add_target(
                    p.id,
                    peer_id=-5000000001,
                    raw_spec="-5000000001",
                    title="Origem Futura",
                    kind="Grupo",
                    is_public=False,
                )

            # Lookup supports exact ID, unmarked ID, and @username.
            assert store.find_target_in_profile(p.id, "-1002000000009") is not None
            assert store.find_target_in_profile(p.id, "2000000009") is not None
            assert store.find_target_in_profile(p.id, "@SG_TEST") is not None

            # Lookup also supports `me` / `self` for Saved Messages targets.
            store.add_target(
                p.id,
                peer_id=777,
                raw_spec="me",
                title="Eu",
                kind="Mensagens Salvas",
                is_public=False,
            )
            saved = store.find_target_in_profile(p.id, "me")
            assert saved is not None and saved.peer_id == 777
            assert store.find_target_in_profile(p.id, "SELF") == saved

            # Selecting an active profile automatically unpauses.
            store.set_paused(True)
            assert store.is_paused() is True
            store.set_active_profile_by_name("geral")
            assert store.is_paused() is False

    def test_migrates_v1_database_adding_ignore_bots_and_confirm_before_forward(
        self,
        tmp_path: Path,
    ) -> None:
        db_path = tmp_path / "legacy_v1.db"
        conn = sqlite3.connect(str(db_path))
        with conn:
            conn.executescript(
                """
                CREATE TABLE profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    only_links INTEGER NOT NULL DEFAULT 1,
                    drop_author INTEGER NOT NULL DEFAULT 1,
                    only_own_messages INTEGER NOT NULL DEFAULT 0,
                    forward_delay_seconds REAL NOT NULL DEFAULT 0.5,
                    max_flood_wait_seconds INTEGER NOT NULL DEFAULT 60,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE app_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    source_chat_id INTEGER,
                    source_chat_raw TEXT,
                    source_chat_title TEXT,
                    active_profile_id INTEGER,
                    paused INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE profile_targets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL,
                    peer_id INTEGER NOT NULL,
                    raw_spec TEXT NOT NULL,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    is_public INTEGER NOT NULL DEFAULT 0,
                    username TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(profile_id, peer_id)
                );
                INSERT INTO profiles (id, name, created_at, updated_at)
                VALUES (1, 'Legado', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
                INSERT INTO app_state (id, active_profile_id, paused, updated_at)
                VALUES (1, 1, 0, '2026-01-01T00:00:00+00:00');
                PRAGMA user_version = 1;
                """
            )
        conn.close()

        with ShareStore(db_path) as store:
            profile = store.get_profile_by_name("Legado")
            assert profile is not None
            assert profile.options.ignore_links is False
            assert profile.options.ignore_bots is False
            assert profile.options.confirm_before_forward is False

            updated = store.update_profile_options(
                profile.id,
                ignore_links=True,
                ignore_bots=True,
                confirm_before_forward=True,
            )
            assert updated.options.ignore_links is True
            assert updated.options.ignore_bots is True
            assert updated.options.confirm_before_forward is True

    def test_migrates_v3_database_preserving_only_media_as_ignore_links(
        self,
        tmp_path: Path,
    ) -> None:
        db_path = tmp_path / "legacy_v3.db"
        conn = sqlite3.connect(str(db_path))
        with conn:
            conn.executescript(
                """
                CREATE TABLE profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    only_links INTEGER NOT NULL DEFAULT 1,
                    only_media INTEGER NOT NULL DEFAULT 0,
                    drop_author INTEGER NOT NULL DEFAULT 1,
                    only_own_messages INTEGER NOT NULL DEFAULT 0,
                    ignore_bots INTEGER NOT NULL DEFAULT 0,
                    confirm_before_forward INTEGER NOT NULL DEFAULT 0,
                    forward_delay_seconds REAL NOT NULL DEFAULT 0.5,
                    max_flood_wait_seconds INTEGER NOT NULL DEFAULT 60,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE app_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    source_chat_id INTEGER,
                    source_chat_raw TEXT,
                    source_chat_title TEXT,
                    active_profile_id INTEGER,
                    paused INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE profile_targets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL,
                    peer_id INTEGER NOT NULL,
                    raw_spec TEXT NOT NULL,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    is_public INTEGER NOT NULL DEFAULT 0,
                    username TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(profile_id, peer_id)
                );
                INSERT INTO profiles (id, name, only_links, only_media, created_at, updated_at)
                VALUES
                    (1, 'ComMidia', 0, 1, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'),
                    (2, 'Normal', 1, 0, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
                INSERT INTO app_state (id, active_profile_id, paused, updated_at)
                VALUES (1, 1, 0, '2026-01-01T00:00:00+00:00');
                PRAGMA user_version = 3;
                """
            )
        conn.close()

        with ShareStore(db_path) as store:
            migrated_media = store.get_profile_by_name("ComMidia")
            migrated_normal = store.get_profile_by_name("Normal")
            assert migrated_media is not None
            assert migrated_normal is not None
            assert migrated_media.options.ignore_links is True
            assert migrated_normal.options.ignore_links is False

            # Creating a new profile on a migrated DB must succeed cleanly.
            created = store.create_profile("Novo", ProfileOptions(ignore_links=True))
            assert created.options.ignore_links is True

    def test_find_target_supports_tme_urls_raw_spec_and_atomic_toggle_paused(self) -> None:
        with ShareStore(":memory:") as store:
            profile = store.create_profile("Tech")
            store.add_target(
                profile.id,
                peer_id=-1002000000009,
                raw_spec="https://t.me/+SecretInvite99",
                title="Grupo Privado",
                kind="Supergrupo",
                is_public=True,
                username="sg_test",
            )

            assert store.find_target_in_profile(profile.id, "https://t.me/SG_TEST") is not None
            assert (
                store.find_target_in_profile(profile.id, "https://t.me/c/2000000009/42") is not None
            )
            assert (
                store.find_target_in_profile(profile.id, "https://t.me/+SecretInvite99") is not None
            )

            assert store.is_paused() is False
            assert store.toggle_paused() is True
            assert store.is_paused() is True
            assert store.toggle_paused() is False
            assert store.is_paused() is False
