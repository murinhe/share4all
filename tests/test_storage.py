"""Unit tests for the SQLite ShareStore (profiles, per-profile options, targets, and state)."""

from __future__ import annotations

import os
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
            p1 = store.create_profile("ComLinks")
            p2 = store.create_profile("Tudo")

            updated = store.update_profile_options(
                p2.id,
                only_links=False,
                drop_author=False,
                only_own_messages=True,
                forward_delay_seconds=2.5,
                max_flood_wait_seconds=120,
            )
            assert updated.options == ProfileOptions(
                only_links=False,
                drop_author=False,
                only_own_messages=True,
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

            # Selecting an active profile automatically unpauses.
            store.set_paused(True)
            assert store.is_paused() is True
            store.set_active_profile_by_name("geral")
            assert store.is_paused() is False
