from __future__ import annotations

import os
import signal
import subprocess  # ruff:ignore[suspicious-subprocess-import]  # each worker must acquire from a separate process
import sys
import threading
import time
from errno import EIO
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

import pytest

from filelock import StrictSoftFileLock, Timeout
from filelock._soft._strict._claims import _CLAIM_MAGIC

from .claim_records import initialize_protocol

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture


# Allow slow interpreters to finish all acquisitions on shared runners.
_WORKER_DEADLINE: Final[int] = 300

pytestmark: Final[pytest.MarkDecorator] = pytest.mark.requires_hard_links


def test_strict_soft_lower_intent_delayed_until_higher_selects(tmp_path: Path, mocker: MockerFixture) -> None:
    lock_path = tmp_path / "resource.lock"
    initialize_protocol(lock_path)
    lower_intent_waiting = threading.Event()
    higher_held_attempted = threading.Event()
    lower_held_linked = threading.Event()
    higher_held_linked = threading.Event()

    def ordered_publication(destination: str, publish: Callable[[], int | None]) -> int | None:
        name = Path(destination).name
        if threading.current_thread().name == "lower" and name.startswith("intent-"):
            lower_intent_waiting.set()
            assert higher_held_attempted.wait(timeout=2)
        if threading.current_thread().name == "higher" and name.startswith("held-"):
            higher_held_attempted.set()
            assert lower_held_linked.wait(timeout=2)
        result = publish()
        if threading.current_thread().name == "lower" and name.startswith("held-"):
            lower_held_linked.set()
            assert higher_held_linked.wait(timeout=2)
        elif threading.current_thread().name == "higher" and name.startswith("held-"):
            higher_held_linked.set()
        return result

    _patch_claim_publication(mocker, ordered_publication)
    mocker.patch(
        "secrets.token_hex",
        side_effect=lambda _size: "0" * 32 if threading.current_thread().name == "lower" else "f" * 32,
        autospec=True,
    )
    acquisition_order: list[str] = []
    inside, state_lock = 0, threading.Lock()

    def acquire(label: str) -> None:
        nonlocal inside
        with StrictSoftFileLock(lock_path, timeout=3, poll_interval=0.001):
            with state_lock:
                inside += 1
                assert inside == 1
                acquisition_order.append(label)
            # GraalPy 25.4.4 sleeps up to a second for int 0 and returns at once for 0.0
            time.sleep(0.0)  # give up the GIL so the other thread contends for the lock
            with state_lock:
                inside -= 1

    lower = threading.Thread(target=acquire, args=("lower",), name="lower")
    higher = threading.Thread(target=acquire, args=("higher",), name="higher")
    lower.start()
    assert lower_intent_waiting.wait(timeout=2)
    higher.start()
    _join_threads(lower, higher)
    assert (acquisition_order, inside) == (["lower", "higher"], 0)


def _patch_claim_publication(
    mocker: MockerFixture, effect: Callable[[str, Callable[[], int | None]], int | None]
) -> None:
    if sys.platform == "win32":  # pragma: win32 cover
        from filelock._soft._strict._windows import publish_deletable_claim

        real_publish = publish_deletable_claim

        def publish(
            private_path: Callable[[], str],
            public_path: str,
            record: bytes,
            descriptors: dict[str, int],
            *,
            mode: int,
            deadline: float | None,
        ) -> int:
            result = effect(
                public_path,
                lambda: real_publish(private_path, public_path, record, descriptors, mode=mode, deadline=deadline),
            )
            assert result is not None
            return result

        mocker.patch("filelock._soft._strict._lock.publish_deletable_claim", side_effect=publish, autospec=True)
    else:  # pragma: win32 no cover
        real_link = os.link

        def link(
            source: str,
            destination: str,
            *,
            src_dir_fd: int | None = None,
            dst_dir_fd: int | None = None,
            follow_symlinks: bool = True,
        ) -> None:
            effect(
                destination,
                lambda: real_link(
                    source,
                    destination,
                    src_dir_fd=src_dir_fd,
                    dst_dir_fd=dst_dir_fd,
                    follow_symlinks=follow_symlinks,
                ),
            )

        mocker.patch("os.link", side_effect=link, autospec=True)


