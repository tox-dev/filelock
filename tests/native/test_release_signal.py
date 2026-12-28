from __future__ import annotations

import asyncio
import ctypes
import os
import select
import signal
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from errno import EACCES, ENOSYS
from multiprocessing import get_context
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, Literal, cast

import pytest

from filelock import AsyncFileLock, FileLock, Timeout, lock_descriptor, unlock_descriptor
from filelock._native import _release_signal
from tests.capability_marks import NEEDS_FORK, NEEDS_SEMAPHORE, NEEDS_WAKE_PIPE
from tests.process_helpers import cleanup_processes

if TYPE_CHECKING:
    from collections.abc import Iterator
    from multiprocessing.synchronize import Event
    from pathlib import Path

    from pytest_mock import MockerFixture

    _Strategy = Literal["semaphore", "pipe"]

_DEADLINE: Final[float] = 10
#: Past the deadline, so only a signal wakes a waiter in time.
_NEVER: Final[float] = 60

_BOTH: Final[pytest.MarkDecorator] = pytest.mark.parametrize(
    "strategy",
    [
        pytest.param("semaphore", id="semaphore", marks=NEEDS_SEMAPHORE),
        pytest.param("pipe", id="pipe", marks=NEEDS_WAKE_PIPE),
    ],
)


@pytest.fixture(autouse=True)
def _nothing_left_behind(tmp_path: Path) -> Iterator[None]:
    yield
    assert not [path for path in tmp_path.iterdir() if path.suffix == ".wake" or _has_semaphore(path)]


def _has_semaphore(path: Path) -> bool:
    turn = _release_signal.release_signal_for(str(path), "semaphore")
    return turn is not None and _semaphore_id(cast("_release_signal.SemaphoreSignal", turn)) >= 0


def _semaphore_id(turn: _release_signal.SemaphoreSignal) -> int:  # pragma: needs semaphore
    return turn._libc.semget(turn._key, 1, 0)


@pytest.fixture
def waiting(strategy: _Strategy, mocker: MockerFixture) -> threading.Event:  # pragma: needs wake-pipe
    waiter = _release_signal.release_signal_for("", strategy)
    assert waiter is not None
    blocked, block = threading.Event(), type(waiter).wait

    def announce(self: _release_signal.ReleaseSignal, seconds: float) -> None:
        blocked.set()
        block(self, seconds)

    mocker.patch.object(type(waiter), "wait", announce)
    return blocked


@_BOTH
@pytest.mark.parametrize("ending", [pytest.param("release", id="release"), pytest.param("kill", id="kill")])
def test_ending_holder_wakes_a_waiter(  # pragma: needs wake-pipe
    tmp_path: Path, strategy: _Strategy, ending: str, waiting: threading.Event
) -> None:
    _wait_for_a_holder(str(tmp_path / "a"), strategy, ending, waiting, poll_interval=_NEVER)


def _wait_for_a_holder(  # pragma: needs wake-pipe
    path: str, strategy: _Strategy, ending: str, waiting: threading.Event, *, poll_interval: float
) -> None:
    context = get_context("spawn")
    held, finish = context.Event(), context.Event()
    holder = context.Process(target=_hold, args=(path, strategy, held, finish, ending))
    with cleanup_processes([holder]), ThreadPoolExecutor() as pool:
        holder.start()
        assert held.wait(_DEADLINE)
        pool.submit(lambda: waiting.wait(_DEADLINE) and finish.set())
        with FileLock(path, wait_strategy=strategy).acquire(timeout=_DEADLINE, poll_interval=poll_interval) as lock:
            assert lock.is_locked


def _hold(  # pragma: needs wake-pipe
    path: str, strategy: _Strategy, held: Event, finish: Event, ending: str
) -> None:
    lock = FileLock(path, wait_strategy=strategy)
    lock.acquire()
    held.set()
    finish.wait(_DEADLINE)
    if ending == "kill":  # pragma: no cover  # the kill discards coverage data
        os.kill(os.getpid(), signal.SIGKILL)
    if ending == "exec":  # pragma: no cover  # exec discards coverage data
        os.execv("/bin/sleep", ["sleep", str(_DEADLINE)])  # ruff:ignore[start-process-with-no-shell]  # fixed command
    lock.release()


