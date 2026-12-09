"""Windows file operations for the checklist review's registered output slots."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from hashlib import sha256
import os
from pathlib import Path
import struct

from triage_core import checklist_review_readonly as readonly
from triage_core import public_export_staging as storage
from triage_core.checklist_review import ChecklistReviewError

SLOTS = {
    "summary": "review-summary.txt",
    "pending": "review-pending.txt",
    "decision": "review-decision.txt",
}
MAX_BYTES = 64 * 1024
_LOCAL_APPDATA = "f1b32785-6fba-4fcf-9d55-7b8e7f157091"
_READ = 0x80000000
_WRITE = 0x40000000
_DELETE = 0x00010000
_OPEN_EXISTING = 3
_CREATE_NEW = 1
_FILE_NOT_FOUND = 2
_FILE_DISPOSITION_INFO = 4
_FILE_STREAM_INFO = 7


@dataclass(frozen=True)
class FileState:
    stamp: dict | None
    data: bytes | None = field(repr=False)


@cache
def _native():
    kernel, _ = storage._windows_api()
    handle, number, pointer, flag = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL
    for name, args, result in (
        ("GetFileInformationByHandleEx", (handle, ctypes.c_int, pointer, number), flag),
        ("SetFileInformationByHandle", (handle, ctypes.c_int, pointer, number), flag),
        ("SetEndOfFile", (handle,), flag),
        ("SetFilePointerEx", (handle, ctypes.c_longlong, pointer, number), flag),
        ("ReadFile", (handle, pointer, number, pointer, pointer), flag),
        ("WriteFile", (handle, pointer, number, pointer, pointer), flag),
        ("FlushFileBuffers", (handle,), flag),
        ("CreateMutexW", (pointer, flag, wintypes.LPCWSTR), handle),
        ("WaitForSingleObject", (handle, number), number),
        ("ReleaseMutex", (handle,), flag),
    ):
        function = getattr(kernel, name)
        function.argtypes = args
        function.restype = result
    return kernel


@contextmanager
def open_workspace(path, store_root):
    if os.name != "nt":
        raise ChecklistReviewError("managed_windows_required")
    try:
        path = storage._absolute(path)
        store = Path(store_root).resolve(strict=True)
        local = storage._known_folder(_LOCAL_APPDATA)
        # The pairing has one on-disk name, so a second review store cannot
        # enroll the same physical workspace under a different journal.
        if not path.is_relative_to(local) or path != store.with_name(f"{store.name}-managed"):
            raise ChecklistReviewError("managed_workspace_scope")
        storage._check_exclusions(path, ())
        with storage._chain(path.parent, exclude_worktrees=True) as parent:
            # Request directory add-file access during preflight, even if the
            # expected name is absent. Keep this directory and its parents pinned.
            with _workspace_handle(path) as handle:
                security = _check_security(handle)
                yield Workspace(_final_path(handle), list(storage._identity(handle)),
                                list(storage._identity(parent)), security)
    except ChecklistReviewError:
        raise
    except (storage.StorageError, OSError, ValueError):
        raise ChecklistReviewError("managed_workspace_scope") from None


@contextmanager
def _workspace_handle(path):
    # READ_ATTRIBUTES, READ_CONTROL, and FILE_ADD_FILE for a directory.
    handle = storage._open_windows(path, 0x80 | 0x20000 | 0x02)
    try:
        attributes = storage._windows_info(handle).attributes
        if (
            not attributes & readonly.DIRECTORY or not readonly.plain(attributes)
            or not storage._windows_path_matches(handle, path) or not storage._volume_is_ntfs(handle)
        ):
            raise ChecklistReviewError("managed_workspace_scope")
        storage._worktree(path, ())
        yield handle
    finally:
        storage._close_windows(handle)


def _check_security(handle):
    owner, entries = storage._windows_acl(handle)
    user = storage._win_user_sid()
    trusted = {user, b"S-1-5-18", b"S-1-5-32-544"}
    if owner != user or any(ace[0] != 1 and storage._sid_from_ace(ace) not in trusted for ace in entries):
        raise ChecklistReviewError("managed_file_permissions")
    return sha256(b"\0".join((owner, *entries))).hexdigest()


def _final_path(handle):
    kernel = _native()
    buffer = ctypes.create_unicode_buffer(32768)
    size = kernel.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
    if not 0 < size < len(buffer) or not buffer.value.startswith(storage._DOS_PATH):
        raise ChecklistReviewError("managed_file_scope")
    return Path(buffer.value[len(storage._DOS_PATH):])


def _read_bytes(handle):
    kernel = _native()
    buffer = ctypes.create_string_buffer(MAX_BYTES + 1)
    read = wintypes.DWORD()
    if not kernel.ReadFile(handle, buffer, len(buffer), ctypes.byref(read), None):
        raise ChecklistReviewError("managed_file_unavailable")
    return buffer.raw[:read.value]


def _write_bytes(handle, data):
    kernel = _native()
    if not kernel.SetFilePointerEx(handle, 0, None, 0):
        raise ChecklistReviewError("managed_effect_failed")
    if data:
        buffer = ctypes.create_string_buffer(data)
        written = wintypes.DWORD()
        if not kernel.WriteFile(handle, buffer, len(data), ctypes.byref(written), None) or written.value != len(data):
            raise ChecklistReviewError("managed_effect_failed")
    if not kernel.SetEndOfFile(handle) or not kernel.FlushFileBuffers(handle):
        raise ChecklistReviewError("managed_effect_failed")


def _default_stream_only(handle):
    buffer = ctypes.create_string_buffer(4096)
    if not _native().GetFileInformationByHandleEx(handle, _FILE_STREAM_INFO, buffer, len(buffer)):
        raise ChecklistReviewError("managed_file_streams")
    next_entry, length = struct.unpack_from("<II", buffer.raw)
    default = "::$DATA".encode("utf-16-le")
    if next_entry or length != len(default) or buffer.raw[24:24 + length] != default:
        raise ChecklistReviewError("managed_file_streams")


def _combine(low, high):
    return (high << 32) | low


@contextmanager
def lock_workspace(identity):
    kernel = _native()
    name = "Global\\TriageCore.ManagedReview." + ".".join(map(str, identity))
    mutex = kernel.CreateMutexW(None, False, name)
    if not mutex:
        raise ChecklistReviewError("managed_lock_unavailable")
    acquired = False
    try:
        acquired = kernel.WaitForSingleObject(mutex, 0) in (0, 0x80)
        if not acquired:
            raise ChecklistReviewError("managed_workspace_busy")
        yield
    finally:
        if acquired:
            kernel.ReleaseMutex(mutex)
        kernel.CloseHandle(mutex)


class Workspace:
    def __init__(self, path: Path, identity: list[int], parent: list[int], security: str) -> None:
        self.path = path
        self.identity = identity
        self.parent = parent
        self.security = security

    def locked(self):
        return lock_workspace(self.identity)

    @contextmanager
    def _file(self, slot, *, extra=0, create=False):
        path = self.path / SLOTS[slot]
        kernel = _native()
        handle = kernel.CreateFileW(
            storage._DOS_PATH + str(path), _READ | extra, 1 if not extra else 0,
            None, _CREATE_NEW if create else _OPEN_EXISTING,
            storage._OPEN_REPARSE | storage._BACKUP_SEMANTICS, None,
        )
        if handle in (None, ctypes.c_void_p(-1).value):
            if not create and ctypes.get_last_error() == _FILE_NOT_FOUND:
                yield None
                return
            raise ChecklistReviewError("managed_file_unavailable")
        try:
            if str(_final_path(handle)) != str(path):
                raise ChecklistReviewError("managed_file_scope")
            yield handle
        except (storage.StorageError, OSError):
            raise ChecklistReviewError("managed_file_unavailable") from None
        finally:
            storage._close_windows(handle)

    def _inspect(self, handle):
        if handle is None:
            return FileState(None, None)
        info = storage._windows_info(handle)
        if (
            info.attributes & (readonly.DIRECTORY | 0x1) or info.links != 1
            or info.volume != self.identity[0] or not readonly.plain(info.attributes)
        ):
            raise ChecklistReviewError("managed_file_scope")
        security = _check_security(handle)
        _default_stream_only(handle)
        data = _read_bytes(handle)
        if len(data) > MAX_BYTES or len(data) != _combine(info.size_low, info.size_high):
            raise ChecklistReviewError("managed_file_size")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ChecklistReviewError("managed_file_encoding") from None
        return FileState(
            {
                "identity": [info.volume, info.index_high, info.index_low],
                "created": _combine(info.timestamps[0], info.timestamps[1]),
                "written": _combine(info.timestamps[4], info.timestamps[5]),
                "acl": security,
                "size": len(data),
                "digest": sha256(data).hexdigest(),
            },
            data,
        )

    def inspect(self, slot, *, action=None):
        access = _DELETE if action == "remove" else _WRITE if action == "replace" else 0
        with self._file(slot, extra=access) as handle:
            return self._inspect(handle)

    def apply(self, slot, expected, desired, record_created):
        # All writes use this exact checked handle. For replacement, a failed
        # write can leave a partial stream and requires reconciliation.
        if desired is None:
            with self._file(slot, extra=_DELETE) as handle:
                if self._inspect(handle).stamp != expected or handle is None:
                    raise ChecklistReviewError("managed_file_changed")
                delete = ctypes.c_ubyte(1)
                if not _native().SetFileInformationByHandle(
                    handle, _FILE_DISPOSITION_INFO, ctypes.byref(delete), ctypes.sizeof(delete)
                ):
                    raise ChecklistReviewError("managed_effect_failed")
            observed = self.inspect(slot)
            if observed.data is not None:
                raise ChecklistReviewError("managed_effect_unverified")
            return observed
        with self._file(slot, extra=_WRITE, create=expected is None) as handle:
            if handle is None:
                raise ChecklistReviewError("managed_file_changed")
            current = self._inspect(handle)
            if expected is None:
                if current.data != b"":
                    raise ChecklistReviewError("managed_file_changed")
                record_created(current.stamp)
            elif current.stamp != expected:
                raise ChecklistReviewError("managed_file_changed")
            _write_bytes(handle, desired)
        observed = self.inspect(slot)
        if (
            observed.data != desired or observed.stamp["identity"] != current.stamp["identity"]
            or observed.stamp["created"] != current.stamp["created"]
            or observed.stamp["acl"] != current.stamp["acl"]
        ):
            raise ChecklistReviewError("managed_effect_unverified")
        return observed
