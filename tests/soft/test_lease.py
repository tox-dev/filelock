from __future__ import annotations

import asyncio
import copy
import itertools
import linecache
import os
import pickle  # ruff:ignore[suspicious-pickle-import]  # round-trips LeaseClaim instances
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from decimal import Decimal
from errno import EIO
from threading import Event, Thread
from typing import TYPE_CHECKING, Final, Literal, NoReturn, cast

import pytest

import filelock._soft._lease as lease_mod
from filelock import (
    AcquireReturnProxy,
    AsyncSoftFileLease,
    BaseFileLock,
    LeaseClaim,
    LeaseCompromise,
    LeaseSettingsMismatch,
    SoftFileLease,
    SoftFileLock,
    Timeout,
)
from filelock._identity import host_name
from tests.capability_marks import (
    NEEDS_FORK,
)
from tests.fork_helpers import exit_child, fork_process

if TYPE_CHECKING:
    from pathlib import Path
    from types import FrameType

    from _typeshed import TraceFunction, Unused  # simplint: ignore[private-import-path]  # precise callback type
    from pytest_mock import MockerFixture

    from filelock import LeaseHeartbeat

from tests.soft.lease_helpers import DEADLINE, DURATION, HEARTBEAT, LeaseSettings, Reports, make_lease, wait_until


def test_lease_publishes_its_claim(marker: Path) -> None:
    lease = make_lease(marker)

    with lease:
        owner = lease.owner
        assert owner is not None
        assert (owner.pid, owner.hostname, owner.mode, owner.lease_duration) == (
            os.getpid(),
            host_name(),
            "lease",
            DURATION,
        )
        assert owner.token == lease.token


def test_lease_token_names_the_claim_only_while_held(marker: Path) -> None:
    lease = make_lease(marker)

    with lease:
        held = lease.token

    assert held is not None
    assert lease.token is None


def test_lease_token_names_no_claim_after_a_contended_acquire(marker: Path) -> None:
    contender = make_lease(marker, timeout=0)

    with make_lease(marker):
        with pytest.raises(Timeout):
            contender.acquire()
        assert contender.token is None


_FORK_WARNING: Final[pytest.MarkDecorator] = pytest.mark.filterwarnings(
    "ignore:.*multi-threaded, use of fork.*:DeprecationWarning"
)


@NEEDS_FORK  # pragma: needs fork
@_FORK_WARNING
@pytest.mark.parametrize("thread_local", [pytest.param(True, id="thread-local"), pytest.param(False, id="shared")])
def test_lease_claim_does_not_survive_fork(marker: Path, *, thread_local: bool) -> None:
    # fork copies the parent's claim, token, compromise and heartbeat included, into a child that holds nothing.
    lease = SoftFileLease(
        str(marker),
        lease_duration=DURATION,
        heartbeat_interval=HEARTBEAT,
        thread_local=thread_local,
        is_singleton=False,
    )
    lease.acquire()
    assert lease.token is not None

    def child() -> NoReturn:
        exit_child(0 if (lease.token is None and not lease.is_locked and lease.compromise is None) else 1)

    _, status = os.waitpid(fork_process(child), 0)

    assert os.waitstatus_to_exitcode(status) == 0
    assert lease.token is not None
    lease.release()


def test_lease_token_names_no_claim_after_an_acquire_that_raises(tmp_path: Path) -> None:
    # The one path no rollback covers: a raise before the acquire holds a descriptor.
    (blocker := tmp_path / "blocker").touch()
    lease = make_lease(blocker / "resource.lock")

    with pytest.raises(FileExistsError):
        lease.acquire()

    assert lease.token is None


def test_lease_refuses_to_nest_into_a_lost_claim(marker: Path, mocker: MockerFixture) -> None:
    mocker.patch("filelock._soft._lease.touch", side_effect=OSError("cannot touch the marker"), autospec=True)
    reports = Reports()
    lease = make_lease(marker, on_compromise=reports)

    with lease:
        lost = lease.token
        assert reports.landed.wait(DEADLINE)
        with pytest.raises(RuntimeError, match="current claim was lost"):
            lease.acquire()
        assert lease.lock_counter == 1

    with lease:
        assert lease.token not in {None, lost}


def test_shared_lease_refuses_another_thread_after_loss(marker: Path, mocker: MockerFixture) -> None:
    mocker.patch("filelock._soft._lease.touch", side_effect=OSError("cannot touch the marker"), autospec=True)
    reports = Reports()
    lease = SoftFileLease(
        str(marker), thread_local=False, lease_duration=DURATION, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )

    with lease:
        assert reports.landed.wait(DEADLINE)
        with (
            ThreadPoolExecutor(max_workers=1) as other_thread,
            pytest.raises(RuntimeError, match="current claim was lost"),
        ):
            other_thread.submit(lease.acquire).result(DEADLINE)
        assert lease.lock_counter == 1


