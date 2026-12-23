from __future__ import annotations

import asyncio
import gc
import subprocess  # ruff:ignore[suspicious-subprocess-import]  # runs this test's own interpreter
import sys
import threading
from threading import Event, Thread
from typing import TYPE_CHECKING, Final, Literal

import pytest

from filelock import AsyncSoftReadWriteLock, LeaseCompromise, SoftReadWriteLock
from filelock._soft._read_write._participant import Participant
from tests.capability_marks import NEEDS_COLLECTED_FINALIZATION, NEEDS_FORK, NEEDS_PROMPT_FINALIZATION
from tests.read_write_helpers import collect_async_lock

from .lock_helpers import PROCESS_DEADLINE, holders, make_lock, read_state, wait_until, writer_gets_in

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

pytestmark: Final[list[pytest.MarkDecorator]] = [
    pytest.mark.requires_hard_links,
    pytest.mark.usefixtures("clear_singletons"),
]


@NEEDS_COLLECTED_FINALIZATION
@pytest.mark.parametrize("mode", ["read", "write"])
@pytest.mark.parametrize("is_singleton", [pytest.param(True, id="singleton"), pytest.param(False, id="instance")])
def test_lock_dropped_while_held_is_released(
    lock_file: str, mode: Literal["read", "write"], is_singleton: bool
) -> None:
    lock = make_lock(lock_file, is_singleton=is_singleton)
    getattr(lock, f"acquire_{mode}")(timeout=2)
    heartbeat: Final[Thread] = _heartbeat_of(lock)

    del lock
    gc.collect()
    # PyPy may run a pending finalizer after collection returns.
    wait_until(lambda: not holders(lock_file))
    heartbeat.join(PROCESS_DEADLINE)

    assert (read_state(lock_file).members, heartbeat.is_alive()) == (frozenset(), False)


def _heartbeat_of(lock: SoftReadWriteLock) -> Thread:
    name = f"filelock-heartbeat-{id(lock):x}"
    return next(thread for thread in threading.enumerate() if thread.name == name)


@NEEDS_COLLECTED_FINALIZATION
def test_async_lock_dropped_while_held_is_released(lock_file: str) -> None:
    async def hold() -> None:
        await AsyncSoftReadWriteLock(lock_file, is_singleton=False).acquire_write(timeout=2)

    asyncio.run(hold())
    collect_async_lock()
    wait_until(lambda: not holders(lock_file))

    assert writer_gets_in(lock_file)


@NEEDS_COLLECTED_FINALIZATION
@pytest.mark.parametrize("mode", ["read", "write"])
def test_async_lock_dropped_after_its_acquiring_task_finished_is_released(
    lock_file: str, mode: Literal["read", "write"]
) -> None:
    # asyncio.run keeps the acquire proxy as its task's result, so a table pinning the task kept the lock alive.
    lock = AsyncSoftReadWriteLock(lock_file, is_singleton=False)
    asyncio.run(getattr(lock, f"acquire_{mode}")(timeout=2))

    del lock
    collect_async_lock()
    wait_until(lambda: not holders(lock_file))

    assert writer_gets_in(lock_file)


@NEEDS_COLLECTED_FINALIZATION
def test_dropped_lock_stops_a_heartbeat_that_is_not_due(lock_file: str) -> None:
    lock = make_lock(lock_file, heartbeat_interval=PROCESS_DEADLINE * 4, stale_threshold=PROCESS_DEADLINE * 5)
    lock.acquire_write(timeout=2)
    heartbeat: Final[Thread] = _heartbeat_of(lock)

    del lock
    gc.collect()
    heartbeat.join(PROCESS_DEADLINE)

    assert not heartbeat.is_alive()


@NEEDS_COLLECTED_FINALIZATION
def test_released_lock_dropped_later_leaves_once(lock_file: str, mocker: MockerFixture) -> None:
    leave = mocker.spy(Participant, "leave")
    lock = make_lock(lock_file)
    lock.acquire_write(timeout=2)
    lock.release()

    del lock
    gc.collect()

    assert leave.call_count == 1


def test_released_lock_dropped_later_keeps_a_newer_hold(lock_file: str, lock: SoftReadWriteLock) -> None:
    dropped = make_lock(lock_file)
    dropped.acquire_write(timeout=2)
    dropped.release()
    lock.acquire_write(timeout=2)

    del dropped
    gc.collect()

    assert (len(holders(lock_file)), writer_gets_in(lock_file)) == (1, False)


