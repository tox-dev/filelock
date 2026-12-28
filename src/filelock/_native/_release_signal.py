"""Wake waiters when a native lock is released."""

from __future__ import annotations

__lazy_modules__ = ["binascii", "select"]

import os
import select
import struct
import sys
import time
from abc import ABC, abstractmethod
from binascii import crc32
from errno import EAGAIN, EIDRM, EINTR, EINVAL, ENOSYS, ENXIO
from functools import cache
from typing import TYPE_CHECKING, Final, ParamSpec, cast

from filelock._core import is_system_call_failure, override
from filelock._filesystem import open_into

if TYPE_CHECKING:
    import ctypes
    from collections.abc import Callable

    from filelock._core import AcquireWait, WaitStrategy

_P = ParamSpec("_P")

_IPC_CREAT: Final[int] = 0o1000
_IPC_RMID: Final[int] = 0
_GETZCNT: Final[int] = 15
_SEM_UNDO: Final[int] = 0x1000
# Waiting for zero and adding one is a single step, so the kernel lets one waiter through.
_TAKE_TURN: Final[bytes] = struct.pack("HhhHhh", 0, 0, 0, 0, 1, _SEM_UNDO)
_END_TURN: Final[bytes] = struct.pack("Hhh", 0, -1, _SEM_UNDO)


def release_signal_for(path: str, strategy: WaitStrategy) -> ReleaseSignal | None:
    if strategy == "pipe" and sys.platform in {"linux", "darwin"}:  # pragma: needs wake-pipe
        return PipeSignal(path)
    if strategy != "semaphore" or sys.platform != "linux":
        return None
    return None if (libc := _semaphore_library()) is None else SemaphoreSignal(libc, path)  # pragma: linux cover


@cache
def _semaphore_library() -> ctypes.CDLL | None:  # pragma: linux cover
    # Android kills a process that calls semget.
    if hasattr(sys, "getandroidapilevel"):
        return None
    try:
        import ctypes  # ruff:ignore[import-outside-top-level]  # only this strategy needs it

        libc = ctypes.CDLL(None, use_errno=True)
        libc.semget.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_int]
        libc.semtimedop.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p]
    except (ImportError, OSError, AttributeError):
        return None
    return libc


class ReleaseSignal(ABC):  # pragma: needs wake-pipe
    # flock still decides who holds the lock. A signal only tells a waiter when to try.
    __slots__ = ("_misses", "_retry_after")

    def __init__(self) -> None:
        self._misses = 0
        self._retry_after: float | None = None

    def queue(self, wait: AcquireWait) -> None:
        # A signal can get lost, so a waiter also tries after a while.
        if wait.blocking and wait.timeout:
            self._retry_after = wait.poll_interval if wait.cancel_check else max(wait.poll_interval, 1.0)

    def _backoff(self, poll_interval: float) -> float:
        # The kernel ends a dying holder's signal just before it drops the flock.
        self._misses += 1
        return min(poll_interval, 0.00025 * 2 ** min(self._misses, 10))

    @abstractmethod
    def admits(self) -> bool: ...

    @abstractmethod
    def held(self) -> None: ...

    @abstractmethod
    def delay(self, poll_interval: float) -> float: ...

    @abstractmethod
    def wait(self, seconds: float) -> None: ...

    @abstractmethod
    def end(self) -> None: ...

    @abstractmethod
    def forget(self) -> None: ...


