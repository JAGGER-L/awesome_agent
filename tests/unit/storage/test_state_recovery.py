from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from awesome_agent.paths import AwesomePaths
from awesome_agent.storage.compatibility import (
    StateCompatibility,
    inspect_application_state,
)
from awesome_agent.storage.database import initialize_application_database
from awesome_agent.storage.health import sqlite_database_health
from awesome_agent.storage.state_lease import StateLease, StateLeaseMode
from awesome_agent.storage.state_recovery import StateResetError, reset_local_state


def _inventory(root: Path) -> tuple[tuple[str, bytes], ...]:
    if not root.exists():
        return ()
    return tuple(
        (item.relative_to(root).as_posix(), item.read_bytes())
        for item in sorted(root.rglob("*"))
        if item.is_file() and item.name != ".state.lock"
    )


def _build_home(tmp_path: Path) -> AwesomePaths:
    paths = AwesomePaths.from_home(tmp_path / "home")
    paths.state_dir.mkdir(parents=True)
    with closing(sqlite3.connect(paths.application_db)) as connection:
        connection.execute("CREATE TABLE legacy_state (value TEXT NOT NULL)")
        connection.execute("INSERT INTO legacy_state VALUES ('old')")
        connection.execute("PRAGMA user_version = 6")
        connection.commit()
    paths.application_db.with_name("application.db-wal").write_bytes(b"app wal")
    paths.application_db.with_name("application.db-shm").write_bytes(b"app shm")
    paths.checkpoint_db.write_bytes(b"checkpoint")
    paths.checkpoint_db.with_name("checkpoints.db-wal").write_bytes(b"checkpoint wal")
    paths.change_journal_dir.mkdir()
    (paths.change_journal_dir / "blob").write_bytes(b"change")

    paths.config_file.write_bytes(b"model: deepseek\n")
    paths.env_file.write_bytes(b"DEEPSEEK_API_KEY=secret\n")
    paths.skills_dir.mkdir()
    (paths.skills_dir / "custom.md").write_bytes(b"skill")
    paths.memory_dir.mkdir()
    (paths.memory_dir / "MEMORY.md").write_bytes(b"memory")
    paths.workspaces_dir.mkdir()
    (paths.workspaces_dir / "workspace-memory.md").write_bytes(b"workspace")
    paths.ui_file.write_bytes(b'{"theme":"aurora"}')
    return paths


def test_reset_replaces_only_owned_state_and_creates_schema_eight(
    tmp_path: Path,
) -> None:
    paths = _build_home(tmp_path)
    lease = StateLease.acquire(paths.home, StateLeaseMode.EXCLUSIVE)
    preserved = {
        path: path.read_bytes()
        for path in (
            paths.config_file,
            paths.env_file,
            paths.skills_dir / "custom.md",
            paths.memory_dir / "MEMORY.md",
            paths.workspaces_dir / "workspace-memory.md",
            paths.ui_file,
        )
    }
    try:
        reset_local_state(lease)
    finally:
        lease.close()

    preflight = inspect_application_state(paths.application_db)
    assert preflight.compatibility is StateCompatibility.CURRENT
    assert preflight.found_schema == 8
    assert not paths.checkpoint_db.exists()
    assert not paths.change_journal_dir.exists()
    assert not list(paths.home.glob(".state-reset-*"))
    for path, content in preserved.items():
        assert path.read_bytes() == content


def test_reset_changes_only_the_exclusive_lease_home(tmp_path: Path) -> None:
    paths = _build_home(tmp_path / "selected")
    other = _build_home(tmp_path / "other")
    other_before = _inventory(other.home)
    lease = StateLease.acquire(paths.home, StateLeaseMode.EXCLUSIVE)
    try:
        reset_local_state(lease)
    finally:
        lease.close()

    preflight = inspect_application_state(paths.application_db)
    assert preflight.compatibility is StateCompatibility.CURRENT
    assert preflight.found_schema == 8
    assert _inventory(other.home) == other_before


def test_reset_requires_matching_exclusive_lease_without_mutation(
    tmp_path: Path,
) -> None:
    paths = _build_home(tmp_path)
    shared = StateLease.acquire(paths.home, StateLeaseMode.SHARED)
    before = _inventory(paths.home)
    try:
        with pytest.raises(StateResetError) as raised:
            reset_local_state(shared)
    finally:
        shared.close()

    assert raised.value.code == "exclusive_lease_required"
    assert _inventory(paths.home) == before


def test_reset_with_open_database_handle_obeys_platform_contract(
    tmp_path: Path,
) -> None:
    paths = _build_home(tmp_path)
    lease = StateLease.acquire(paths.home, StateLeaseMode.EXCLUSIVE)
    before = _inventory(paths.home)
    old_identity = os.stat(paths.application_db)
    connection = sqlite3.connect(paths.application_db)
    try:
        if os.name == "nt":
            with pytest.raises(StateResetError) as raised:
                reset_local_state(lease)

            assert raised.value.code == "state_replacement_failed"
            assert _inventory(paths.home) == before
            return

        reset_local_state(lease)
        new_identity = os.stat(paths.application_db)
        old_values = connection.execute("SELECT value FROM legacy_state").fetchall()
        with closing(sqlite3.connect(paths.application_db)) as fresh_connection:
            fresh_tables = {
                row[0]
                for row in fresh_connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }

        assert (new_identity.st_dev, new_identity.st_ino) != (
            old_identity.st_dev,
            old_identity.st_ino,
        )
        assert old_values == [("old",)]
        assert "legacy_state" not in fresh_tables
        assert (
            inspect_application_state(paths.application_db).compatibility
            is StateCompatibility.CURRENT
        )
        assert not list(paths.home.glob(".state-reset-*"))
    finally:
        connection.close()
        lease.close()


