from __future__ import annotations

import os
import shutil
import stat
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from capabilities import CAPABILITIES

from filelock import SoftFileLockProtocolError, SoftReadWriteLock, Timeout
from filelock._soft._read_write import _storage as storage_mod
from filelock._soft._read_write._storage import OsFiles, is_generation_name
from tests.capability_marks import (
    NEEDS_FILE_MODE,
    NEEDS_FOREIGN_STICKY_TMP,
    NEEDS_USER_NAMESPACES,
)

from .lock_helpers import generations, holders, make_lock, read_state

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from pytest_mock import MockerFixture

pytestmark: Final[list[pytest.MarkDecorator]] = [
    pytest.mark.requires_hard_links,
    pytest.mark.usefixtures("clear_singletons"),
]


@pytest.mark.skipif(not CAPABILITIES["symlink"], reason="staging the protocol directory as a symlink")
def test_symlinked_protocol_directory_is_refused(
    lock_file: str, tmp_path: Path, lock: SoftReadWriteLock
) -> None:  # pragma: needs symlink
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir()
    Path(f"{lock_file}.rw").symlink_to(victim_dir)
    with pytest.raises(RuntimeError, match="not a directory or is a symlink"):
        lock.acquire_read(timeout=0.5)
    assert list(victim_dir.iterdir()) == []