@NEEDS_WAKE_PIPE
@pytest.mark.parametrize("strategy", ["pipe"])
def test_exec_wakes_a_waiter(  # pragma: needs wake-pipe
    tmp_path: Path, strategy: _Strategy, waiting: threading.Event
) -> None:
    _wait_for_a_holder(str(tmp_path / "a"), strategy, "exec", waiting, poll_interval=_NEVER)


@NEEDS_SEMAPHORE
@pytest.mark.parametrize("strategy", ["semaphore"])
def test_waiter_outlasts_a_turn_kept_through_exec(  # pragma: needs semaphore
    tmp_path: Path, strategy: _Strategy, waiting: threading.Event
) -> None:
    path = str(tmp_path / "a")
    _wait_for_a_holder(path, strategy, "exec", waiting, poll_interval=0.05)
    with FileLock(path, wait_strategy=strategy):
        pass


@_BOTH
@NEEDS_FORK
def test_forked_child_keeps_no_signal(  # pragma: needs wake-pipe
    tmp_path: Path, strategy: _Strategy, waiting: threading.Event
) -> None:
    path = str(tmp_path / "a")
    holder = FileLock(path, thread_local=False, wait_strategy=strategy)
    holder.acquire()
    child = get_context("fork").Process(target=time.sleep, args=(_DEADLINE,))
    with cleanup_processes([child]), ThreadPoolExecutor() as pool:
        child.start()
        pool.submit(lambda: waiting.wait(_DEADLINE) and holder.release())
        with FileLock(path, wait_strategy=strategy).acquire(timeout=_DEADLINE / 2, poll_interval=_NEVER) as lock:
            assert lock.is_locked


@NEEDS_SEMAPHORE
def test_ended_turn_goes_to_one_waiter(tmp_path: Path) -> None:  # pragma: needs semaphore
    holder, first, second = (_queued_turn(str(tmp_path / "a")) for _ in range(3))
    assert holder.admits()
    with ThreadPoolExecutor() as pool:
        waits = [pool.submit(turn.wait, _DEADLINE) for turn in (first, second)]
        _until_waiting(holder, 2)
        holder.end()
        assert len(wait(waits, _DEADLINE, FIRST_COMPLETED).done) == 1
        _until_waiting(holder, 1)
        first.end()
        second.end()
    first.end()
    second.end()


def _queued_turn(path: str) -> _release_signal.SemaphoreSignal:  # pragma: needs semaphore
    turn = cast("_release_signal.SemaphoreSignal", _release_signal.release_signal_for(path, "semaphore"))
    turn._retry_after = _NEVER
    return turn


def _until_waiting(turn: _release_signal.SemaphoreSignal, count: int) -> None:  # pragma: needs semaphore
    deadline = time.perf_counter() + _DEADLINE
    while turn._libc.semctl(turn._semid, 0, _release_signal._GETZCNT) != count and time.perf_counter() < deadline:
        time.sleep(0.001)


@_BOTH
def test_waiter_times_out(tmp_path: Path, strategy: _Strategy) -> None:  # pragma: needs wake-pipe
    path = str(tmp_path / "a")
    with FileLock(path, wait_strategy=strategy), pytest.raises(Timeout):
        FileLock(path, wait_strategy=strategy).acquire(timeout=0.05, poll_interval=_NEVER)


@_BOTH
def test_waiter_checks_cancellation_every_poll_interval(  # pragma: needs wake-pipe
    tmp_path: Path, strategy: _Strategy
) -> None:
    path = str(tmp_path / "a")
    checks: list[float] = []

    def cancel() -> bool:
        checks.append(time.perf_counter())
        return len(checks) == 4

    with FileLock(path, wait_strategy=strategy), pytest.raises(Timeout):
        FileLock(path, wait_strategy=strategy).acquire(timeout=_DEADLINE, poll_interval=0.01, cancel_check=cancel)
    assert checks[-1] - checks[0] < 1


@_BOTH
def test_waiter_polls_a_holder_without_a_signal(tmp_path: Path, strategy: _Strategy) -> None:  # pragma: needs wake-pipe
    path = str(tmp_path / "a")
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        lock_descriptor(fd)
        threading.Timer(0.05, unlock_descriptor, (fd,)).start()
        with FileLock(path, wait_strategy=strategy).acquire(timeout=_DEADLINE) as lock:
            assert lock.is_locked
    finally:
        os.close(fd)


