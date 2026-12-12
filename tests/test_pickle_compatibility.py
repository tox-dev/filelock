from __future__ import annotations

import pickle  # ruff:ignore[suspicious-pickle-import]  # round-trips values defined by this package
from types import FunctionType

import pytest

import filelock


@pytest.mark.parametrize(
    "name",
    [name for name in filelock.__all__ if isinstance(getattr(filelock, name), (type, FunctionType))],
)
def test_public_global_pickles_by_reference(name: str) -> None:
    value = getattr(filelock, name)
    payload = pickle.dumps(value)
    assert pickle.loads(payload) is value  # ruff:ignore[suspicious-pickle-usage]  # payload made here


def test_lease_heartbeat_keeps_its_old_pickle_name() -> None:
    payload = b"cfilelock._soft._lease\n_Heartbeat\n."
    assert pickle.loads(payload) is filelock.LeaseHeartbeat  # ruff:ignore[suspicious-pickle-usage]  # fixed payload


def test_lease_claim_unpickles_legacy_slots_payload() -> None:
    # filelock 4.5.1 pickled LeaseClaim as a slots 2-tuple (None, {"compromise", "heartbeat", "token"}).
    payload = (
        b"\x80\x02cfilelock._soft._lease\nLeaseClaim\nq\x00)\x81q\x01N}q\x02"
        b"(X\n\x00\x00\x00compromiseq\x03NX\t\x00\x00\x00heartbeatq\x04N"
        b"X\x05\x00\x00\x00tokenq\x05X\n\x00\x00\x00held-claimq\x06u\x86q\x07b."
    )
    claim = pickle.loads(payload)  # ruff:ignore[suspicious-pickle-usage]  # fixed payload
    assert isinstance(claim, filelock.LeaseClaim)
    assert (claim.token, claim.compromise, claim.heartbeat) == ("held-claim", None, None)
    loss = filelock.LeaseCompromise("a.lock", "held-claim", "marker-missing")
    claim._record_compromise(loss)
    assert claim.compromise == loss