def _join_threads(*threads: threading.Thread) -> None:
    for thread in threads:
        thread.join(timeout=3)
    assert [thread.name for thread in threads if thread.is_alive()] == []


def test_strict_soft_lower_intent_delayed_until_higher_enters(tmp_path: Path, mocker: MockerFixture) -> None:
    lock_path = tmp_path / "resource.lock"
    initialize_protocol(lock_path)
    lower_intent_waiting = threading.Event()
    higher_entered = threading.Event()
    release_higher = threading.Event()

    def delayed_publication(destination: str, publish: Callable[[], int | None]) -> int | None:
        if threading.current_thread().name == "lower" and Path(destination).name.startswith("intent-"):
            lower_intent_waiting.set()
            assert higher_entered.wait(timeout=2)
        return publish()

    _patch_claim_publication(mocker, delayed_publication)
    mocker.patch(
        "secrets.token_hex",
        side_effect=lambda _size: "0" * 32 if threading.current_thread().name == "lower" else "f" * 32,
        autospec=True,
    )
    acquisition_order: list[str] = []

    def acquire(label: str) -> None:
        with StrictSoftFileLock(lock_path, timeout=3, poll_interval=0.001):
            acquisition_order.append(label)
            if label == "higher":
                higher_entered.set()
                assert release_higher.wait(timeout=2)

    lower = threading.Thread(target=acquire, args=("lower",), name="lower")
    higher = threading.Thread(target=acquire, args=("higher",), name="higher")
    lower.start()
    assert lower_intent_waiting.wait(timeout=2)
    higher.start()
    assert higher_entered.wait(timeout=2)
    assert acquisition_order == ["higher"]
    release_higher.set()
    _join_threads(lower, higher)
    assert acquisition_order == ["higher", "lower"]


def test_strict_soft_private_partial_record_is_not_a_claim(tmp_path: Path, mocker: MockerFixture) -> None:
    lock_path = tmp_path / "resource.lock"
    initialize_protocol(lock_path)
    partial_written = threading.Event()
    resume_write = threading.Event()
    real_write = os.write
    paused = False

    # A finalizer may write to the resource tracker from this thread. Only the partial claim write should pause.
    def paused_write(fd: int, data: bytes | bytearray | memoryview) -> int:
        nonlocal paused
        if threading.current_thread().name != "partial" or paused or not bytes(data).startswith(_CLAIM_MAGIC.encode()):
            return real_write(fd, data)
        paused = True
        written = real_write(fd, data[:1])
        partial_written.set()
        assert resume_write.wait(timeout=2)
        return written

    mocker.patch("os.write", side_effect=paused_write, autospec=True)

    def acquire_partial() -> None:
        with StrictSoftFileLock(lock_path, timeout=3, poll_interval=0.001):
            pass

    partial = threading.Thread(target=acquire_partial, name="partial")
    partial.start()
    assert partial_written.wait(timeout=2)
    with StrictSoftFileLock(lock_path, timeout=0) as contender:
        assert contender.is_locked
    resume_write.set()
    _join_threads(partial)


def test_strict_soft_shared_instance_waits_for_failed_doorway(tmp_path: Path, mocker: MockerFixture) -> None:
    lock_path = tmp_path / "resource.lock"
    initialize_protocol(lock_path)
    lock = StrictSoftFileLock(lock_path, thread_local=False, timeout=30, poll_interval=0.001)
    first_doorway = threading.Event()
    fail_first = threading.Event()
    second_entered = threading.Event()
    first_errors: list[OSError] = []

    def pause_first_intent(destination: str, publish: Callable[[], int | None]) -> int | None:
        if threading.current_thread().name == "first" and Path(destination).name.startswith("intent-"):
            first_doorway.set()
            assert fail_first.wait(timeout=30)
            raise OSError(EIO, "doorway failed")
        return publish()

    def acquire_first() -> None:
        try:
            lock.acquire()
        except OSError as error:
            first_errors.append(error)

    def acquire_second() -> None:
        with lock:
            second_entered.set()

    _patch_claim_publication(mocker, pause_first_intent)
    first = threading.Thread(target=acquire_first, name="first")
    second = threading.Thread(target=acquire_second, name="second")
    first.start()
    assert first_doorway.wait(timeout=30)
    second.start()
    assert not second_entered.wait(timeout=0.05)
    fail_first.set()
    _join_threads(first, second)
    assert ([str(error) for error in first_errors], second_entered.is_set(), lock.is_locked) == (
        ["[Errno 5] doorway failed"],
        True,
        False,
    )