@_BOTH
def test_soft_fallback_drops_the_signal(  # pragma: needs wake-pipe
    tmp_path: Path, strategy: _Strategy, mocker: MockerFixture
) -> None:
    mocker.patch("fcntl.flock", autospec=True, side_effect=OSError(ENOSYS, "no flock"))
    with (
        pytest.warns(UserWarning, match="flock not supported"),
        FileLock(str(tmp_path / "a"), wait_strategy=strategy),
    ):
        assert not (tmp_path / "a.wake").exists()


@_BOTH
def test_single_attempt_does_not_wait(tmp_path: Path, strategy: _Strategy) -> None:  # pragma: needs wake-pipe
    path = str(tmp_path / "a")
    with FileLock(path, wait_strategy=strategy), pytest.raises(Timeout):
        FileLock(path, wait_strategy=strategy).acquire(blocking=False)


@NEEDS_SEMAPHORE
def test_single_attempt_does_not_wait_for_its_turn(tmp_path: Path) -> None:  # pragma: needs semaphore
    path = str(tmp_path / "a")
    other = _queued_turn(path)
    assert other.admits()
    with FileLock(path, wait_strategy="semaphore").acquire(blocking=False) as lock:
        assert lock.is_locked
    other.end()


@NEEDS_SEMAPHORE
@pytest.mark.parametrize("step", [pytest.param("_semop", id="acquire"), pytest.param("_remove", id="release")])
def test_interrupt_leaves_no_turn_behind(  # pragma: needs semaphore
    tmp_path: Path, mocker: MockerFixture, step: str
) -> None:
    path = str(tmp_path / "a")
    finish, interrupts = getattr(_release_signal.SemaphoreSignal, step), iter([KeyboardInterrupt])

    def interrupt_after_first(self: _release_signal.SemaphoreSignal, *args: bytes | float) -> int | None:
        result = finish(self, *args)
        for interrupt in interrupts:
            raise interrupt
        return result

    patched = mocker.patch.object(_release_signal.SemaphoreSignal, step, interrupt_after_first)
    with pytest.raises(KeyboardInterrupt), FileLock(path, wait_strategy="semaphore"):
        pass
    mocker.stop(patched)
    with FileLock(path, wait_strategy="semaphore").acquire(timeout=_DEADLINE, poll_interval=_NEVER) as peer:
        assert peer.is_locked


@NEEDS_SEMAPHORE
def test_waiter_survives_a_removed_semaphore(tmp_path: Path) -> None:  # pragma: needs semaphore
    path = str(tmp_path / "a")
    holder = FileLock(path, thread_local=False, wait_strategy="semaphore")
    holder.acquire()
    turn = _queued_turn(path)
    turn._semid = _semaphore_id(turn)

    def remove_then_release() -> None:
        _until_waiting(turn, 1)
        turn._remove()
        holder.release()

    with ThreadPoolExecutor() as pool:
        pool.submit(remove_then_release)
        with FileLock(path, wait_strategy="semaphore").acquire(timeout=_DEADLINE, poll_interval=_NEVER) as lock:
            assert lock.is_locked


@NEEDS_SEMAPHORE
@pytest.mark.parametrize(("semid", "result"), [pytest.param(-1, 0, id="none-left"), pytest.param(1, -1, id="refused")])
def test_waiter_polls_without_a_usable_semaphore(  # pragma: needs semaphore
    tmp_path: Path, mocker: MockerFixture, semid: int, result: int
) -> None:
    library = SimpleNamespace(semget=lambda *_: semid, semtimedop=lambda *_: result)
    mocker.patch.object(ctypes, "get_errno", autospec=True, return_value=EACCES)
    patched = mocker.patch.object(_release_signal, "_semaphore_library", autospec=True, return_value=library)
    path = str(tmp_path / "a")
    with FileLock(path), pytest.raises(Timeout):
        FileLock(path, wait_strategy="semaphore").acquire(timeout=0.05, poll_interval=0.01)
    mocker.stop(patched)


@NEEDS_WAKE_PIPE
def test_waiter_polls_without_a_usable_pipe(tmp_path: Path, mocker: MockerFixture) -> None:  # pragma: needs wake-pipe
    mocker.patch.object(os, "mkfifo", autospec=True, side_effect=PermissionError(EACCES, "denied"))
    path = str(tmp_path / "a")
    with FileLock(path), pytest.raises(Timeout):
        FileLock(path, wait_strategy="pipe").acquire(timeout=0.05, poll_interval=0.01)