def test_lease_accepts_reentry_after_an_old_heartbeat_reports_late(marker: Path, mocker: MockerFixture) -> None:
    blocked, resume, refreshed = Event(), Event(), Event()
    real_touch = lease_mod.touch
    calls = itertools.count()

    def touch(path: str, *, fd: int) -> None:
        if next(calls):
            real_touch(path, fd=fd)
            refreshed.set()
            return
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    lease.acquire()
    old_token = lease.token
    assert blocked.wait(DEADLINE)
    lease.release()

    with lease:
        resume.set()
        assert reports.landed.wait(DEADLINE)
        assert refreshed.wait(DEADLINE)
        with lease:
            assert lease.lock_counter == 2
        assert [compromise.token for compromise in reports.seen] == [old_token]


def test_lease_old_heartbeat_does_not_overwrite_current_compromise_or_allow_reentry(
    marker: Path, mocker: MockerFixture
) -> None:
    old_blocked, resume_old, current_reported, old_reported = Event(), Event(), Event(), Event()
    calls = itertools.count()
    seen: list[LeaseCompromise] = []
    old_token: str | None = None

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        if next(calls) == 0:
            old_blocked.set()
            resume_old.wait(DEADLINE)
            msg = "old refresh failed"
            raise OSError(msg)
        msg = "current refresh failed"
        raise OSError(msg)

    def on_compromise(compromise: LeaseCompromise) -> None:
        seen.append(compromise)
        (old_reported if compromise.token == old_token else current_reported).set()

    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=on_compromise
    )
    lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert old_blocked.wait(DEADLINE)
    lease.release()

    try:
        with lease:
            current_token = lease.token
            assert current_token is not None
            assert current_reported.wait(DEADLINE)
            resume_old.set()
            assert old_reported.wait(DEADLINE)
            assert lease.compromise is not None
            assert lease.compromise.token == current_token
            with pytest.raises(RuntimeError, match="current claim was lost"):
                lease.acquire()
            assert lease.lock_counter == 1
    finally:
        resume_old.set()

    assert lease.compromise is not None
    assert lease.compromise.token == current_token
    assert [compromise.token for compromise in seen] == [current_token, old_token]


def test_lease_old_heartbeat_does_not_mark_a_new_healthy_claim_compromised(marker: Path, mocker: MockerFixture) -> None:
    blocked, resume, refreshed = Event(), Event(), Event()
    real_touch = lease_mod.touch
    calls = itertools.count()

    def touch(path: str, *, fd: int) -> None:
        if next(calls):
            real_touch(path, fd=fd)
            refreshed.set()
            return
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    lease.acquire()
    old_token = lease.token
    assert blocked.wait(DEADLINE)
    lease.release()

    try:
        with lease:
            assert refreshed.wait(DEADLINE)
            resume.set()
            assert reports.landed.wait(DEADLINE)
            assert lease.compromise is None
    finally:
        resume.set()

    assert lease.compromise is None
    assert [compromise.token for compromise in reports.seen] == [old_token]


def test_lease_old_heartbeat_does_not_mark_a_released_newer_claim_compromised(
    marker: Path, mocker: MockerFixture
) -> None:
    blocked, resume, refreshed = Event(), Event(), Event()
    real_touch = lease_mod.touch
    calls = itertools.count()

    def touch(path: str, *, fd: int) -> None:
        if next(calls):
            real_touch(path, fd=fd)
            refreshed.set()
            return
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    lease.acquire()
    old_token = lease.token
    assert blocked.wait(DEADLINE)
    lease.release()

    try:
        with lease:
            assert refreshed.wait(DEADLINE)
        resume.set()
        assert reports.landed.wait(DEADLINE)
    finally:
        resume.set()

    assert lease.compromise is None
    assert [compromise.token for compromise in reports.seen] == [old_token]