@pytest.mark.parametrize(
    "admission",
    [
        pytest.param("timeout", id="zero-timeout"),
        pytest.param("blocking", id="nonblocking"),
        pytest.param("cancel", id="cancel-check"),
    ],
)
def test_strict_soft_shared_instance_transition_respects_admission(
    tmp_path: Path,
    mocker: MockerFixture,
    admission: Literal["timeout", "blocking", "cancel"],
) -> None:
    lock_path = tmp_path / "resource.lock"
    initialize_protocol(lock_path)
    lock = StrictSoftFileLock(lock_path, thread_local=False, timeout=2, poll_interval=0.001)
    first_doorway = threading.Event()
    continue_first = threading.Event()
    release_first = threading.Event()

    def pause_first_intent(destination: str, publish: Callable[[], int | None]) -> int | None:
        if threading.current_thread().name == "first" and Path(destination).name.startswith("intent-"):
            first_doorway.set()
            assert continue_first.wait(timeout=2)
        return publish()

    def acquire_first() -> None:
        with lock:
            assert release_first.wait(timeout=2)

    _patch_claim_publication(mocker, pause_first_intent)
    first = threading.Thread(target=acquire_first, name="first")
    first.start()
    assert first_doorway.wait(timeout=2)
    started = time.perf_counter()
    with pytest.raises(Timeout):
        _acquire_during_transition(lock, admission)
    elapsed = time.perf_counter() - started
    continue_first.set()
    release_first.set()
    _join_threads(first)
    assert (elapsed < 0.2, lock.is_locked) == (True, False)


def _acquire_during_transition(
    lock: StrictSoftFileLock,
    admission: Literal["timeout", "blocking", "cancel"],
) -> None:
    if admission == "timeout":
        lock.acquire(timeout=0)
    elif admission == "blocking":
        lock.acquire(blocking=False)
    else:
        lock.acquire(cancel_check=lambda: True)


@pytest.mark.timeout(_WORKER_DEADLINE + 60)
def test_strict_soft_eight_process_contention_has_no_overlap(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"
    start_path = tmp_path / "start"
    counter_path = tmp_path / "counter"
    occupied_path = tmp_path / "occupied"
    process_count: int = 8
    acquisitions_per_process: int = 500
    # The occupancy marker detects simultaneous entry. The counter detects lost updates.
    worker = """
import sys
import time
from pathlib import Path

from filelock import StrictSoftFileLock

lock_path, start_path, counter_path, occupied_path = map(Path, sys.argv[1:5])
while not start_path.exists():
    time.sleep(0.001)
for _ in range(int(sys.argv[5])):
    with StrictSoftFileLock(lock_path, timeout=30, poll_interval=0.0005):
        if occupied_path.exists():
            raise SystemExit("two holders entered the critical section at once")
        occupied_path.write_text("held")
        count = int(counter_path.read_text()) if counter_path.exists() else 0
        counter_path.write_text(str(count + 1))
        occupied_path.unlink()
"""
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                worker,
                str(lock_path),
                str(start_path),
                str(counter_path),
                str(occupied_path),
                str(acquisitions_per_process),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=sys.platform != "win32",
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        for _ in range(process_count)
    ]
    start_path.touch()
    deadline = time.monotonic() + _WORKER_DEADLINE
    outputs: list[tuple[str, str]] = []
    try:
        outputs.extend(process.communicate(timeout=max(0.1, deadline - time.monotonic())) for process in processes)
    except subprocess.TimeoutExpired:  # pragma: no cover - test failure cleanup
        for process in processes:
            if process.poll() is None:
                if sys.platform == "win32":
                    process.kill()
                else:
                    os.killpg(process.pid, signal.SIGKILL)
        for process in processes:
            process.communicate()
        pytest.fail(f"strict soft-lock stress workers exceeded {_WORKER_DEADLINE} seconds")

    assert counter_path.exists(), outputs
    recorded = int(counter_path.read_text())
    assert ([process.returncode for process in processes], recorded) == (
        [0] * process_count,
        process_count * acquisitions_per_process,
    ), outputs