@pytest.mark.skipif(
    not (CAPABILITIES["symlink"] and CAPABILITIES["link-dir-fd"]),
    reason="swapping in a symlinked directory is refused only where records are reached through descriptors",
)
@pytest.mark.parametrize("swapped", ["gen", "holders"])
def test_protocol_tree_swapped_after_an_acquire_is_refused(  # pragma: needs link-dir-fd
    lock_file: str, tmp_path: Path, lock: SoftReadWriteLock, swapped: str
) -> None:
    with lock.write_lock(timeout=2):
        pass
    (root := Path(f"{lock_file}.rw")).rename(tmp_path / "aside")
    for name in ("gen", "holders"):
        (root / name).mkdir(parents=True)
    (root / swapped).rmdir()
    (root / swapped).symlink_to(target := tmp_path / "target", target_is_directory=True)
    target.mkdir()

    with pytest.raises(RuntimeError, match="is not a directory or is a symlink"):
        lock.acquire_write(timeout=0.5)
    assert list(target.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows reaches records by name, through junctions")
@pytest.mark.parametrize("swapped", ["gen", "holders"])
def test_protocol_tree_with_a_junction_is_refused_before_first_acquire(  # pragma: win32 cover
    lock_file: str, tmp_path: Path, lock: SoftReadWriteLock, create_junction: Callable[[Path, Path], None], swapped: str
) -> None:
    _junction_the_tree(Path(f"{lock_file}.rw"), swapped, target := tmp_path / "target", create_junction)

    with pytest.raises(RuntimeError, match="is not a directory or is a symlink"):
        lock.acquire_write(timeout=0.5)
    assert list(target.iterdir()) == []


def _junction_the_tree(  # pragma: win32 cover
    root: Path, swapped: str, target: Path, create_junction: Callable[[Path, Path], None]
) -> None:
    for name in {"gen", "holders"} - {swapped}:
        (root / name).mkdir(parents=True)
    target.mkdir()
    create_junction(root / swapped, target)


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows reaches records by name, through junctions")
@pytest.mark.parametrize("swapped", ["gen", "holders"])
def test_protocol_tree_with_a_junction_is_refused_after_first_acquire(  # pragma: win32 cover
    lock_file: str, tmp_path: Path, create_junction: Callable[[Path, Path], None], swapped: str
) -> None:
    with closing(SoftReadWriteLock(lock_file, is_singleton=False)) as lock:
        with lock.write_lock(timeout=2):
            pass
        root = Path(f"{lock_file}.rw")
        root.rename(tmp_path / "aside")
        _junction_the_tree(root, swapped, target := tmp_path / "target", create_junction)

        with pytest.raises(RuntimeError, match="is not a directory or is a symlink"):
            lock.acquire_write(timeout=0.5)
        assert list(target.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows reaches records by name")
def test_protocol_tree_stays_in_place_while_a_record_is_written(  # pragma: win32 cover
    lock_file: str, tmp_path: Path, lock: SoftReadWriteLock, mocker: MockerFixture
) -> None:
    real_write = storage_mod.write_all
    refused: list[bool] = []

    def try_to_move_the_tree_aside(fd: int, data: bytes) -> None:
        try:
            Path(f"{lock_file}.rw").rename(tmp_path / "aside")
        except PermissionError:
            refused.append(True)
        real_write(fd, data)

    mocker.patch.object(
        storage_mod,
        "write_all",
        new=mocker.create_autospec(storage_mod.write_all, side_effect=try_to_move_the_tree_aside),
    )
    with lock.write_lock(timeout=2):
        pass

    assert (bool(refused), (tmp_path / "aside").exists()) == (True, False)


@NEEDS_USER_NAMESPACES  # pragma: win32 no cover  # pragma: darwin no cover
@pytest.mark.skipif(not CAPABILITIES["link-dir-fd"], reason="checking the mount ID needs descriptor-based storage")
def test_write_lock_with_mapped_overflow_uid(sticky_dir_with_mapped_owner: Path) -> None:
    path = sticky_dir_with_mapped_owner / "marker"
    with (
        closing(SoftReadWriteLock(path, is_singleton=False)) as lock,
        lock.write_lock(timeout=1),
        closing(SoftReadWriteLock(path, is_singleton=False)) as peer,
        pytest.raises(Timeout),
    ):
        peer.acquire_write(timeout=0)


@NEEDS_FOREIGN_STICKY_TMP
@pytest.mark.usefixtures("directories_of_another_account")
def test_protocol_directory_of_another_account_is_refused(  # pragma: needs foreign-sticky-tmp
    lock_path_in_shared_tmp: Path,
) -> None:
    (root := Path(f"{lock_path_in_shared_tmp}.rw")).mkdir()
    lock = SoftReadWriteLock(lock_path_in_shared_tmp, is_singleton=False)
    try:
        with pytest.raises(RuntimeError, match="not to this process's account"):
            lock.acquire_write(timeout=0)
    finally:
        lock.close()
    assert list(root.iterdir()) == []


@NEEDS_FOREIGN_STICKY_TMP
@NEEDS_USER_NAMESPACES  # pragma: darwin no cover
@pytest.mark.usefixtures("uid_shared_with_unmapped_accounts")
def test_protocol_directory_with_an_unmapped_owner_is_refused(  # pragma: needs foreign-sticky-tmp
    lock_path_in_shared_tmp: Path,
) -> None:
    (root := Path(f"{lock_path_in_shared_tmp}.rw")).mkdir()
    lock = SoftReadWriteLock(lock_path_in_shared_tmp, is_singleton=False)
    try:
        with pytest.raises(RuntimeError, match="not to this process's account"):
            lock.acquire_write(timeout=0)
    finally:
        lock.close()
    assert list(root.iterdir()) == []


@NEEDS_FOREIGN_STICKY_TMP
def test_live_lock_refuses_a_tree_another_account_planted_after_a_recovery(  # pragma: needs foreign-sticky-tmp
    lock_path_in_shared_tmp: Path, mocker: MockerFixture
) -> None:
    lock = SoftReadWriteLock(lock_path_in_shared_tmp, is_singleton=False)
    try:
        with lock.write_lock(timeout=2):
            pass
        (root := Path(f"{lock_path_in_shared_tmp}.rw")).rename(aside := Path(f"{lock_path_in_shared_tmp}.rw.aside"))
        try:
            for name in ("gen", "holders"):
                (root / name).mkdir(parents=True)
            assert sys.platform != "win32"  # the capability is absent there; narrows os.geteuid for the type checker
            mocker.patch("filelock._filesystem._files.os.geteuid", autospec=True, return_value=os.geteuid() + 1)
            with pytest.raises(RuntimeError, match="not to this process's account"):
                lock.acquire_write(timeout=0.5)
            assert list((root / "holders").iterdir()) == []
        finally:
            shutil.rmtree(aside, ignore_errors=True)
    finally:
        lock.close()


@pytest.mark.usefixtures("directory_access")
def test_protocol_path_as_regular_file_is_refused(lock_file: str, lock: SoftReadWriteLock) -> None:
    Path(f"{lock_file}.rw").write_bytes(b"x")
    with pytest.raises(RuntimeError, match="not a directory or is a symlink"):
        lock.acquire_read(timeout=0.5)


@NEEDS_FILE_MODE
def test_records_are_owner_only(lock_file: str, lock: SoftReadWriteLock) -> None:  # pragma: needs file-mode
    with lock.write_lock(timeout=2):
        root = Path(f"{lock_file}.rw")
        for directory in (root, root / "gen", root / "holders"):
            assert stat.S_IMODE(directory.lstat().st_mode) == 0o700
        generation = root / "gen" / generations(lock_file)[-1]
        assert stat.S_IMODE(generation.lstat().st_mode) == 0o600
        (holder,) = holders(lock_file)
        assert stat.S_IMODE((root / "holders" / holder).lstat().st_mode) == 0o600


@pytest.mark.usefixtures("directory_access")
def test_directory_renamed_into_place_keeps_its_files(lock_file: str, lock: SoftReadWriteLock, tmp_path: Path) -> None:
    # Under a parent without the sticky bit, another account can rename a directory of this one to the protocol path.
    (generations := tmp_path / "victim" / "gen").mkdir(parents=True)
    for number in range(1, 101):
        (generations / f"{number:020d}").write_bytes(f"victim-data-{number}\n".encode())
    expected = _tree(tmp_path / "victim")
    (tmp_path / "victim").rename(root := Path(f"{lock_file}.rw"))
    with pytest.raises(SoftFileLockProtocolError, match="was not written by this lock"):
        lock.acquire_read(timeout=0.5)
    assert _tree(root) == expected


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None for path in root.rglob("*")
    }


def test_directory_renamed_into_place_after_a_reset_keeps_its_files(
    lock_file: str, lock: SoftReadWriteLock, tmp_path: Path
) -> None:
    with lock.read_lock(timeout=2):
        pass
    Path(f"{lock_file}.rw").rename(tmp_path / "removed")
    (generations := tmp_path / "victim" / "gen").mkdir(parents=True)
    (tmp_path / "victim" / "holders").mkdir()
    (generations / f"{1:020d}").write_bytes(b"victim-data\n")
    (tmp_path / "victim").rename(root := Path(f"{lock_file}.rw"))
    with pytest.raises(SoftFileLockProtocolError, match="was not written by this lock"):
        lock.acquire_read(timeout=0.5)
    assert _tree(root) == {"gen": None, f"gen/{1:020d}": b"victim-data\n", "holders": None}


@pytest.mark.skipif(not CAPABILITIES["link-dir-fd"], reason="only a directory descriptor pins gen/ in place")
@pytest.mark.parametrize(
    ("checks", "created", "refusal"),
    [
        pytest.param(1, set(), "was not written by this lock", id="directories"),
        pytest.param(2, {"holders"}, "was not written by this lock", id="holder"),
        pytest.param(3, {"holders", "gen/epoch"}, "malformed generation record", id="epoch"),
    ],
)
def test_directory_renamed_into_place_after_the_check_keeps_its_files(  # pragma: needs link-dir-fd
    lock_file: str,
    lock: SoftReadWriteLock,
    tmp_path: Path,
    mocker: MockerFixture,
    checks: int,
    created: set[str],
    refusal: str,
) -> None:
    for directory in ("gen", *created & {"holders"}):
        (tmp_path / "victim" / directory).mkdir(parents=True)
    generations = tmp_path / "victim" / "gen"
    for number in range(1, 101):
        (generations / f"{number:020d}").write_bytes(f"victim-data-{number}\n".encode())
    expected = _tree(tmp_path / "victim")
    (root := Path(f"{lock_file}.rw", "gen")).mkdir(parents=True)
    real_scandir, listed = os.scandir, []

    @contextmanager
    def swap_after_a_check(target: int) -> Generator[Iterator[os.DirEntry[str]]]:
        with real_scandir(target) as entries:
            yield entries
        listed.append(target)
        if len(listed) == checks:
            mocker.stop(listing)
            root.parent.rename(tmp_path / "aside")
            (tmp_path / "victim").rename(root.parent)

    listing = mocker.patch.object(storage_mod.os, "scandir", autospec=True, side_effect=swap_after_a_check)
    with pytest.raises(SoftFileLockProtocolError, match=refusal):
        lock.acquire_read(timeout=0.5)
    aside = _tree(tmp_path / "aside")
    assert (_tree(root.parent), {name for name in created if name in aside}) == (expected, created)


# A torn epoch of the lock's own log can equal the epoch of the directory renamed into place.
_EPOCHS: Final[tuple[tuple[str, dict[str, bytes], dict[str, bytes]], ...]] = (
    ("no-epoch", {}, {}),
    ("junk-epoch", {}, {"epoch": b"junk\n"}),
    ("both-empty", {"epoch": b""}, {"epoch": b""}),
    ("both-junk", {"epoch": b"junk\n"}, {"epoch": b"junk\n"}),
)


@pytest.mark.skipif(not CAPABILITIES["link-dir-fd"], reason="only a directory descriptor pins gen/ in place")
@pytest.mark.parametrize(
    ("mutation", "own", "victim", "refusal"),
    [
        # A skipped removal leaves the lock reading the other directory's records next.
        *(
            pytest.param(
                mutation,
                own,
                victim,
                "malformed generation record" if mutation == "unlink" and not own else "was not written by this lock",
                id=f"{mutation}-{name}",
            )
            for mutation in ("unlink", "create", "link")
            for name, own, victim in _EPOCHS
        ),
        # A torn epoch never reaches HEAD.
        *(
            pytest.param("write_head", own, victim, "was not written by this lock", id=f"write_head-{name}")
            for name, own, victim in _EPOCHS[:2]
        ),
    ],
)
def test_directory_renamed_into_place_before_a_log_update_keeps_its_files(  # pragma: needs link-dir-fd
    lock_file: str,
    lock: SoftReadWriteLock,
    tmp_path: Path,
    mocker: MockerFixture,
    mutation: str,
    own: dict[str, bytes],
    victim: dict[str, bytes],
    refusal: str,
) -> None:
    root = Path(f"{lock_file}.rw")
    (root / "gen").mkdir(parents=True)
    for name, data in own.items():
        (root / "gen" / name).write_bytes(data)
    for _ in range(40):
        with lock.write_lock(timeout=2):
            pass
    (generations := tmp_path / "victim" / "gen").mkdir(parents=True)
    (tmp_path / "victim" / "holders").mkdir()
    for number in range(1, 401):
        (generations / f"{number:020d}").write_bytes(f"victim-data-{number}\n".encode())
    for name, data in {"HEAD": b"victim-head\n", **victim}.items():
        (generations / name).write_bytes(data)
    expected = _tree(tmp_path / "victim")
    real = getattr(OsFiles, mutation)

    def swap_then_update(
        files: OsFiles, path: str, *args: str | bytes, **kwargs: str | bytes | bool | None
    ) -> bool | None:
        if (mutation != "unlink" or is_generation_name(Path(path).name)) and not (tmp_path / "aside").exists():
            root.rename(tmp_path / "aside")
            (tmp_path / "victim").rename(root)
        return real(files, path, *args, **kwargs)

    mocker.patch.object(OsFiles, mutation, autospec=True, side_effect=swap_then_update)
    # A skipped HEAD update still grants the lock, so the release meets the swapped tree.
    with pytest.raises(SoftFileLockProtocolError, match=refusal), lock.write_lock(timeout=0.5):
        pass
    assert (_tree(root), (tmp_path / "aside").is_dir()) == (expected, True)


@pytest.mark.skipif(not CAPABILITIES["link-dir-fd"], reason="only a directory descriptor pins gen/ in place")
def test_directory_swapped_in_around_the_epoch_read_gains_no_record(  # pragma: needs link-dir-fd
    lock_file: str, lock: SoftReadWriteLock, tmp_path: Path, mocker: MockerFixture
) -> None:
    (generations := tmp_path / "victim" / "gen").mkdir(parents=True)
    (tmp_path / "victim" / "holders").mkdir()
    for number in range(1000, 1100):
        (generations / f"{number:020d}").write_bytes(f"victim-data-{number}\n".encode())
    expected, root, aside = _tree(tmp_path / "victim"), Path(f"{lock_file}.rw"), tmp_path / "aside"
    create, read, link = OsFiles.create, OsFiles.read, OsFiles.link
    inside: list[bool] = []
    steps: list[str] = []

    def swap(step: str) -> None:
        steps.append(step)
        if inside:
            root.rename(tmp_path / "victim")
            aside.rename(root)
            inside.pop()
        else:
            root.rename(aside)
            (tmp_path / "victim").rename(root)
            inside.append(True)

    def swap_in_before_staging(
        files: OsFiles, path: str, data: bytes, *, epoch: bytes | None, durable: bool = False
    ) -> bool:
        if not steps:
            swap("staged")
        return create(files, path, data, epoch=epoch, durable=durable)

    def swap_back_before_reading_the_epoch(files: OsFiles, path: str) -> bytes | None:
        if steps == ["staged"] and Path(path).name == "epoch":
            swap("read")
        return read(files, path)

    def swap_in_before_linking(files: OsFiles, source: str, target: str, *, epoch: bytes | None) -> bool:
        swap("linked")
        return link(files, source, target, epoch=epoch)

    mocker.patch.object(OsFiles, "create", autospec=True, side_effect=swap_in_before_staging)
    mocker.patch.object(OsFiles, "read", autospec=True, side_effect=swap_back_before_reading_the_epoch)
    mocker.patch.object(OsFiles, "link", autospec=True, side_effect=swap_in_before_linking)
    with pytest.raises(SoftFileLockProtocolError, match="was not written by this lock"):
        lock.acquire_write(timeout=0.5)
    assert (steps, _tree(root)) == (["staged", "read", "linked"], expected)


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param({f"gen/{1:020d}": b"victim"}, id="record"),
        pytest.param({"gen/HEAD": b"victim\nvictim"}, id="head"),
        pytest.param({"gen/epoch": b"12", f"gen/{1:020d}": b"victim"}, id="malformed-epoch"),
        pytest.param({"gen/epoch": b"a" * 32, f"gen/{1:020d}": b"victim"}, id="epoch-without-trailing-newline"),
        pytest.param({"gen/epoch": b"a" * 32, "gen/HEAD": b"victim"}, id="head-with-epoch-without-trailing-newline"),
        pytest.param(
            {"gen/epoch": f"{'a' * 32}\n{'b' * 32}\n".encode(), f"gen/{1:020d}": b"victim"},
            id="epoch-with-trailing-data",
        ),
    ],
)
def test_tree_without_a_whole_epoch_refuses_a_record_it_did_not_write(
    lock_file: str, lock: SoftReadWriteLock, entries: dict[str, bytes]
) -> None:
    (root := Path(f"{lock_file}.rw", "gen")).mkdir(parents=True)
    root.with_name("holders").mkdir()
    for entry, data in entries.items():
        (root.parent / entry).write_bytes(data)
    with pytest.raises(SoftFileLockProtocolError, match="was not written by this lock"):
        lock.acquire_write(timeout=0.5)
    assert _tree(root.parent) == {"gen": None, "holders": None, **entries}


