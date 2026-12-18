from __future__ import annotations

import os
import socket
import sys
import time
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Final

import pytest

from filelock import AsyncFileLock, AsyncSoftFileLock, FileLock, SoftFileLock, Timeout
from filelock._core import override
from filelock._filesystem import exchange_names, exchange_supported
from tests.capability_marks import NEEDS_FORK, NEEDS_STALE_RECLAIM
from tests.core.fork_probes import NEEDS_SETTRACE_SAFE_AUDIT_HOOKS

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_mock import MockerFixture, MockType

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


@pytest.mark.skipif(not exchange_supported(), reason="requires atomic exchange takeover")
def test_expired_marker_takeover_does_not_reopen_marker(  # pragma: win32 no cover
    expired_marker: Path, mocker: MockerFixture
) -> None:
    file_open = mocker.spy(os, "open")
    lock = SoftFileLock(expired_marker, lifetime=1, timeout=0)
    with lock:
        assert lock.is_lock_held_by_us
    assert not _reopened_marker(file_open, expired_marker)


def _reopened_marker(file_open: MockType, marker: Path) -> bool:  # pragma: win32 no cover
    return any(args[0] == os.fspath(marker) and args[1] & os.O_CREAT for args, _ in file_open.call_args_list)


@pytest.mark.asyncio
@pytest.mark.skipif(not exchange_supported(), reason="requires atomic exchange takeover")
async def test_async_expired_marker_takeover_does_not_reopen_marker(  # pragma: win32 no cover
    expired_marker: Path, mocker: MockerFixture
) -> None:
    file_open = mocker.spy(os, "open")
    lock = AsyncSoftFileLock(expired_marker, lifetime=1, timeout=0)
    async with lock:
        assert lock.is_lock_held_by_us
    assert not _reopened_marker(file_open, expired_marker)


@NEEDS_FORK
@NEEDS_SETTRACE_SAFE_AUDIT_HOOKS
@pytest.mark.skipif(not exchange_supported(), reason="requires atomic exchange takeover")
def test_expired_marker_takeover_rejects_fork(  # pragma: needs fork  # pragma: needs settrace-safe-audit-hooks
    expired_marker: Path, mocker: MockerFixture
) -> None:
    fork_rejections: list[str] = []

    def probe_exchange(source: str, target: str) -> bool:
        try:
            sys.audit("os.fork")
        except RuntimeError as error:
            fork_rejections.append(str(error))
        return exchange_names(source, target)

    mocker.patch("filelock._soft._exclusive._recovery.exchange_names", autospec=True, side_effect=probe_exchange)
    with SoftFileLock(expired_marker, lifetime=1, timeout=0):
        assert fork_rejections == ["os.fork is unsafe while filelock is changing descriptor ownership"]


def test_sync_backend_keeps_lock_from_recovery(tmp_path: Path, mocker: MockerFixture) -> None:
    lock = RecoveryAcquiresLock(tmp_path / "takeover.lock", timeout=0)
    mocker.patch.object(lock, "_acquire", autospec=True, side_effect=AssertionError("lock was already acquired"))
    with lock:
        assert lock.is_lock_held_by_us


class RecoveryAcquiresLock(SoftFileLock):
    @override
    def _try_break_expired_lock(self) -> None:
        super()._acquire()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coroutine_backend",
    [pytest.param(False, id="executor"), pytest.param(True, id="coroutine")],
    indirect=True,
)
async def test_async_backend_keeps_lock_from_recovery(coroutine_backend: AsyncSoftFileLock) -> None:
    async with coroutine_backend:
        assert coroutine_backend.is_lock_held_by_us


@pytest.fixture
def coroutine_backend(request: pytest.FixtureRequest, tmp_path: Path, mocker: MockerFixture) -> AsyncSoftFileLock:
    class AsyncRecoveryAcquiresLock(RecoveryAcquiresLock, AsyncSoftFileLock):
        pass

    lock = AsyncRecoveryAcquiresLock(tmp_path / "takeover.lock", timeout=0)
    # Before Python 3.13, autospeccing a coroutine returns a synchronous wrapper.
    failure = AssertionError("lock was already acquired")
    backend = (
        mocker.create_autospec(AsyncSoftFileLock.acquire, side_effect=failure).mock
        if request.param
        else mocker.create_autospec(lock._acquire, side_effect=failure)
    )
    assert iscoroutinefunction(backend) is request.param
    mocker.patch.object(lock, "_acquire", new=backend)
    return lock


@pytest.fixture
def expired_marker(tmp_path: Path) -> Path:  # pragma: win32 no cover
    lock_path = tmp_path / "takeover.lock"
    lock_path.touch()
    os.utime(lock_path, (0, 0))
    return lock_path
