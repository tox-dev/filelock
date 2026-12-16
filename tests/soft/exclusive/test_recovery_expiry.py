from __future__ import annotations

import os
import socket
import sys
import time
from typing import TYPE_CHECKING, Final

import pytest

from filelock import AsyncFileLock, AsyncSoftFileLock, BaseAsyncFileLock, BaseFileLock, FileLock, SoftFileLock, Timeout
from filelock._core import override
from filelock._core._fork import _FORK_STATE
from filelock._filesystem import exchange_supported
from tests.capability_marks import NEEDS_FORK, NEEDS_STALE_RECLAIM

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_mock import MockerFixture

_NATIVE_IGNORES: Final[str] = "lifetime is ignored"
pytestmark: Final[pytest.MarkDecorator] = pytest.mark.filterwarnings("ignore::filelock.SoftFileLockLifetimeWarning")


@NEEDS_STALE_RECLAIM
def test_expired_soft_lock_is_broken(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    lock_path.touch()
    os.utime(lock_path, (0, 0))

    lock = SoftFileLock(lock_path, lifetime=0.1, timeout=1)
    with lock:
        assert lock.is_locked


@pytest.mark.parametrize("lock_type", [FileLock, AsyncFileLock])
def test_native_lifetime_warns_and_is_ignored(lock_type: type[FileLock | AsyncFileLock], tmp_path: Path) -> None:
    with pytest.warns(UserWarning, match=_NATIVE_IGNORES):
        lock = lock_type(tmp_path / "test.lock", lifetime=10.0)
    assert lock.lifetime is None


def test_native_lifetime_setter_warns_and_is_ignored(tmp_path: Path) -> None:
    lock = FileLock(tmp_path / "test.lock")
    with pytest.warns(UserWarning, match=_NATIVE_IGNORES):
        lock.lifetime = 10.0
    assert lock.lifetime is None


def test_native_lifetime_does_not_break_live_holder(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    with FileLock(lock_path, timeout=0):
        os.utime(lock_path, (0, 0))  # a broken age-based break would evict this live holder
        with pytest.warns(UserWarning, match=_NATIVE_IGNORES):
            contender = FileLock(lock_path, lifetime=0.1, timeout=0.3)
        with pytest.raises(Timeout):
            contender.acquire()


def test_soft_non_expired_lock_not_broken(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    lock_path.write_text(f"{os.getpid()}\n{socket.gethostname()}\n", encoding="utf-8")

    with pytest.raises(TimeoutError):
        SoftFileLock(lock_path, lifetime=9999, timeout=0.2).acquire()


def test_soft_lifetime_none_no_expiry(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    lock_path.write_text(f"{os.getpid()}\n{socket.gethostname()}\n", encoding="utf-8")
    os.utime(lock_path, (0, 0))

    with pytest.raises(TimeoutError):
        SoftFileLock(lock_path, lifetime=None, timeout=0.2).acquire()


@pytest.mark.usefixtures("break_route")
@pytest.mark.parametrize("break_route", ["no-exchange"], indirect=True)
def test_expired_lock_race_rename_fails(tmp_path: Path, mocker: MockerFixture) -> None:
    lock_path = tmp_path / "test.lock"
    lock_path.touch()
    os.utime(lock_path, (0, 0))

    mocker.patch("filelock._filesystem._files.Path.rename", side_effect=FileNotFoundError, autospec=True)

    with pytest.raises(TimeoutError):
        SoftFileLock(lock_path, lifetime=0.1, timeout=0.5).acquire()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows pins nothing")
def test_expired_break_spares_a_successor_on_the_freed_inode_number(  # pragma: win32 no cover
    tmp_path: Path, mocker: MockerFixture, reuse_inode: Callable[[Path, os.stat_result], None]
) -> None:
    (lock := tmp_path / "test.lock").write_text("expired\n", encoding="utf-8")
    os.utime(lock, (0, 0))
    expired: Final[os.stat_result] = lock.lstat()
    lstat = os.lstat
    seen: list[bool] = []

    def peer_breaks_then_successor_acquires(
        path: str | os.PathLike[str], *, dir_fd: int | None = None
    ) -> os.stat_result:
        found: Final[os.stat_result] = lstat(path, dir_fd=dir_fd)
        if os.fspath(path) == os.fspath(lock) and not seen:
            # A peer can reuse the old inode number and mtime once it unlinks the marker.
            seen.append(True)
            lock.unlink()
            lock.write_text("live", encoding="utf-8")
            os.utime(lock, ns=(expired.st_atime_ns, expired.st_mtime_ns))
            reuse_inode(lock, expired)
        return found

    mocker.patch.object(os, "lstat", new=peer_breaks_then_successor_acquires)
    with pytest.raises(Timeout):
        SoftFileLock(lock, lifetime=0.1).acquire(blocking=False)
    mocker.stopall()

    assert lock.read_text(encoding="utf-8") == "live"


def test_lifetime_property_getter_setter(tmp_path: Path) -> None:
    lock = SoftFileLock(tmp_path / "test.lock", lifetime=10.0)
    assert lock.lifetime == pytest.approx(10.0)

    lock.lifetime = 20.0
    assert lock.lifetime == pytest.approx(20.0)

    lock.lifetime = None
    assert lock.lifetime is None


def test_lifetime_default_none(tmp_path: Path) -> None:
    assert FileLock(tmp_path / "test.lock").lifetime is None


@pytest.mark.parametrize("bad_value", [-1, -0.5, -1e9])
def test_lifetime_setter_rejects_negative_number(bad_value: float, tmp_path: Path) -> None:
    lock = FileLock(tmp_path / "test.lock")
    with pytest.raises(ValueError, match="non-negative"):
        lock.lifetime = bad_value


@pytest.mark.parametrize(
    "bad_value",
    [
        pytest.param("5", id="str"),
        pytest.param(b"5", id="bytes"),
        pytest.param([1], id="list"),
        pytest.param({1: 2}, id="dict"),
        pytest.param(complex(1, 0), id="complex"),
    ],
)
def test_lifetime_setter_rejects_non_numeric(
    bad_value: str | bytes | list[int] | dict[int, int] | complex, tmp_path: Path
) -> None:
    lock = FileLock(tmp_path / "test.lock")
    with pytest.raises(TypeError, match="lifetime must be"):
        lock.lifetime = bad_value  # ty: ignore[invalid-assignment]  # non-numeric input to hit the setter's TypeError


@pytest.mark.parametrize("bad_value", [True, False])  # bool is an int subclass; reject it so it can't read as 1s/0s
def test_lifetime_setter_rejects_bool(bad_value: bool, tmp_path: Path) -> None:
    lock = FileLock(tmp_path / "test.lock")
    with pytest.raises(TypeError, match="lifetime must be"):
        lock.lifetime = bad_value


@pytest.mark.parametrize("value", [0, 0.0])
def test_lifetime_setter_accepts_zero(value: float, tmp_path: Path) -> None:
    lock = SoftFileLock(tmp_path / "test.lock")
    lock.lifetime = value
    assert lock.lifetime == 0


def test_lifetime_singleton_mismatch(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    lock1 = SoftFileLock(lock_path, is_singleton=True, lifetime=10.0)
    assert lock1.lifetime == pytest.approx(10.0)

    with pytest.raises(ValueError, match="lifetime"):
        SoftFileLock(lock_path, is_singleton=True, lifetime=20.0)


def test_lifetime_singleton_match(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    lock1 = SoftFileLock(lock_path, is_singleton=True, lifetime=10.0)
    lock2 = SoftFileLock(lock_path, is_singleton=True, lifetime=10.0)
    assert lock1 is lock2


def test_lock_file_missing_during_expiry_check(tmp_path: Path) -> None:
    lock = SoftFileLock(tmp_path / "test.lock", lifetime=0.1, timeout=1)
    with lock:
        assert lock.is_locked


@NEEDS_STALE_RECLAIM
def test_expired_lock_becomes_acquirable(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    lock_path.touch()
    os.utime(lock_path, (0, 0))

    lock = SoftFileLock(lock_path, lifetime=0.5, timeout=1)
    with lock:
        assert lock.is_locked
    assert not lock.is_locked


@pytest.mark.asyncio
@NEEDS_STALE_RECLAIM
async def test_async_expired_lock_is_broken(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    lock_path.touch()
    os.utime(lock_path, (0, 0))

    lock = AsyncSoftFileLock(lock_path, lifetime=0.1, timeout=1)
    async with lock:
        assert lock.is_locked


@pytest.mark.asyncio
async def test_async_soft_non_expired_lock_not_broken(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    lock_path.touch()

    with pytest.raises(TimeoutError):
        await AsyncSoftFileLock(lock_path, lifetime=9999, timeout=0.2).acquire()


def test_lock_mtime_updated_on_acquire(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    before = time.time()
    with SoftFileLock(lock_path, lifetime=60):
        assert lock_path.exists()  # the soft marker exists while held
        assert lock_path.stat().st_mtime >= before - 1


@NEEDS_FORK
@NEEDS_STALE_RECLAIM
@pytest.mark.skipif(not exchange_supported(), reason="requires atomic exchange takeover")
def test_expired_soft_lock_takeover_skips_second_acquire_and_tracks_fork(  # pragma: win32 no cover
    tmp_path: Path, mocker: MockerFixture
) -> None:
    lock_path = tmp_path / "test.lock"
    lock_path.touch()
    os.utime(lock_path, (0, 0))

    lock = SoftFileLock(lock_path, lifetime=0.1, timeout=1, is_singleton=False)
    acquire_spy = mocker.spy(lock, "_acquire")
    original_break = lock._try_break_expired_lock
    active_transitions: list[int] = []

    def track_break() -> None:
        active_transitions.append(_FORK_STATE.active_transitions)
        original_break()

    mocker.patch.object(lock, "_try_break_expired_lock", side_effect=track_break)
    with lock:
        assert (lock.is_locked, acquire_spy.call_count, active_transitions) == (True, 0, [1])


@pytest.mark.asyncio
@NEEDS_FORK
@NEEDS_STALE_RECLAIM
@pytest.mark.skipif(not exchange_supported(), reason="requires atomic exchange takeover")
async def test_async_expired_soft_lock_takeover_skips_second_acquire_and_tracks_fork(  # pragma: win32 no cover
    tmp_path: Path, mocker: MockerFixture
) -> None:
    lock_path = tmp_path / "test.lock"
    lock_path.touch()
    os.utime(lock_path, (0, 0))

    lock = AsyncSoftFileLock(lock_path, lifetime=0.1, timeout=1, is_singleton=False)
    acquire_spy = mocker.spy(lock, "_acquire")
    original_break = lock._try_break_expired_lock
    active_transitions: list[int] = []

    def track_break() -> None:
        active_transitions.append(_FORK_STATE.active_transitions)
        original_break()

    mocker.patch.object(lock, "_try_break_expired_lock", side_effect=track_break)
    async with lock:
        assert (lock.is_locked, acquire_spy.call_count, active_transitions) == (True, 0, [1])


def test_sync_takeover_during_break_skips_acquire(tmp_path: Path) -> None:
    calls: list[str] = []

    class TakeoverLock(BaseFileLock):
        takeover_on_break: bool = False

        @override
        def _try_break_expired_lock(self) -> None:
            if self.takeover_on_break:
                self._context.lock_file_fd = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o600)

        @override
        def _acquire(self) -> None:
            calls.append("acquire")
            self._context.lock_file_fd = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o600)

        @override
        def _release(self) -> None:
            os.close(self._context.lock_file_fd if self._context.lock_file_fd is not None else -1)
            self._context.lock_file_fd = None

    lock = TakeoverLock(tmp_path / "sync.lock", is_singleton=False)
    with lock:
        assert calls == ["acquire"]
    lock.takeover_on_break = True
    with lock:
        assert calls == ["acquire"]


@pytest.mark.asyncio
async def test_async_coroutine_takeover_during_break_skips_acquire(tmp_path: Path) -> None:
    calls: list[str] = []

    class AsyncTakeoverLock(BaseAsyncFileLock):
        takeover_on_break: bool = False

        @override
        def _try_break_expired_lock(self) -> None:
            if self.takeover_on_break:
                self._context.lock_file_fd = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o600)

        @override
        async def _acquire(self) -> None:  # ty: ignore[incompatible-method-override]  # coroutine backends are supported
            calls.append("acquire")
            self._context.lock_file_fd = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o600)

        @override
        async def _release(self) -> None:  # ty: ignore[incompatible-method-override]  # coroutine backends are supported
            os.close(self._context.lock_file_fd if self._context.lock_file_fd is not None else -1)
            self._context.lock_file_fd = None

    lock = AsyncTakeoverLock(tmp_path / "async.lock", is_singleton=False)
    async with lock:
        assert calls == ["acquire"]
    lock.takeover_on_break = True
    async with lock:
        assert calls == ["acquire"]