def test_stray_files_in_the_protocol_directories_are_ignored(lock_file: str, lock: SoftReadWriteLock) -> None:
    root = Path(f"{lock_file}.rw")
    (root / "gen").mkdir(parents=True)
    (root / "holders").mkdir()
    (root / "gen" / ".hidden").write_bytes(b"ignored")
    (root / "gen" / "not-a-generation").write_bytes(b"ignored")
    (root / "holders" / "not-a-token").write_bytes(b"ignored")
    with lock.write_lock(timeout=2):
        assert lock.generation is not None


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(Path.unlink, id="missing"),
        pytest.param(lambda epoch: epoch.write_bytes(epoch.read_bytes()[:10]), id="partial"),
    ],
)
def test_log_without_a_whole_epoch_continues_from_its_records(
    lock_file: str, lock: SoftReadWriteLock, damage: Callable[[Path], object]
) -> None:
    # Releases before 4.1 wrote no epoch, and a crash while writing one leaves a prefix.
    with closing(make_lock(lock_file)) as first, first.write_lock(timeout=2):
        pass
    before = read_state(lock_file).generation
    damage(Path(f"{lock_file}.rw", "gen", "epoch"))
    with lock.write_lock(timeout=2):
        assert lock.generation == before + 1


def test_record_zero_write_rolls_back(lock_file: str, mocker: MockerFixture) -> None:
    mocker.patch("filelock._filesystem._files.os.write", return_value=0, autospec=True)

    lock = SoftReadWriteLock(lock_file, is_singleton=False)
    with pytest.raises(OSError, match="0 bytes"):
        lock.acquire_write(timeout=1)
    assert holders(lock_file) == []
