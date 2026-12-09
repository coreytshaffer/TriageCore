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
from triage_core import mediated_executor_win32 as win
from triage_core import public_export_staging as storage
from triage_core.checklist_review import ChecklistReviewError

SLOTS = {
    "summary": "review-summary.txt",
    "pending": "review-pending.txt",
    "decision": "review-decision.txt",
}
MAX_BYTES = 64 * 1024
_LOCAL_APPDATA = "f1b32785-6fba-4fcf-9d55-7b8e7f157091"
_DELETE = 0x00010000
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
                security = _check_security(win.capture_security(handle))
                yield Workspace(Path(win.final_path(handle)), list(storage._identity(handle)),
                                list(storage._identity(parent)), security)
    except ChecklistReviewError:
        raise
    except (storage.StorageError, win.Win32AdapterError, OSError, ValueError):
        raise ChecklistReviewError("managed_workspace_scope") from None


@contextmanager
def _workspace_handle(path):
    # READ_ATTRIBUTES, READ_CONTROL, and FILE_ADD_FILE for a directory.
    handle = storage._open_windows(path, 0x80 | 0x20000 | 0x02)
    try:
        attributes = storage._windows_info(handle).attributes
        if (
            not attributes & readonly.DIRECTORY or not readonly.plain(attributes)
            or not storage._windows_path_matches(handle, path) or not win.volume_is_ntfs(handle)
        ):
            raise ChecklistReviewError("managed_workspace_scope")
        storage._worktree(path, ())
        yield handle
    finally:
        storage._close_windows(handle)


def _check_security(security):
    owner = win.process_default_owner_sid()
    trusted = {owner, b"S-1-5-18", b"S-1-5-32-544"}
    if (
        security.owner_sid != owner
        or not security.dacl_present
        or security.dacl_is_null
        or any(ace[0] != 1 and storage._sid_from_ace(ace) not in trusted for ace in security.aces)
    ):
        raise ChecklistReviewError("managed_file_permissions")
    materials = [security.owner_sid, bytes(security.control_bits), bytes([security.acl_revision]), *security.aces]
    return sha256(b"\0".join(materials)).hexdigest()


def _default_stream_only(handle):
    buffer = ctypes.create_string_buffer(4096)
    if not _native().GetFileInformationByHandleEx(handle, _FILE_STREAM_INFO, buffer, len(buffer)):
        raise ChecklistReviewError("managed_file_streams")
    next_entry, length = struct.unpack_from("<II", buffer.raw)
    default = "::$DATA".encode("utf-16-le")
    if next_entry or length != len(default) or buffer.raw[24:24 + length] != default:
        raise ChecklistReviewError("managed_file_streams")


def _time(filetime):
    return (filetime.dwHighDateTime << 32) | filetime.dwLowDateTime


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
        try:
            handle = win._create_file(
                str(path), win.GENERIC_READ | extra, win.FILE_SHARE_READ if not extra else 0,
                win.CREATE_NEW if create else win.OPEN_EXISTING,
                win.FILE_FLAG_OPEN_REPARSE_POINT | win.FILE_FLAG_BACKUP_SEMANTICS,
                "managed_slot",
            )
        except win.Win32AdapterError as exc:
            if not create and exc.code == win.ERROR_FILE_NOT_FOUND:
                yield None
                return
            raise ChecklistReviewError("managed_file_unavailable") from None
        try:
            if win.final_path(handle) != str(path):
                raise ChecklistReviewError("managed_file_scope")
            yield handle
        except win.Win32AdapterError:
            raise ChecklistReviewError("managed_file_unavailable") from None
        finally:
            win.close_handle(handle)

    def _inspect(self, handle):
        if handle is None:
            return FileState(None, None)
        info = win._file_information(handle)
        if (
            not win.is_regular_file(handle) or info.nNumberOfLinks != 1
            or info.dwVolumeSerialNumber != self.identity[0]
            or info.dwFileAttributes & 0x1 or not readonly.plain(info.dwFileAttributes)
        ):
            raise ChecklistReviewError("managed_file_scope")
        security = _check_security(win.capture_security(handle))
        _default_stream_only(handle)
        data = win.read_exact_bounded(handle, MAX_BYTES + 1)
        if len(data) > MAX_BYTES or len(data) != win.file_size(handle):
            raise ChecklistReviewError("managed_file_size")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ChecklistReviewError("managed_file_encoding") from None
        return FileState(
            {
                "identity": list(win.file_identity(handle)),
                "created": _time(info.ftCreationTime),
                "written": _time(info.ftLastWriteTime),
                "acl": security,
                "size": len(data),
                "digest": sha256(data).hexdigest(),
            },
            data,
        )

    def inspect(self, slot, *, action=None):
        access = _DELETE if action == "remove" else win.GENERIC_WRITE if action == "replace" else 0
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
        with self._file(slot, extra=win.GENERIC_WRITE, create=expected is None) as handle:
            if handle is None:
                raise ChecklistReviewError("managed_file_changed")
            current = self._inspect(handle)
            if expected is None:
                if current.data != b"":
                    raise ChecklistReviewError("managed_file_changed")
                record_created(current.stamp)
            elif current.stamp != expected:
                raise ChecklistReviewError("managed_file_changed")
            pointer = ctypes.c_longlong(0)
            if not win._K32.SetFilePointerEx(handle, 0, ctypes.byref(pointer), 0):
                raise ChecklistReviewError("managed_effect_failed")
            win.write_all(handle, desired)
            if not _native().SetEndOfFile(handle) or not win._K32.FlushFileBuffers(handle):
                raise ChecklistReviewError("managed_effect_failed")
        observed = self.inspect(slot)
        if (
            observed.data != desired or observed.stamp["identity"] != current.stamp["identity"]
            or observed.stamp["created"] != current.stamp["created"]
            or observed.stamp["acl"] != current.stamp["acl"]
        ):
            raise ChecklistReviewError("managed_effect_unverified")
        return observed
