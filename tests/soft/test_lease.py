from __future__ import annotations

import asyncio
import itertools
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from decimal import Decimal
from errno import EIO
from pathlib import Path
from threading import Event, Thread, current_thread
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, NoReturn, cast

import pytest

import filelock._soft._lease as lease_mod
from filelock import (
    AsyncSoftFileLease,
    LeaseCompromise,
    LeaseSettingsMismatch,
    SoftFileLease,
    SoftFileLock,
    Timeout,
)
from filelock._identity import host_name
from tests.capability_marks import (
    NEEDS_FORK,
    NEEDS_UNLINK_OPEN_FILE,
)
from tests.fork_helpers import exit_child, fork_process

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import FrameType

    from _typeshed import Unused  # simplint: ignore[private-import-path]  # precise callback type
    from pytest_mock import MockerFixture

from tests.soft.lease_helpers import DEADLINE, DURATION, HEARTBEAT, LeaseSettings, Reports, make_lease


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
        assert lease.compromise is None
        with lease:
            assert lease.lock_counter == 2
        assert [compromise.token for compromise in reports.seen] == [old_token]


@pytest.fixture
def delayed_refresh(mocker: MockerFixture) -> Iterator[tuple[Event, Event, list[Thread]]]:
    started, resume = Event(), Event()
    threads: list[Thread] = []

    def fail_refresh(_name: str, *, fd: int) -> NoReturn:
        os.fstat(fd)
        threads.append(current_thread())
        started.set()
        assert resume.wait(DEADLINE)
        raise OSError(EIO, os.strerror(EIO))

    mocker.patch("filelock._soft._lease.touch", side_effect=fail_refresh, autospec=True)
    try:
        yield started, resume, threads
    finally:
        resume.set()


@pytest.fixture
def late_loss(marker: Path, delayed_refresh: tuple[Event, Event, list[Thread]], mocker: MockerFixture) -> _LateLoss:
    started, resume, _ = delayed_refresh
    reports = Reports()
    lease = make_lease(marker, lease_duration=HEARTBEAT * 1.5, on_compromise=reports)
    with lease:
        token = lease.token
        assert token is not None
        assert started.wait(DEADLINE)
    mocker.stopall()
    return _LateLoss(lease, reports, resume, token)


class _LateLoss(NamedTuple):
    lease: SoftFileLease
    reports: Reports
    resume: Event
    token: str


def test_late_loss_cannot_replace_current_loss(late_loss: _LateLoss, mocker: MockerFixture) -> None:
    lease, reports, resume, previous = late_loss
    mocker.patch("filelock._soft._lease.touch", side_effect=OSError(EIO, os.strerror(EIO)), autospec=True)
    with lease:
        token = lease.token
        assert reports.landed.wait(DEADLINE)
        reports.landed.clear()
        resume.set()
        assert reports.landed.wait(DEADLINE)
        assert [loss.token for loss in reports.seen] == [token, previous]
        assert lease.compromise == reports.seen[0]
        with pytest.raises(RuntimeError, match="current claim was lost"):
            lease.acquire()


def test_late_loss_after_next_release(late_loss: _LateLoss) -> None:
    lease, reports, resume, previous = late_loss
    with lease:
        assert lease.token != previous
    resume.set()
    assert reports.landed.wait(DEADLINE)
    assert [loss.token for loss in reports.seen] == [previous]
    assert lease.compromise is None


def test_failed_start_restores_previous_loss(late_loss: _LateLoss, marker: Path, mocker: MockerFixture) -> None:
    lease, reports, resume, previous = late_loss
    mocker.patch.object(Thread, "start", side_effect=RuntimeError("can't start new thread"), autospec=True)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        lease.acquire()
    resume.set()
    assert reports.landed.wait(DEADLINE)
    assert lease.compromise == reports.seen[0]
    assert lease.compromise.token == previous
    assert (lease.is_locked, lease.token, marker.exists()) == (False, None, False)


def test_contention_preserves_recorded_loss(late_loss: _LateLoss, marker: Path) -> None:
    lease, reports, resume, previous = late_loss
    resume.set()
    assert reports.landed.wait(DEADLINE)
    with SoftFileLock(marker), pytest.raises(Timeout):
        lease.acquire(blocking=False)
    assert lease.compromise == reports.seen[0]
    assert lease.compromise.token == previous


@pytest.mark.asyncio
async def test_cancellation_restores_loss_during_startup(
    marker: Path, delayed_refresh: tuple[Event, Event, list[Thread]], mocker: MockerFixture
) -> None:
    started, resume, _ = delayed_refresh
    reports = Reports()
    # Patching Thread.start must not block the event loop starting an extra executor worker.
    with ThreadPoolExecutor(max_workers=1) as executor:
        lease = AsyncSoftFileLease(
            marker,
            executor=executor,
            thread_local=False,
            lease_duration=HEARTBEAT * 1.5,
            heartbeat_interval=HEARTBEAT,
            on_compromise=reports,
        )
        async with lease:
            previous = lease.token
            assert started.wait(DEADLINE)

        mocker.stopall()
        loop = asyncio.get_running_loop()
        starting = asyncio.Event()
        finish = Event()
        start = Thread.start

        def pause_start(thread: Thread) -> None:
            loop.call_soon_threadsafe(starting.set)
            assert finish.wait(DEADLINE)
            start(thread)

        mocker.patch.object(Thread, "start", side_effect=pause_start, autospec=True)
        task = asyncio.create_task(lease.acquire())
        try:
            await asyncio.wait_for(starting.wait(), timeout=DEADLINE)
            task.cancel()
            resume.set()
            assert reports.landed.wait(DEADLINE)
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    mocker.stopall()
    assert (lease.is_locked, lease.token, await asyncio.to_thread(marker.exists)) == (False, None, False)
    assert lease.compromise == reports.seen[0]
    assert lease.compromise.token == previous