def test_lease_late_heartbeat_records_compromise_after_release_before_next_acquire(
    marker: Path, mocker: MockerFixture
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    lease.acquire()
    token = lease.token
    assert token is not None
    assert blocked.wait(DEADLINE)
    lease.release()

    try:
        resume.set()
        assert reports.landed.wait(DEADLINE)
    finally:
        resume.set()

    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (token, "refresh-failed")


def test_lease_failed_contended_acquire_preserves_pending_late_heartbeat_compromise(
    marker: Path, mocker: MockerFixture
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    lease.release()

    try:
        with SoftFileLock(str(marker)), pytest.raises(Timeout):
            lease.acquire(blocking=False)
        resume.set()
        assert reports.landed.wait(DEADLINE)
    finally:
        resume.set()

    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


def test_lease_failed_heartbeat_start_preserves_pending_late_heartbeat_compromise(
    marker: Path, mocker: MockerFixture
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    lease.release()

    mocker.patch.object(Thread, "start", side_effect=RuntimeError("can't start new thread"), autospec=True)
    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            lease.acquire()
        assert not lease.is_locked
        assert lease.token is None
        assert not marker.exists()
        resume.set()
        assert reports.landed.wait(DEADLINE)
    finally:
        resume.set()

    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


def test_lease_claim_supports_pickle_and_deepcopy(marker: Path) -> None:
    claim = LeaseClaim()
    compromise = LeaseCompromise(str(marker), "first-claim", "refresh-failed")
    claim.compromise = compromise

    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(claim, protocol=protocol))  # ruff:ignore[suspicious-pickle-usage]  # payload made here
        assert isinstance(restored, LeaseClaim)
        assert (restored.token, restored.compromise, restored.heartbeat) == (None, compromise, None)

    copied = copy.deepcopy(claim)
    assert copied is not claim
    assert (copied.token, copied.compromise, copied.heartbeat) == (None, compromise, None)
    copied._record_compromise(LeaseCompromise(str(marker), "second-claim", "marker-missing"))
    assert copied.compromise == compromise

    lease = SoftFileLease(str(marker), thread_local=False, lease_duration=DURATION, heartbeat_interval=HEARTBEAT)
    cloned_context = copy.deepcopy(lease._context)
    assert isinstance(cloned_context.lease_claim, LeaseClaim)
    assert cloned_context.lease_claim is not lease._context.lease_claim


@pytest.mark.asyncio
async def test_async_lease_cancelled_during_heartbeat_startup_preserves_pending_late_heartbeat_compromise(
    marker: Path, mocker: MockerFixture
) -> None:
    loop = asyncio.get_running_loop()
    old_blocked, resume_old, release_start = Event(), Event(), Event()
    in_start = asyncio.Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        old_blocked.set()
        resume_old.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = AsyncSoftFileLease(
        str(marker),
        thread_local=False,
        lease_duration=HEARTBEAT * 1.5,
        heartbeat_interval=HEARTBEAT,
        on_compromise=reports,
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    await lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert old_blocked.wait(DEADLINE)
    mocker.stopall()
    await lease.release()

    real_activate = LeaseClaim._activate

    def paused_activate(claim: LeaseClaim, token: str, heartbeat: LeaseHeartbeat, notified: Event) -> None:
        loop.call_soon_threadsafe(in_start.set)
        release_start.wait(DEADLINE)
        real_activate(claim, token, heartbeat, notified)

    mocker.patch.object(LeaseClaim, "_activate", side_effect=paused_activate, autospec=True)
    try:
        task = asyncio.create_task(lease.acquire())
        await asyncio.wait_for(in_start.wait(), timeout=DEADLINE)
        task.cancel()
        await asyncio.sleep(0)
        release_start.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        mocker.stopall()
        assert not lease.is_locked
        assert lease.token is None
        assert not await asyncio.to_thread(marker.exists)
        resume_old.set()
        assert reports.landed.wait(DEADLINE)
    finally:
        release_start.set()
        resume_old.set()

    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


@pytest.mark.asyncio
async def test_async_lease_cancelled_after_late_heartbeat_lands_during_startup_preserves_compromise(
    marker: Path, mocker: MockerFixture
) -> None:
    loop = asyncio.get_running_loop()
    old_blocked, resume_old, finish_acquire = Event(), Event(), Event()
    after_start = asyncio.Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        old_blocked.set()
        resume_old.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = AsyncSoftFileLease(
        str(marker),
        thread_local=False,
        lease_duration=HEARTBEAT * 1.5,
        heartbeat_interval=HEARTBEAT,
        on_compromise=reports,
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    await lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert old_blocked.wait(DEADLINE)
    mocker.stopall()
    await lease.release()

    real_start_heartbeat = SoftFileLease._start_heartbeat

    def paused_after_start(
        self: SoftFileLease, claim: LeaseClaim, fd: int, identity: tuple[int, int], token: str
    ) -> None:
        real_start_heartbeat(self, claim, fd, identity, token)
        loop.call_soon_threadsafe(after_start.set)
        finish_acquire.wait(DEADLINE)

    mocker.patch.object(SoftFileLease, "_start_heartbeat", side_effect=paused_after_start, autospec=True)
    try:
        task = asyncio.create_task(lease.acquire())
        await asyncio.wait_for(after_start.wait(), timeout=DEADLINE)
        task.cancel()
        await asyncio.sleep(0)
        resume_old.set()
        assert reports.landed.wait(DEADLINE)
        finish_acquire.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not lease.is_locked
        assert lease.token is None
        assert not await asyncio.to_thread(marker.exists)
    finally:
        finish_acquire.set()
        resume_old.set()

    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


@pytest.mark.parametrize("thread_local", [pytest.param(True, id="thread-local"), pytest.param(False, id="shared")])
def test_lease_failed_proxy_preserves_recorded_compromise(
    marker: Path, mocker: MockerFixture, *, thread_local: bool
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = SoftFileLease(
        str(marker),
        thread_local=thread_local,
        lease_duration=HEARTBEAT * 1.5,
        heartbeat_interval=HEARTBEAT,
        on_compromise=reports,
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    mocker.stopall()
    lease.release()
    resume.set()
    assert reports.landed.wait(DEADLINE)

    mocker.patch("filelock._core._lock.AcquireReturnProxy", side_effect=MemoryError, autospec=True)
    with pytest.raises(MemoryError):
        lease.acquire()
    mocker.stopall()

    assert not lease.is_locked
    assert lease.token is None
    assert not marker.exists()
    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


@pytest.mark.parametrize("thread_local", [pytest.param(True, id="thread-local"), pytest.param(False, id="shared")])
def test_lease_failed_proxy_preserves_pending_late_heartbeat_compromise(
    marker: Path, mocker: MockerFixture, *, thread_local: bool
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = SoftFileLease(
        str(marker),
        thread_local=thread_local,
        lease_duration=HEARTBEAT * 1.5,
        heartbeat_interval=HEARTBEAT,
        on_compromise=reports,
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    mocker.stopall()
    lease.release()

    mocker.patch("filelock._core._lock.AcquireReturnProxy", side_effect=MemoryError, autospec=True)
    try:
        with pytest.raises(MemoryError):
            lease.acquire()
        mocker.stopall()
        assert not lease.is_locked
        assert lease.token is None
        assert not marker.exists()
        resume.set()
        assert reports.landed.wait(DEADLINE)
    finally:
        resume.set()

    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("run_in_executor", [pytest.param(False, id="inline"), pytest.param(True, id="executor")])
async def test_async_lease_failed_proxy_preserves_recorded_compromise(
    marker: Path, mocker: MockerFixture, *, run_in_executor: bool
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = AsyncSoftFileLease(
        str(marker),
        thread_local=False,
        run_in_executor=run_in_executor,
        lease_duration=HEARTBEAT * 1.5,
        heartbeat_interval=HEARTBEAT,
        on_compromise=reports,
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    await lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    mocker.stopall()
    await lease.release()
    resume.set()
    assert reports.landed.wait(DEADLINE)

    mocker.patch("filelock._async_lock._lock.AsyncAcquireReturnProxy", side_effect=MemoryError, autospec=True)
    with pytest.raises(MemoryError):
        await lease.acquire()
    mocker.stopall()

    assert not lease.is_locked
    assert lease.token is None
    assert not await asyncio.to_thread(marker.exists)
    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("run_in_executor", [pytest.param(False, id="inline"), pytest.param(True, id="executor")])
async def test_async_lease_failed_proxy_preserves_pending_late_heartbeat_compromise(
    marker: Path, mocker: MockerFixture, *, run_in_executor: bool
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = AsyncSoftFileLease(
        str(marker),
        thread_local=False,
        run_in_executor=run_in_executor,
        lease_duration=HEARTBEAT * 1.5,
        heartbeat_interval=HEARTBEAT,
        on_compromise=reports,
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    await lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    mocker.stopall()
    await lease.release()

    mocker.patch("filelock._async_lock._lock.AsyncAcquireReturnProxy", side_effect=MemoryError, autospec=True)
    try:
        with pytest.raises(MemoryError):
            await lease.acquire()
        mocker.stopall()
        assert not lease.is_locked
        assert lease.token is None
        assert not await asyncio.to_thread(marker.exists)
        resume.set()
        assert reports.landed.wait(DEADLINE)
    finally:
        resume.set()

    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


def test_lease_failed_proxy_and_failed_release_keeps_held_claim_and_heartbeat(
    marker: Path, mocker: MockerFixture
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    mocker.stopall()
    lease.release()
    resume.set()
    assert reports.landed.wait(DEADLINE)

    mocker.patch("filelock._core._lock.AcquireReturnProxy", side_effect=MemoryError, autospec=True)
    mocker.patch.object(SoftFileLock, "_release", side_effect=OSError(EIO, "Input/output error"), autospec=True)
    with pytest.raises(BaseExceptionGroup):
        lease.acquire()
    mocker.stopall()

    held_token = lease.token
    assert lease.is_locked
    assert lease.lock_counter == 1
    assert held_token not in {None, old_token}
    assert lease.compromise is None

    # The restarted heartbeat still detects loss on the held claim and blocks reentry.
    mocker.patch("filelock._soft._lease.touch", side_effect=OSError("cannot touch the marker"), autospec=True)
    wait_until(lambda: lease.compromise is not None)
    assert lease.compromise is not None
    assert lease.compromise.token == held_token
    with pytest.raises(RuntimeError, match="current claim was lost"):
        lease.acquire()

    # A failed release on an already-compromised hold preserves token and compromise without re-reporting.
    seen_before = len(reports.seen)
    mocker.patch.object(SoftFileLock, "_release", side_effect=OSError(EIO, "Input/output error"), autospec=True)
    with pytest.raises(OSError, match="Input/output error"):
        lease.release()
    mocker.stopall()
    assert lease.is_locked
    assert lease.token == held_token
    assert lease.compromise is not None
    assert lease.compromise.token == held_token
    with pytest.raises(RuntimeError, match="current claim was lost"):
        lease.acquire()
    lease.release()
    assert not lease.is_locked
    assert lease.token is None
    assert len(reports.seen) == seen_before


def test_lease_failed_heartbeat_restart_on_failed_release_marks_claim_compromised(
    marker: Path, mocker: MockerFixture
) -> None:
    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    lease.acquire()
    token = lease.token
    assert token is not None

    mocker.patch.object(SoftFileLock, "_release", side_effect=OSError(EIO, "Input/output error"), autospec=True)
    mocker.patch.object(Thread, "start", side_effect=RuntimeError("can't start new thread"), autospec=True)
    with pytest.raises(OSError, match="Input/output error"):
        lease.release()
    mocker.stopall()

    try:
        assert lease.is_locked
        assert lease.token == token
        assert lease.compromise is not None
        assert (lease.compromise.token, lease.compromise.reason) == (token, "refresh-failed")
        assert isinstance(lease.compromise.error, RuntimeError)
        assert [compromise.token for compromise in reports.seen] == [token]
        with pytest.raises(RuntimeError, match="current claim was lost"):
            lease.acquire()
    finally:
        lease.release()

    assert not lease.is_locked
    assert lease.token is None


def test_lease_raising_on_compromise_during_failed_restart_preserves_release_error(
    marker: Path, mocker: MockerFixture
) -> None:
    seen: list[LeaseCompromise] = []

    def failing_callback(compromise: LeaseCompromise) -> NoReturn:
        seen.append(compromise)
        msg = "callback failed"
        raise RuntimeError(msg)

    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=failing_callback
    )
    lease.acquire()
    token = lease.token
    assert token is not None

    real_release = SoftFileLock._release
    fail_once = iter([True])

    def flaky_release(self: SoftFileLock) -> None:
        if next(fail_once, False):
            raise OSError(EIO, "Input/output error")
        real_release(self)

    mocker.patch.object(SoftFileLock, "_release", side_effect=flaky_release, autospec=True)
    mocker.patch.object(Thread, "start", side_effect=RuntimeError("can't start new thread"), autospec=True)
    with pytest.raises(OSError, match="Input/output error"):
        lease.release()

    try:
        assert lease.is_locked
        assert lease.token == token
        assert lease.compromise is not None
        assert (lease.compromise.token, lease.compromise.reason) == (token, "refresh-failed")
        assert isinstance(lease.compromise.error, RuntimeError)
        assert [compromise.token for compromise in seen] == [token]
        with pytest.raises(RuntimeError, match="current claim was lost"):
            lease.acquire()
    finally:
        lease.release()

    assert not lease.is_locked
    assert lease.token is None


def test_lease_deduplicates_on_compromise_across_blocked_and_resumed_heartbeats(
    marker: Path, mocker: MockerFixture
) -> None:
    first_blocked, resume_first = Event(), Event()
    calls = itertools.count()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        if next(calls) == 0:
            first_blocked.set()
            resume_first.wait(DEADLINE)
            msg = "original refresh failed"
            raise OSError(msg)
        msg = "resumed refresh failed"
        raise OSError(msg)

    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    lease.acquire()
    first_token = lease.token
    assert first_token is not None
    original_heartbeat = lease._claim.heartbeat
    assert original_heartbeat is not None
    assert first_blocked.wait(DEADLINE)

    mocker.patch.object(SoftFileLock, "_release", side_effect=OSError(EIO, "Input/output error"), autospec=True)
    try:
        with pytest.raises(OSError, match="Input/output error"):
            lease.release()
        assert reports.landed.wait(DEADLINE)
        resume_first.set()
        original_heartbeat.thread.join(DEADLINE)
        assert not original_heartbeat.thread.is_alive()
        assert [compromise.token for compromise in reports.seen] == [first_token]
    finally:
        resume_first.set()
        mocker.stopall()
        lease.release()

    # A subsequent claim still delivers its own compromise notification.
    mocker.patch("filelock._soft._lease.touch", side_effect=OSError("second refresh failed"), autospec=True)
    with lease:
        second_token = lease.token
        assert second_token not in {None, first_token}
        wait_until(lambda: len(reports.seen) == 2)
    assert [compromise.token for compromise in reports.seen] == [first_token, second_token]


def test_lease_deduplicates_on_compromise_after_more_than_64_subsequent_losses(
    marker: Path, mocker: MockerFixture
) -> None:
    first_blocked, resume_first = Event(), Event()
    calls = itertools.count()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        if next(calls) == 0:
            first_blocked.set()
            resume_first.wait(DEADLINE)
            msg = "original refresh failed"
            raise OSError(msg)
        msg = "resumed refresh failed"
        raise OSError(msg)

    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    lease.acquire()
    first_token = lease.token
    assert first_token is not None
    original_heartbeat = lease._claim.heartbeat
    assert original_heartbeat is not None
    assert first_blocked.wait(DEADLINE)

    mocker.patch.object(SoftFileLock, "_release", side_effect=OSError(EIO, "Input/output error"), autospec=True)
    try:
        with pytest.raises(OSError, match="Input/output error"):
            lease.release()
        assert reports.landed.wait(DEADLINE)
        mocker.stopall()
        lease.release()

        # Produce 70 distinct subsequent losses so a bounded token history would evict first_token.
        subsequent_losses = 70
        _record_release_restart_losses(lease, subsequent_losses, mocker)

        assert len(reports.seen) == 1 + subsequent_losses
        resume_first.set()
        original_heartbeat.thread.join(DEADLINE)
        assert not original_heartbeat.thread.is_alive()
        assert len(reports.seen) == 1 + subsequent_losses
        assert reports.seen[0].token == first_token
    finally:
        resume_first.set()
        mocker.stopall()
        lease.release()


def _record_release_restart_losses(lease: SoftFileLease, count: int, mocker: MockerFixture) -> None:
    real_release = SoftFileLock._release
    real_start = Thread.start
    fail_release = False
    fail_start = False

    def controlled_release(self: SoftFileLock) -> None:
        if fail_release:
            raise OSError(EIO, "Input/output error")
        real_release(self)

    def controlled_start(thread: Thread) -> None:
        if fail_start:
            msg = "can't start new thread"
            raise RuntimeError(msg)
        real_start(thread)

    mocker.patch.object(SoftFileLock, "_release", side_effect=controlled_release, autospec=True)
    mocker.patch.object(Thread, "start", side_effect=controlled_start, autospec=True)
    for _ in range(count):
        lease.acquire()
        fail_release, fail_start = True, True
        with pytest.raises(OSError, match="Input/output error"):
            lease.release()
        fail_release, fail_start = False, False
        lease.release()


def test_lease_nested_sync_acquire_before_outer_failure_preserves_previous_compromise(
    marker: Path, mocker: MockerFixture
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    mocker.stopall()
    lease.release()
    resume.set()
    assert reports.landed.wait(DEADLINE)

    real_proxy = AcquireReturnProxy
    outer = True

    def nest_then_fail(*, lock: BaseFileLock) -> AcquireReturnProxy[BaseFileLock]:
        nonlocal outer
        if outer:
            outer = False
            with lease:
                assert lease.lock_counter == 2
            raise MemoryError
        return real_proxy(lock=lock)

    mocker.patch("filelock._core._lock.AcquireReturnProxy", side_effect=nest_then_fail, autospec=True)
    with pytest.raises(MemoryError):
        lease.acquire()
    mocker.stopall()

    assert not lease.is_locked
    assert lease.token is None
    assert not marker.exists()
    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


def test_lease_interrupt_at_return_proxy_preserves_previous_compromise(marker: Path, mocker: MockerFixture) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = SoftFileLease(
        str(marker), lease_duration=HEARTBEAT * 1.5, heartbeat_interval=HEARTBEAT, on_compromise=reports
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    mocker.stopall()
    lease.release()
    resume.set()
    assert reports.landed.wait(DEADLINE)

    previous_trace = sys.gettrace()
    sys.settrace(_interrupt_at_return_proxy(frozenset({"acquire"}), previous_trace))
    try:
        with pytest.raises(KeyboardInterrupt):
            lease.acquire()
    finally:
        sys.settrace(previous_trace)  # pragma: no cover  # settrace suspends line monitoring on this frame

    assert not lease.is_locked
    assert lease.token is None
    assert not marker.exists()
    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


def _interrupt_at_return_proxy(target_names: frozenset[str], previous_trace: TraceFunction | None) -> TraceFunction:
    # Interpreters run a trace hook with tracing off, so coverage never records its body.
    def trace(frame: FrameType, event: str, _arg: Unused) -> TraceFunction | None:  # pragma: no cover
        if (
            event == "line"
            and frame.f_code.co_name in target_names
            and frame.f_locals.get("proxy") is not None
            and linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip().startswith("return proxy")
        ):
            sys.settrace(previous_trace)
            raise KeyboardInterrupt
        return trace

    return trace


@pytest.mark.asyncio
async def test_async_lease_interrupt_at_return_proxy_preserves_previous_compromise(
    marker: Path, mocker: MockerFixture
) -> None:
    blocked, resume = Event(), Event()

    def touch(*_args: object, **_kwargs: object) -> NoReturn:
        blocked.set()
        resume.wait(DEADLINE)
        msg = "cannot touch the marker"
        raise OSError(msg)

    reports = Reports()
    lease = AsyncSoftFileLease(
        str(marker),
        thread_local=False,
        run_in_executor=False,
        lease_duration=HEARTBEAT * 1.5,
        heartbeat_interval=HEARTBEAT,
        on_compromise=reports,
    )
    mocker.patch("filelock._soft._lease.touch", side_effect=touch, autospec=True)
    await lease.acquire()
    old_token = lease.token
    assert old_token is not None
    assert blocked.wait(DEADLINE)
    mocker.stopall()
    await lease.release()
    resume.set()
    assert reports.landed.wait(DEADLINE)

    previous_trace = sys.gettrace()
    targets = frozenset({"_acquire_with_admission", "_finish_async_acquire"})
    sys.settrace(_interrupt_at_return_proxy(targets, previous_trace))
    try:
        with pytest.raises(KeyboardInterrupt):
            await lease.acquire()
    finally:
        sys.settrace(previous_trace)  # pragma: no cover  # settrace suspends line monitoring on this frame

    assert not lease.is_locked
    assert lease.token is None
    assert not await asyncio.to_thread(marker.exists)
    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (old_token, "refresh-failed")


def test_lease_records_a_float_subclass_duration_as_a_plain_float(marker: Path) -> None:
    with SoftFileLease(str(marker), lease_duration=_Seconds(DURATION), heartbeat_interval=HEARTBEAT):
        assert f"duration={DURATION!r}\n" in marker.read_text(encoding="ascii")


class _Seconds(float):
    # NumPy 2's float64 spells its repr this way; a marker that records it is one no parser reads.
    def __repr__(self) -> str:  # pragma: no cover  # only a lease that records the subclass itself calls it
        return f"_Seconds({float(self)!r})"


def test_lease_singleton_accepts_the_same_decimal_heartbeat_again(marker: Path) -> None:
    # 4.0.12 took any real number; the annotation stays float.
    heartbeat: Final[float] = cast("float", Decimal("0.1"))
    lease: Final[SoftFileLease] = SoftFileLease(
        str(marker), is_singleton=True, lease_duration=DURATION, heartbeat_interval=heartbeat
    )
    assert SoftFileLease(str(marker), is_singleton=True, lease_duration=DURATION, heartbeat_interval=heartbeat) is lease


def test_lease_keeps_its_claim_when_another_thread_fails_to_acquire(marker: Path) -> None:
    # Clearing the holder's heartbeat would let a peer take its live marker.
    holder = make_lease(marker)

    def contend() -> None:
        with suppress(Timeout):
            holder.acquire()

    with holder:
        token = holder.token
        contender = Thread(target=contend)
        contender.start()
        contender.join()

        assert holder.token == token
        time.sleep(  # simplint: ignore[sleep-in-test]  # needs a thread-exit signal
            DURATION * 1.5
        )  # only a surviving heartbeat keeps the claim past this
        with pytest.raises(Timeout):
            make_lease(marker).acquire()


def test_lease_shared_across_threads_has_one_claim(marker: Path) -> None:
    lease: Final[SoftFileLease] = SoftFileLease(
        str(marker), thread_local=False, lease_duration=DURATION, heartbeat_interval=HEARTBEAT
    )
    inside, resume = Event(), Event()

    # Interpreters run a profile hook with tracing off, so coverage never records its body.
    def pause_in_claim_creation(frame: FrameType, event: str, _arg: Unused) -> None:  # pragma: no cover
        if event == "call" and type(frame.f_locals.get("self")).__name__ == "_LeaseClaim":
            inside.set()
            resume.wait()

    def read_compromise() -> None:
        sys.setprofile(pause_in_claim_creation)
        try:
            assert lease.compromise is None
        finally:
            sys.setprofile(None)

    reader: Final[Thread] = Thread(target=read_compromise)
    reader.start()
    # A claim built on first use would park the reader here, and acquire would then build a second one.
    inside.wait(0.5)
    lease.acquire()
    resume.set()
    reader.join()
    try:
        assert lease.token is not None
    finally:
        lease.release()


def test_lease_force_released_for_an_exited_thread_stops_that_holds_heartbeat(marker: Path) -> None:
    # A heartbeat left running would find its marker gone and report a compromise nobody suffered.
    reports: Final[list[LeaseCompromise]] = []
    lease: Final[SoftFileLease] = make_lease(marker, on_compromise=reports.append)
    holder: Final[Thread] = Thread(target=lease.acquire)
    holder.start()
    holder.join()

    lease.release(force=True)
    time.sleep(HEARTBEAT * 3)  # simplint: ignore[sleep-in-test]  # needs a thread-exit signal
    assert (reports, marker.exists()) == ([], False)


def test_lease_hands_back_the_claim_when_the_heartbeat_cannot_start(marker: Path, mocker: MockerFixture) -> None:
    # A failed thread start leaves no heartbeat to renew the marker.
    mocker.patch.object(Thread, "start", side_effect=RuntimeError("can't start new thread"), autospec=True)
    lease = make_lease(marker)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        lease.acquire()

    assert not lease.is_locked
    assert not marker.exists()
    lease.release(force=True)  # nothing was left to release, so this must not raise


def test_lease_release_stops_a_heartbeat_recorded_before_its_thread_starts(marker: Path, mocker: MockerFixture) -> None:
    # A shared context permits release between heartbeat allocation and thread start.
    mocker.patch.object(Thread, "start", autospec=True)
    lease = SoftFileLease(
        str(marker), timeout=0.3, lease_duration=DURATION, heartbeat_interval=HEARTBEAT, thread_local=False
    )
    lease.acquire()
    assert lease.is_locked

    lease.release()  # must not raise joining a thread that never started

    assert not lease.is_locked
    assert not marker.exists()


def test_lease_rejects_a_peer_configured_with_another_duration(marker: Path) -> None:

    with make_lease(marker), pytest.raises(LeaseSettingsMismatch, match="must agree on lease_duration"):
        make_lease(marker, lease_duration=DURATION * 3).acquire()


_LEASE_TYPES: Final[list[pytest.ParameterSet]] = [
    pytest.param(SoftFileLease, id="sync"),
    pytest.param(AsyncSoftFileLease, id="async"),
]


@pytest.mark.parametrize("lease_type", _LEASE_TYPES)
def test_lease_singleton_reuses_the_instance_for_the_same_settings(
    marker: Path, lease_type: type[SoftFileLease], lease_settings: LeaseSettings
) -> None:
    lease = lease_type(str(marker), is_singleton=True, **lease_settings)
    assert lease_type(str(marker), is_singleton=True, **lease_settings) is lease


@pytest.mark.parametrize("lease_type", _LEASE_TYPES)
def test_lease_singleton_resolves_an_omitted_heartbeat_before_comparing(
    marker: Path, lease_type: type[SoftFileLease]
) -> None:
    lease = lease_type(str(marker), is_singleton=True, lease_duration=6)
    assert lease_type(str(marker), is_singleton=True, lease_duration=6, heartbeat_interval=2) is lease


@pytest.mark.parametrize("lease_type", _LEASE_TYPES)
def test_lease_singleton_accepts_the_same_bound_method_callback_again(
    marker: Path, lease_type: type[SoftFileLease]
) -> None:
    service = _Service()
    lease = lease_type(str(marker), is_singleton=True, on_compromise=service.on_lost)
    assert lease_type(str(marker), is_singleton=True, on_compromise=service.on_lost) is lease


class _Service:
    def on_lost(self, compromise: LeaseCompromise) -> None: ...


@pytest.mark.parametrize("lease_type", _LEASE_TYPES)
def test_lease_singleton_rejects_a_bound_method_of_another_object(
    marker: Path, lease_type: type[SoftFileLease]
) -> None:
    # the cache only keeps it weakly
    _held = lease_type(str(marker), is_singleton=True, on_compromise=_Service().on_lost)
    with pytest.raises(ValueError, match=r"\n\ton_compromise \(existing lock has "):
        lease_type(str(marker), is_singleton=True, on_compromise=_Service().on_lost)


@pytest.mark.parametrize(
    "setting", [pytest.param(name, id=name) for name in ("lease_duration", "heartbeat_interval", "on_compromise")]
)
@pytest.mark.parametrize("lease_type", _LEASE_TYPES)
def test_lease_singleton_rejects_reuse_with_another_setting(
    marker: Path,
    lease_type: type[SoftFileLease],
    lease_settings: LeaseSettings,
    setting: Literal["lease_duration", "heartbeat_interval", "on_compromise"],
) -> None:
    _held = lease_type(str(marker), is_singleton=True, **lease_settings)  # the cache only keeps it weakly
    del lease_settings[setting]
    with pytest.raises(ValueError, match=rf"\n\t{setting} \(existing lock has "):
        lease_type(str(marker), is_singleton=True, **lease_settings)
