from __future__ import annotations

import os
import struct
import sys
from contextlib import ExitStack
from typing import TYPE_CHECKING, Final

import pytest

if sys.platform == "win32":  # pragma: win32 cover
    import ctypes
    from ctypes import wintypes

    from filelock._filesystem import directory_is_private, pinned

_EVERYONE: Final[bytes] = bytes.fromhex("010100000000000100000000")
_SYSTEM: Final[bytes] = bytes.fromhex("010100000000000512000000")

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory handles enforce rename sharing")
def test_windows_private_link_pin_blocks_rename(tmp_path: Path) -> None:  # pragma: win32 cover
    directory = tmp_path / "link"
    directory.mkdir()

    with pinned(os.fspath(directory)), pytest.raises(PermissionError) as error:
        directory.rename(tmp_path / "moved")

    assert getattr(error.value, "winerror", None) == 32


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory handles can reject junctions")
def test_windows_private_link_pin_rejects_junction(  # pragma: win32 cover
    tmp_path: Path, create_junction: Callable[[Path, Path], None]
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    create_junction(link, target)

    with pytest.raises(NotADirectoryError), ExitStack() as stack:
        stack.enter_context(pinned(os.fspath(link)))


@pytest.mark.skipif(sys.platform != "win32", reason="a Windows directory is shared through its ACL")
@pytest.mark.parametrize(
    ("ace_type", "flags", "mask", "between", "trustee", "private"),
    [
        pytest.param(0, 0, 0x2, b"", _EVERYONE, False, id="allowed"),
        pytest.param(1, 0, 0x2, b"", _EVERYONE, True, id="denied"),
        pytest.param(2, 0, 0x2, b"", _EVERYONE, True, id="audit"),
        pytest.param(3, 0, 0x2, b"", _EVERYONE, True, id="alarm"),
        pytest.param(4, 0, 0x2, struct.pack("<HH", 1, 0) + _EVERYONE, _EVERYONE, False, id="allowed-compound"),
        pytest.param(5, 0, 0x2, bytes(4), _EVERYONE, False, id="allowed-object"),
        pytest.param(5, 0, 0x40, bytes(4), _EVERYONE, False, id="allowed-object-delete-child"),
        pytest.param(5, 0, 0x10000000, bytes(4), _EVERYONE, False, id="allowed-object-generic-all"),
        pytest.param(5, 0xB, 0x2, bytes(4), _EVERYONE, False, id="allowed-object-inherit-only"),
        pytest.param(5, 0, 0x120089, bytes(4), _EVERYONE, True, id="allowed-object-read"),
        pytest.param(6, 0, 0x2, bytes(4), _EVERYONE, True, id="denied-object"),
        pytest.param(7, 0, 0x2, bytes(4), _EVERYONE, True, id="audit-object"),
        pytest.param(9, 0, 0x2, b"", _EVERYONE, False, id="allowed-callback"),
        pytest.param(10, 0, 0x2, b"", _EVERYONE, True, id="denied-callback"),
        pytest.param(11, 0, 0x2, bytes(4), _EVERYONE, False, id="allowed-callback-object"),
        pytest.param(12, 0, 0x2, bytes(4), _EVERYONE, True, id="denied-callback-object"),
        pytest.param(13, 0, 0x2, b"", _EVERYONE, True, id="audit-callback"),
        pytest.param(0x11, 0, 0x2, b"", _EVERYONE, True, id="mandatory-label"),
        pytest.param(0x14, 0, 0x2, b"", _EVERYONE, True, id="process-trust-label"),
        pytest.param(0x16, 0, 0x2, b"", _EVERYONE, False, id="first-undefined"),
        pytest.param(0x20, 0, 0x2, b"", _EVERYONE, False, id="unknown"),
        pytest.param(0, 0, 0x2, b"", _SYSTEM, True, id="allowed-system"),
        # Only allowed and allowed-callback entries keep the SID right after the mask, so no other kind is trusted.
        pytest.param(5, 0, 0x2, bytes(4), _SYSTEM, False, id="allowed-object-system"),
    ],
)
def test_windows_directory_privacy_counts_every_entry_that_allows(  # pragma: win32 cover
    tmp_path: Path, ace_type: int, flags: int, mask: int, between: bytes, trustee: bytes, private: bool
) -> None:
    assert sys.platform == "win32"
    # Full control for OWNER RIGHTS keeps the directory removable once the test ends.
    owner_rights = bytes.fromhex("010100000000000304000000")
    entries = (
        struct.pack("<BBHI", 0, 0, 8 + len(owner_rights), 0x1F01FF)
        + owner_rights
        + struct.pack("<BBHI", ace_type, flags, 8 + len(between) + len(trustee), mask)
        + between
        + trustee
    )
    dacl = ctypes.create_string_buffer(struct.pack("<BBHHH", 4, 0, 8 + len(entries), 2, 0) + entries)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.SetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, *[ctypes.c_void_p] * 4]
    # SE_FILE_OBJECT; DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION drops the inherited entries.
    assert advapi32.SetNamedSecurityInfoW(os.fspath(tmp_path), 1, 0x80000004, None, None, dacl, None) == 0

    assert directory_is_private(os.fspath(tmp_path)) is private