class SemaphoreSignal(ReleaseSignal):  # pragma: needs semaphore
    # The semaphore says whose turn it is to try, and SEM_UNDO ends the turn of a process that dies.
    __slots__ = ("_has_turn", "_key", "_libc", "_overdue", "_semid")

    def __init__(self, libc: ctypes.CDLL, path: str) -> None:
        super().__init__()
        self._libc = libc
        # Accounts cannot share a 0600 semaphore, so each has its own and they compete through flock.
        self._key = crc32(b"filelock:%d:%s" % (os.geteuid(), os.fsencode(path))) or 1
        self._semid = -1
        self._has_turn = False
        self._overdue = False

    @override
    def admits(self) -> bool:
        if self._take_turn(0) != EAGAIN:
            return True
        overdue, self._overdue = self._overdue, False
        return overdue or self._retry_after is None

    def _take_turn(self, seconds: float) -> int:
        if self._has_turn:
            return 0
        self._misses = 0
        self._semid = self._libc.semget(self._key, 1, _IPC_CREAT | 0o600)
        if self._semid < 0:
            return ENOSYS
        try:
            error = self._semop(_TAKE_TURN, seconds)
            self._has_turn = error == 0
        except BaseException:
            self._remove()
            raise
        return error

    def _semop(self, operations: bytes, seconds: float) -> int:
        import ctypes  # ruff:ignore[import-outside-top-level]  # already loaded with the library

        timeout = struct.pack("ll", int(seconds), int(seconds % 1 * 1_000_000_000))
        result = self._libc.semtimedop(self._semid, operations, len(operations) // 6, timeout)
        return 0 if result == 0 else ctypes.get_errno()

    def _remove(self) -> None:
        # Waiters start over with a new semaphore, so this is safe even when an interrupt hid whose turn it is.
        self._libc.semctl(self._semid, 0, _IPC_RMID)
        self._has_turn = False

    @override
    def held(self) -> None:
        # The last holder may have removed the semaphore before this process took the lock.
        self._take_turn(0)

    @override
    def delay(self, poll_interval: float) -> float:
        if self._has_turn:
            return self._backoff(poll_interval)
        return poll_interval if self._retry_after is None else self._retry_after

    @override
    def wait(self, seconds: float) -> None:
        if self._has_turn or self._retry_after is None:
            time.sleep(seconds)
            return
        error = self._take_turn(seconds)
        # exec keeps the turn but closes the lock file, so a waiter tries without its turn after a while.
        self._overdue = error != 0
        if error not in {0, EAGAIN, EIDRM, EINTR, EINVAL}:
            self._retry_after = None

    @override
    def end(self) -> None:
        if not self._has_turn:
            return
        try:
            # A semaphore outlives its processes, so the last one out removes it.
            if self._libc.semctl(self._semid, 0, _GETZCNT) == 0:
                self._remove()
            else:
                self._semop(_END_TURN, 0)
                self._has_turn = False
        except BaseException:
            self._remove()
            raise

    @override
    def forget(self) -> None:
        # The kernel copies no undo to a forked child.
        self._has_turn = False


class PipeSignal(ReleaseSignal):  # pragma: needs wake-pipe
    # The holder keeps a named pipe open. Closing it wakes every waiter, and the kernel closes it on exit and exec.
    __slots__ = ("_joined", "_path", "_reader", "_writer")

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = f"{path}.wake"
        self._joined = False
        self._reader: list[int] = []
        self._writer: list[int] = []

    @override
    def held(self) -> None:
        # The last holder may have deleted the pipe before this process took the lock.
        if not self._writer or not os.fstat(self._writer[0]).st_nlink:
            _close(self._writer)
            self.admits()

    @override
    def admits(self) -> bool:
        # Opened before the flock attempt, so waiters notice a holder that dies right after it.
        self._joined = True
        _errno_of(os.mkfifo, self._path, 0o600)
        self._open(self._writer, os.O_RDWR)
        return True

    def _open(self, opened: list[int], access: int) -> int:
        return _errno_of(open_into, opened, self._path, access | os.O_NONBLOCK | os.O_NOFOLLOW, 0)

    @override
    def delay(self, poll_interval: float) -> float:
        if self._retry_after is None:
            _close(self._writer)
            return poll_interval
        if self._writer:
            # Opened while the writer is, or the kernel would not report a holder that has already left.
            self._open(self._reader, os.O_RDONLY)
        _close(self._writer)
        if not self._reader or self._hung_up(0):
            _close(self._reader)
            return self._backoff(poll_interval)
        self._misses = 0
        return self._retry_after

    if sys.platform == "darwin":  # pragma: darwin cover

        def _hung_up(self, seconds: float) -> bool:
            # macOS reports a closed pipe to select() but not to poll().
            try:
                return bool(select.select(self._reader, [], [], seconds)[0])
            except ValueError:  # select() takes no descriptor above 1023, so this waiter polls
                return True

    else:  # pragma: darwin no cover

        def _hung_up(self, seconds: float) -> bool:
            poller = select.poll()
            poller.register(self._reader[0], 0)
            return bool(poller.poll(seconds * 1000))

    @override
    def wait(self, seconds: float) -> None:
        if self._reader:
            self._hung_up(min(seconds, 86_400))
            _close(self._reader)
        else:
            time.sleep(seconds)

    @override
    def end(self) -> None:
        self.forget()
        if not self._joined:
            return
        probe: list[int] = []
        try:
            # ENXIO means nobody else has the pipe open, and the last one out removes it.
            if self._open(probe, os.O_WRONLY) == ENXIO:
                _errno_of(os.unlink, self._path)
            self._joined = False
        finally:
            _close(probe)

    @override
    def forget(self) -> None:
        _close(self._reader)
        _close(self._writer)


def _close(opened: list[int]) -> None:  # pragma: needs wake-pipe
    # Forget and close the descriptor before Python can deliver a signal.
    any(map(os.close, map(list.pop, [opened] * len(opened))))


def _errno_of(call: Callable[_P, object], *args: _P.args, **kwargs: _P.kwargs) -> int:  # pragma: needs wake-pipe
    # Without its pipe a waiter polls, but an error from a signal handler still has to reach the caller.
    try:
        call(*args, **kwargs)
    except OSError as error:
        if not is_system_call_failure(error):
            raise
        return cast("int", error.errno)
    return 0


__all__ = [
    "PipeSignal",
    "ReleaseSignal",
    "SemaphoreSignal",
    "release_signal_for",
]