@NEEDS_UNLINK_OPEN_FILE  # pragma: needs unlink-open-file
@pytest.mark.parametrize(
    ("during_release", "reason"),
    [
        pytest.param(True, "refresh-failed", id="during"),
        pytest.param(False, "marker-missing", id="after"),
    ],
)
def test_first_loss_wins(
    marker: Path,
    delayed_refresh: tuple[Event, Event, list[Thread]],
    mocker: MockerFixture,
    reason: str,
    *,
    during_release: bool,
) -> None:
    started, resume, _ = delayed_refresh
    reports = Reports()
    lease = make_lease(marker, lease_duration=HEARTBEAT * 1.5, on_compromise=reports)
    fstat = os.fstat

    def finish_refresh(fd: int) -> os.stat_result:
        if during_release:
            resume.set()
            assert reports.landed.wait(DEADLINE)
        return fstat(fd)

    with lease:
        token = lease.token
        assert started.wait(DEADLINE)
        marker.unlink()
        mocker.patch("os.fstat", side_effect=finish_refresh, autospec=True)
    resume.set()
    assert reports.landed.wait(DEADLINE)
    assert lease.compromise is not None
    assert (lease.compromise.token, lease.compromise.reason) == (token, reason)


def test_failed_release_renews_once_per_claim(
    marker: Path, delayed_refresh: tuple[Event, Event, list[Thread]], mocker: MockerFixture
) -> None:
    started, resume, threads = delayed_refresh
    reports = Reports()
    lease = make_lease(marker, lease_duration=HEARTBEAT * 1.5, on_compromise=reports)
    with lease:
        token = lease.token
        assert started.wait(DEADLINE)
        mocker.stopall()
        mocker.patch("filelock._soft._lease.touch", side_effect=OSError(EIO, os.strerror(EIO)), autospec=True)
        refused = mocker.patch.object(
            SoftFileLock, "_release", side_effect=OSError(EIO, os.strerror(EIO)), autospec=True
        )
        with pytest.raises(OSError, match=os.strerror(EIO)) as raised:
            lease.release()
        assert raised.value.errno == EIO
        assert (lease.token, lease.lock_counter) == (token, 1)
        assert reports.landed.wait(DEADLINE)
        resume.set()
        threads[0].join(DEADLINE)
        assert not threads[0].is_alive()
        assert [loss.token for loss in reports.seen] == [token]
        assert lease.compromise == reports.seen[0]
        with pytest.raises(OSError, match=os.strerror(EIO)) as retry:
            lease.release()
        assert retry.value.errno == EIO
        mocker.stop(refused)
        with pytest.raises(RuntimeError, match="current claim was lost"):
            lease.acquire()
    assert not marker.exists()


