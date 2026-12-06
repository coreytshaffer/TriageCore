"""Windows directory lookup rules for a missing context-pack preview."""

import _winapi
import ctypes
import os
from collections.abc import Iterable
from ctypes import wintypes

_FILE_READ_ATTRIBUTES = 0x0080
_SHARE_READ_WRITE_DELETE = 0x7
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_CASE_SENSITIVE_INFO = 23
_FILE_CS_FLAG_CASE_SENSITIVE_DIR = 0x1
_CSTR_EQUAL = 2


def matches_missing_name(path: str, recorded_paths: Iterable[str]) -> bool:
    """Compare resolved names only when their common directory permits case aliases."""
    parent, name = os.path.split(path)
    kernel = ctypes.WinDLL("kernel32")
    for recorded in recorded_paths:
        recorded_parent, recorded_name = os.path.split(recorded)
        if "\0" in recorded:
            continue
        if kernel.CompareStringOrdinal(name, -1, recorded_name, -1, True) != _CSTR_EQUAL:
            continue
        try:
            if os.path.samefile(parent, recorded_parent):
                break
        except (OSError, ValueError):
            continue
    else:
        return False

    try:
        handle = _winapi.CreateFile(
            parent, _FILE_READ_ATTRIBUTES, _SHARE_READ_WRITE_DELETE, 0,
            _winapi.OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, 0,
        )
    except (OSError, ValueError):
        return False
    try:
        flags = wintypes.DWORD()
        queried = kernel.GetFileInformationByHandleEx(
            wintypes.HANDLE(handle), _FILE_CASE_SENSITIVE_INFO,
            ctypes.byref(flags), ctypes.sizeof(flags),
        )
        # An unsupported query gives no evidence that the missing names are aliases.
        return bool(queried) and not (flags.value & _FILE_CS_FLAG_CASE_SENSITIVE_DIR)
    finally:
        _winapi.CloseHandle(handle)