@NEEDS_PROMPT_FINALIZATION
def test_lock_dropped_on_its_heartbeat_thread_is_released_there(lock_file: str, mocker: MockerFixture) -> None:
    # The refresh in progress holds the last reference, so the finalizer runs on the heartbeat thread.
    mocker.patch.object(Participant, "heartbeat", autospec=True, return_value=("lost", None))
    real_leave = Participant.leave
    leavers: Final[list[Thread]] = []

    def leave(participant: Participant) -> None:
        leavers.append(threading.current_thread())
        real_leave(participant)

    mocker.patch.object(Participant, "leave", autospec=True, side_effect=leave)
    holder: Final[list[SoftReadWriteLock]] = []
    collected: Final[Event] = Event()

    def drop_the_last_reference(_: LeaseCompromise) -> None:
        assert collected.wait(PROCESS_DEADLINE)
        holder.clear()

    holder.append(make_lock(lock_file, on_compromise=drop_the_last_reference))
    holder[0].acquire_write(timeout=2)
    heartbeat: Final[Thread] = _heartbeat_of(holder[0])
    # An acquire can leave its frames, which reference the lock, in a cycle with an exception it handled.
    gc.collect()
    collected.set()
    heartbeat.join(PROCESS_DEADLINE)

    assert (heartbeat.is_alive(), leavers, holders(lock_file)) == (False, [heartbeat], [])


@NEEDS_PROMPT_FINALIZATION
def test_lock_finalized_inside_its_heartbeat_wait_is_released(lock_file: str, mocker: MockerFixture) -> None:
    # A collection on the heartbeat thread can finalize the lock while that thread holds the event's lock.
    real_wait = Event.wait
    holder: list[SoftReadWriteLock] = []
    heartbeats: list[Thread] = []

    def collect_inside_wait(event: Event, timeout: float | None = None) -> bool:
        if holder and threading.current_thread().name.startswith("filelock-heartbeat"):
            heartbeats.append(threading.current_thread())
            with event._cond:  # ty: ignore[missing-attribute]  # typeshed omits the lock wait() holds
                holder.clear()
                gc.collect()
        return real_wait(event, timeout)

    mocker.patch.object(Event, "wait", autospec=True, side_effect=collect_inside_wait)
    lock = make_lock(lock_file)
    lock.acquire_write(timeout=2)
    holder.append(lock)
    del lock

    wait_until(lambda: bool(heartbeats))
    heartbeats[0].join(PROCESS_DEADLINE)

    assert (heartbeats[0].is_alive(), holders(lock_file)) == (False, [])


@NEEDS_PROMPT_FINALIZATION
def test_failed_release_of_a_dropped_lock_is_not_reported(lock_file: str, mocker: MockerFixture) -> None:
    leave = mocker.patch.object(Participant, "leave", autospec=True, side_effect=OSError("no space left"))
    lock = make_lock(lock_file)
    lock.acquire_write(timeout=2)
    heartbeat: Final[Thread] = _heartbeat_of(lock)

    # Pytest turns an exception that escapes a finalizer into an unraisable warning.
    del lock
    gc.collect()
    heartbeat.join(PROCESS_DEADLINE)

    assert (leave.call_count, heartbeat.is_alive()) == (1, False)


@NEEDS_FORK
@NEEDS_PROMPT_FINALIZATION
def test_lock_dropped_in_a_forked_child_keeps_the_parents_hold(lock_file: str) -> None:  # pragma: needs fork
    script = """
import gc
import os
import sys

from filelock import SoftReadWriteLock, Timeout

locks = [SoftReadWriteLock(sys.argv[1], is_singleton=False)]
locks[0].acquire_write(timeout=2)
if not (pid := os.fork()):
    locks.clear()
    gc.collect()
    os._exit(0)
os.waitpid(pid, 0)
try:
    SoftReadWriteLock(sys.argv[1], is_singleton=False).acquire_write(blocking=False)
except Timeout:
    print("held")
"""
    result = subprocess.run(
        [sys.executable, "-W", "ignore::DeprecationWarning", "-c", script, lock_file],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, "held\n", "")