@NEEDS_UNLINK_OPEN_FILE  # pragma: needs unlink-open-file
def test_restarted_heartbeat_tolerates_one_miss_after_a_stale_lookup(marker: Path, mocker: MockerFixture) -> None:
    blocked, resume, recovered = Event(), Event(), Event()
    original: list[Thread] = []
    holder = current_thread()
    calls = itertools.count()
    lstat = os.lstat

    def lookup(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> os.stat_result:
        if current_thread() is holder or os.fspath(path) != str(marker):
            return lstat(path, dir_fd=dir_fd)
        match next(calls):
            case 0:
                original.append(current_thread())
                blocked.set()
                assert resume.wait(DEADLINE)
                raise FileNotFoundError(path)
            case 2:
                # The replacement has refreshed successfully since the original lookup began.
                resume.set()
                original[0].join(DEADLINE)
                assert not original[0].is_alive()
                raise FileNotFoundError(path)
            case 3:
                recovered.set()
        return lstat(path, dir_fd=dir_fd)

    with make_lease(marker) as lease:
        mocker.patch("os.lstat", side_effect=lookup, autospec=True)
        try:
            assert blocked.wait(DEADLINE)
            unlink = mocker.patch.object(Path, "unlink", side_effect=OSError(EIO, os.strerror(EIO)), autospec=True)
            with pytest.raises(OSError, match=os.strerror(EIO)):
                lease.release()
            mocker.stop(unlink)
            assert recovered.wait(5)
            assert lease.compromise is None
        finally:
            resume.set()


@NEEDS_UNLINK_OPEN_FILE  # pragma: needs unlink-open-file
def test_failed_release_keeps_refresh_deadline(marker: Path, mocker: MockerFixture) -> None:
    started, expired = Event(), Event()

    def clock() -> float:
        if expired.is_set():
            return DURATION
        started.set()
        return 0.0

    def fail_unlink(_path: Path) -> NoReturn:
        expired.set()
        raise OSError(EIO, os.strerror(EIO))

    timer = mocker.create_autospec(time.monotonic, side_effect=clock)
    mocker.patch("filelock._soft._lease.time", new=SimpleNamespace(monotonic=timer))
    mocker.patch("filelock._soft._lease.touch", side_effect=OSError(EIO, os.strerror(EIO)), autospec=True)
    reports = Reports()
    with make_lease(marker, on_compromise=reports) as lease:
        assert started.wait(DEADLINE)
        unlink = mocker.patch.object(Path, "unlink", side_effect=fail_unlink, autospec=True)
        with pytest.raises(OSError, match=os.strerror(EIO)):
            lease.release()
        mocker.stop(unlink)
        assert reports.landed.wait(5)
        assert lease.compromise is not None
        assert (lease.compromise.token, lease.compromise.reason) == (lease.token, "refresh-failed")


@NEEDS_UNLINK_OPEN_FILE  # pragma: needs unlink-open-file
def test_restarted_heartbeat_stops_after_late_loss(
    marker: Path, delayed_refresh: tuple[Event, Event, list[Thread]], mocker: MockerFixture
) -> None:
    started, resume, _ = delayed_refresh
    reports = Reports()
    with make_lease(marker, lease_duration=HEARTBEAT * 1.5, on_compromise=reports) as lease:
        assert started.wait(DEADLINE)
        mocker.stopall()
        restarted: list[Thread] = []
        start = Thread.start

        def record_start(thread: Thread) -> None:
            restarted.append(thread)
            start(thread)

        mocker.patch.object(Thread, "start", side_effect=record_start, autospec=True)
        unlink = mocker.patch.object(Path, "unlink", side_effect=OSError(EIO, os.strerror(EIO)), autospec=True)
        with pytest.raises(OSError, match=os.strerror(EIO)):
            lease.release()
        mocker.stop(unlink)
        resume.set()
        assert reports.landed.wait(DEADLINE)
        assert lease.compromise == reports.seen[0]
        (worker,) = restarted
        worker.join(timeout=5)
        assert not worker.is_alive()


def test_failed_start_and_rollback_keep_lost_token(marker: Path, mocker: MockerFixture) -> None:
    reports = Reports()

    def fail_callback(loss: LeaseCompromise) -> NoReturn:
        reports(loss)
        msg = "callback failed"
        raise RuntimeError(msg)

    lease = make_lease(marker, on_compromise=fail_callback)
    mocker.patch.object(Thread, "start", side_effect=RuntimeError("can't start new thread"), autospec=True)
    refused = mocker.patch.object(SoftFileLock, "_release", side_effect=OSError(EIO, os.strerror(EIO)), autospec=True)
    try:
        with pytest.RaisesGroup(RuntimeError, OSError) as raised:
            lease.acquire()
        assert isinstance(error := raised.value.exceptions[1], OSError)
        assert error.errno == EIO
        assert lease.is_locked
        assert lease.owner is not None
        assert lease.token is not None
        assert lease.token == lease.owner.token
        assert lease.compromise is not None
        assert (lease.compromise.token, lease.compromise.reason) == (lease.token, "refresh-failed")
        assert reports.seen == [lease.compromise]
        with pytest.raises(RuntimeError, match="current claim was lost"):
            lease.acquire()
    finally:
        mocker.stop(refused)
        lease.release()
    assert not marker.exists()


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


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        pytest.param({"lease_duration": 0}, "lease_duration must be positive and finite", id="zero-duration"),
        pytest.param({"lease_duration": -1}, "lease_duration must be positive and finite", id="negative-duration"),
        pytest.param(
            {"lease_duration": 10, "heartbeat_interval": 20},
            "heartbeat_interval must be positive and below lease_duration",
            id="heartbeat-above-duration",
        ),
    ],
)
@pytest.mark.parametrize("lease_type", _LEASE_TYPES)
def test_lease_singleton_validates_intervals_on_cache_hit(
    marker: Path, lease_type: type[SoftFileLease], kwargs: LeaseSettings, message: str
) -> None:
    _held = lease_type(str(marker), is_singleton=True, lease_duration=10)
    with pytest.raises(ValueError, match=message):
        lease_type(str(marker), is_singleton=True, **kwargs)


@pytest.mark.parametrize("lease_type", _LEASE_TYPES)
@pytest.mark.parametrize("duration", [pytest.param(15, id="same"), pytest.param(6, id="changed")])
def test_lease_singleton_reports_resolved_default_heartbeat_on_mismatch(
    marker: Path, lease_type: type[SoftFileLease], duration: float
) -> None:
    _held = lease_type(str(marker), is_singleton=True, lease_duration=duration, heartbeat_interval=2)
    with pytest.raises(ValueError, match=r"heartbeat_interval \(existing lock has 2\.0 but 5\.0 was passed\)"):
        lease_type(str(marker), is_singleton=True, lease_duration=15)