def test_reset_restores_original_state_when_fresh_initialization_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _build_home(tmp_path)
    lease = StateLease.acquire(paths.home, StateLeaseMode.EXCLUSIVE)
    before = _inventory(paths.home)

    def fail(_: Path) -> None:
        raise RuntimeError("injected initialization failure")

    monkeypatch.setattr(
        "awesome_agent.storage.state_recovery.initialize_application_database",
        fail,
    )
    try:
        with pytest.raises(StateResetError) as raised:
            reset_local_state(lease)
    finally:
        lease.close()

    assert raised.value.code == "fresh_state_initialization_failed"
    assert _inventory(paths.home) == before
    assert not list(paths.home.glob(".state-reset-*"))


@pytest.mark.parametrize(
    "fault", ["missing", "wrong_version", "incomplete", "nonempty"]
)
def test_reset_requires_a_readable_healthy_replacement_before_retiring_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    paths = _build_home(tmp_path)
    lease = StateLease.acquire(paths.home, StateLeaseMode.EXCLUSIVE)
    before = _inventory(paths.home)

    def initialize(path: Path) -> None:
        if fault == "missing":
            return
        if fault == "wrong_version":
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("PRAGMA user_version = 7")
            return
        initialize_application_database(path)
        # These databases are readable and stamped with the right version.
        # Neither is a valid empty replacement for the old state.
        with closing(sqlite3.connect(path)) as connection:
            if fault == "incomplete":
                connection.execute("DROP TABLE mcp_enablements")
            else:
                connection.execute(
                    "INSERT INTO trusted_workspaces VALUES ('sample', 'sample', 'now')"
                )
            connection.commit()
        assert (
            inspect_application_state(path).compatibility is StateCompatibility.CURRENT
        )
        assert sqlite_database_health(path) is True

    monkeypatch.setattr(
        "awesome_agent.storage.state_recovery.initialize_application_database",
        initialize,
    )
    try:
        with pytest.raises(StateResetError) as raised:
            reset_local_state(lease)
    finally:
        lease.close()

    assert raised.value.code == "fresh_state_initialization_failed"
    assert isinstance(raised.value.__cause__, StateResetError)
    assert raised.value.__cause__.code == "fresh_state_validation_failed"
    assert _inventory(paths.home) == before
    assert not list(paths.home.glob(".state-reset-*"))


def test_reset_keeps_both_directories_when_original_slot_is_reoccupied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _build_home(tmp_path)
    lease = StateLease.acquire(paths.home, StateLeaseMode.EXCLUSIVE)
    before = _inventory(paths.state_dir)
    rename = os.rename

    def reoccupy(source: Path, destination: Path) -> None:
        rename(source, destination)
        if source == paths.state_dir:
            paths.state_dir.mkdir()
            (paths.state_dir / "marker").write_bytes(b"unrelated")

    try:
        with monkeypatch.context() as patch:
            patch.setattr("awesome_agent.storage.state_recovery.os.rename", reoccupy)
            with pytest.raises(StateResetError) as raised:
                reset_local_state(lease)
    finally:
        lease.close()

    assert raised.value.code == "state_rollback_failed"
    assert _inventory(paths.state_dir) == (("marker", b"unrelated"),)
    (staged,) = paths.home.glob(".state-reset-*")
    assert _inventory(staged) == before


@pytest.mark.parametrize("partial", [False, True])
def test_cleanup_failure_never_restores_retired_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    paths = _build_home(tmp_path)
    lease = StateLease.acquire(paths.home, StateLeaseMode.EXCLUSIVE)
    retired: list[Path] = []

    def fail_cleanup(path: Path) -> None:
        assert path.parent == paths.home and path.name.startswith(".state-reset-")
        retired.append(path)
        if partial:
            (path / "checkpoints.db").unlink()
        raise PermissionError("injected cleanup failure")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(
                "awesome_agent.storage.state_recovery.shutil.rmtree", fail_cleanup
            )
            reset_local_state(lease)
    finally:
        lease.close()
    assert len(retired) == 1
    assert (retired[0] / "application.db").exists()
    assert (retired[0] / "checkpoints.db").exists() is not partial
    for _ in range(2):
        assert (
            inspect_application_state(paths.application_db).compatibility
            is StateCompatibility.CURRENT
        )
        assert not paths.checkpoint_db.exists()
        assert not paths.change_journal_dir.exists()


def test_reset_rejects_symlinked_state_boundary(tmp_path: Path) -> None:
    paths = AwesomePaths.from_home(tmp_path / "home")
    target = tmp_path / "outside"
    target.mkdir()
    paths.home.mkdir()
    try:
        paths.state_dir.symlink_to(target, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"directory symlinks are unavailable: {error}")
    lease = StateLease.acquire(paths.home, StateLeaseMode.EXCLUSIVE)
    try:
        with pytest.raises(StateResetError) as raised:
            reset_local_state(lease)
    finally:
        lease.close()

    assert raised.value.code == "invalid_state_boundary"
    assert not (target / "application.db").exists()