@NEEDS_WAKE_PIPE
def test_waiter_retries_soon_after_the_pipe_is_deleted(tmp_path: Path) -> None:  # pragma: needs wake-pipe
    waiter = _release_signal.PipeSignal(str(tmp_path / "a"))
    waiter._retry_after = _NEVER
    waiter.admits()
    (tmp_path / "a.wake").unlink()
    assert waiter.delay(_NEVER) < 1
    waiter.end()


@NEEDS_WAKE_PIPE
def test_holder_replaces_a_deleted_pipe(tmp_path: Path, mocker: MockerFixture) -> None:  # pragma: needs wake-pipe
    pipe, admits = tmp_path / "a.wake", _release_signal.PipeSignal.admits

    def delete_after_first(self: _release_signal.PipeSignal) -> bool:
        admits(self)
        pipe.unlink()
        mocker.stop(patched)
        return True

    patched = mocker.patch.object(_release_signal.PipeSignal, "admits", delete_after_first)
    with FileLock(str(tmp_path / "a"), wait_strategy="pipe"):
        assert pipe.is_fifo()


@NEEDS_SEMAPHORE
def test_holder_replaces_a_removed_semaphore(  # pragma: needs semaphore
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch.object(_release_signal.SemaphoreSignal, "admits", autospec=True, return_value=True)
    with FileLock(str(tmp_path / "a"), wait_strategy="semaphore"):
        assert _has_semaphore(tmp_path / "a")


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS waits with select")
def test_waiter_polls_with_a_descriptor_select_cannot_take(  # pragma: darwin cover
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch.object(select, "select", autospec=True, side_effect=ValueError)
    path = str(tmp_path / "a")
    with FileLock(path, wait_strategy="pipe"), pytest.raises(Timeout):
        FileLock(path, wait_strategy="pipe").acquire(timeout=0.05, poll_interval=0.01)


@NEEDS_WAKE_PIPE
def test_pipe_propagates_a_signal_handler_timeout(  # pragma: needs wake-pipe
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch.object(os, "mkfifo", autospec=True, side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        FileLock(str(tmp_path / "a"), wait_strategy="pipe").acquire()


@_BOTH
def test_async_release_wakes_a_waiter(  # pragma: needs wake-pipe
    tmp_path: Path, strategy: _Strategy, waiting: threading.Event
) -> None:
    path = str(tmp_path / "a")
    held = threading.Event()

    async def hold_until_waiting() -> None:
        async with AsyncFileLock(path, wait_strategy=strategy):
            held.set()
            await asyncio.to_thread(waiting.wait, _DEADLINE)

    with ThreadPoolExecutor() as pool:
        pool.submit(asyncio.run, hold_until_waiting())
        assert held.wait(_DEADLINE)
        with FileLock(path, wait_strategy=strategy).acquire(timeout=_DEADLINE, poll_interval=_NEVER) as lock:
            assert lock.is_locked


@_BOTH
def test_async_waiter_polls(tmp_path: Path, strategy: _Strategy) -> None:  # pragma: needs wake-pipe
    path = str(tmp_path / "a")
    with FileLock(path, wait_strategy=strategy), pytest.raises(Timeout):
        asyncio.run(AsyncFileLock(path, wait_strategy=strategy).acquire(timeout=0.05, poll_interval=0.01))


def test_android_uses_no_semaphore(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "getandroidapilevel", lambda: 35, raising=False)
    assert _release_signal._semaphore_library.__wrapped__() is None


def test_missing_ctypes_uses_no_semaphore(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "ctypes", None)
    assert _release_signal._semaphore_library.__wrapped__() is None


def test_wait_strategy_defaults_to_polling(tmp_path: Path) -> None:
    assert FileLock(str(tmp_path / "a")).wait_strategy == "poll"


def test_unknown_wait_strategy_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="wait_strategy must be"):
        FileLock(str(tmp_path / "a"), wait_strategy=cast("_Strategy", "spin"))


def test_singleton_rejects_a_different_wait_strategy(tmp_path: Path) -> None:
    path = str(tmp_path / "a")
    first = FileLock(path, is_singleton=True)
    with pytest.raises(ValueError, match="wait_strategy"):
        FileLock(path, is_singleton=True, wait_strategy="pipe")
    assert not first.is_locked
