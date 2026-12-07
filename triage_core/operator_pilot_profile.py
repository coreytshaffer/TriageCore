"""Account-owned configuration and observation for the Windows replacement pilot."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from triage_core import public_export_staging as storage
from triage_core.authz import b64url_decode, b64url_encode
from triage_core.mediated_effect import MediatedFileDescriptor
from triage_core.mediated_executor import (
    MediatedTargetRegistry,
    TrustedTargetEntry,
    build_target_registry,
)
from triage_core.mediated_executor_win32 import (
    Win32AdapterError,
    capture_security,
    process_default_owner_sid,
)
from triage_core.privacy_invariants import assert_persistent_privacy_safe

PROFILE_SCHEMA = "triagecore.operator_replacement_profile.v1"
MAXIMUM_SIZE = 65_536
_FIELDS = {
    "schema", "approver_id", "credential_id", "target_file_id", "target_name",
    "maximum_size_bytes",
}
_RESIDUE_PREFIXES = (".tcx-tmp-", ".tcx-bak-")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_LOCAL_APPDATA = "f1b32785-6fba-4fcf-9d55-7b8e7f157091"


class PilotProfileError(Exception):
    def __init__(self, reason: str, *, attention: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.attention = attention


def _pilot_root() -> Path:
    # SHGetKnownFolderPath uses the current account, independent of process cwd.
    folder = storage._known_folder(_LOCAL_APPDATA)
    return storage._absolute(folder) / "TriageCore" / "OperatorPilot"


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _decode_profile(raw: bytes) -> dict:
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if type(doc) is not dict or set(doc) != _FIELDS or doc["schema"] != PROFILE_SCHEMA:
            raise ValueError
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,63}", doc["approver_id"]):
            raise ValueError
        key = doc["credential_id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,1400}", key) or b64url_encode(b64url_decode(key)) != key:
            raise ValueError
        if not _ID.fullmatch(doc["target_file_id"]) or ".." in doc["target_file_id"]:
            raise ValueError
        name = storage._leaf(doc["target_name"])
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,126}", name):
            raise ValueError
        limit = doc["maximum_size_bytes"]
        if type(limit) is not int or not 0 < limit <= MAXIMUM_SIZE:
            raise ValueError
        return doc
    except (ValueError, TypeError, OSError, RecursionError):
        raise PilotProfileError("profile_invalid") from None


@dataclass(frozen=True)
class PilotSnapshot:
    content: bytes = field(repr=False)
    identity: tuple[int, int, int]
    residue: tuple[str, ...] = field(repr=False)


def _private_inheritance(handle):
    """Require future SQLite, ledger and receipt children to inherit private access."""
    user = storage._win_user_sid()
    _, entries = storage._windows_acl(handle)
    inherits = 0
    for ace in entries:
        if ace[0] == 1:
            continue
        flags = ace[1]
        if flags & 3 and any(ace[4:8]):
            if storage._sid_from_ace(ace) != user:
                raise PilotProfileError("state_permissions_unsafe")
            if not flags & 4:  # NO_PROPAGATE cannot protect grandchildren.
                inherits |= flags & 3
    if inherits != 3:
        raise PilotProfileError("state_permissions_unsafe")


def _check_state_tree(state, current, locked_path):
    # Check every existing pathname that a store could follow before opening
    # the stores. A fresh sidecar inherits the checked parent permissions.
    with storage._chain(current, checked_from=state, private=True) as directory:
        _private_inheritance(directory)
        for child in current.iterdir():
            if child == locked_path:
                continue  # Already checked through the held exclusive handle.
            info = child.lstat()
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise PilotProfileError("state_entry_unsafe")
            if stat.S_ISDIR(info.st_mode):
                if child.relative_to(state).as_posix() not in {"authz", "authz/receipts"}:
                    raise PilotProfileError("state_entry_unsafe")
                _check_state_tree(state, child, locked_path)
            else:
                with storage._read_fd(child, directory, private=True):
                    pass


def _lock_handle(path):
    kernel, _ = storage._windows_api()
    handle = kernel.CreateFileW(
        "\\\\?\\" + str(path), 0x80000000, 0, None, 3, 0x00200000, None
    )  # GENERIC_READ, no sharing, OPEN_EXISTING, OPEN_REPARSE_POINT
    if handle in (None, ctypes.c_void_p(-1).value):
        code = ctypes.get_last_error()
        raise PilotProfileError("pilot_busy" if code == 32 else "pilot_lock_unavailable")
    return handle


@dataclass(frozen=True)
class PilotProfile:
    state_dir: Path = field(repr=False)
    approver_id: str
    credential_id: str = field(repr=False)
    scope_digest: str
    descriptor: MediatedFileDescriptor
    registry: MediatedTargetRegistry = field(repr=False)

    @contextmanager
    def lock(self):
        path = self.state_dir / "pilot.lock"
        with ExitStack() as held:
            try:
                held.enter_context(storage._chain(
                    self.state_dir, checked_from=self.state_dir,
                    private=True, exclude_worktrees=True,
                ))
                handle = _lock_handle(path)
                held.callback(storage._close_windows, handle)
                if (not storage._is_windows_regular(handle, path)
                        or storage._windows_info(handle).links != 1):
                    raise PilotProfileError("pilot_lock_unavailable")
                storage._windows_permissions(handle, private=True)
                _check_state_tree(self.state_dir, self.state_dir, path)
            except OSError:
                raise PilotProfileError("state_entry_unsafe") from None
            yield

    def snapshot(self) -> PilotSnapshot:
        # Independent read from the registry. No result fields from the writer
        # are used to decide which bytes or filesystem identity were observed.
        root = Path(self.registry.workspace_root)
        entry = self.registry.lookup(self.descriptor.target_file_id)
        if entry is None:
            raise PilotProfileError("target_unavailable")
        path = root / entry.workspace_relpath
        try:
            import msvcrt

            with storage._chain(root, exclude_worktrees=True) as directory:
                if not storage._windows_path_matches(directory, root):
                    raise PilotProfileError("target_unavailable")
                with storage._read_fd(path, directory) as stream:
                    handle = msvcrt.get_osfhandle(stream.fileno())
                    if storage._windows_info(handle).links != 1:
                        raise PilotProfileError("target_alias")
                    security = capture_security(handle)
                    if (not security.dacl_present or security.dacl_is_null
                            or not security.control_bits[1]
                            or security.owner_sid != process_default_owner_sid()):
                        raise PilotProfileError("target_metadata_unsupported")
                    identity = storage._identity(handle)
                    size = os.fstat(stream.fileno()).st_size
                    if size > entry.maximum_size_bytes:
                        raise PilotProfileError("target_size_exceeded")
                    data = stream.read(entry.maximum_size_bytes + 1)
                    if len(data) != size:
                        raise PilotProfileError("target_observation_unstable")
                    data.decode("utf-8")
                residue = tuple(sorted(
                    child.name for child in root.iterdir()
                    if child.name.lower().startswith(_RESIDUE_PREFIXES)
                ))
                return PilotSnapshot(data, identity, residue)
        except UnicodeDecodeError:
            raise PilotProfileError("target_not_utf8") from None
        except (OSError, Win32AdapterError):
            raise PilotProfileError("target_unavailable") from None

    def _pending_path(self):
        return self.state_dir / "pending.json"

    def pending(self) -> bool:
        try:
            self._pending_path().lstat()
        except FileNotFoundError:
            return False
        except OSError:
            raise PilotProfileError("pending_state_unavailable", attention=True) from None
        return True

    def set_pending(self, request_id: str, attempt_id: str, capability_id: str = ""):
        if (not _ID.fullmatch(request_id) or not _ID.fullmatch(attempt_id)
                or (capability_id and not _ID.fullmatch(capability_id))):
            raise PilotProfileError("pending_state_invalid", attention=True)
        marker = self._pending_path()
        record = {
            "schema": "triagecore.operator_pending.v1", "request_id": request_id,
            "attempt_id": attempt_id, "capability_id": capability_id,
        }
        try:
            assert_persistent_privacy_safe(record, artifact_name="operator pilot pending")
            if capability_id:
                with (
                    storage._chain(self.state_dir, checked_from=self.state_dir, private=True) as directory,
                    storage._read_fd(marker, directory, private=True) as stream,
                ):
                    previous = json.loads(stream.read(2049), object_pairs_hook=_unique)
                if previous != {**record, "capability_id": ""}:
                    raise PilotProfileError("pending_state_conflict", attention=True)
            elif self.pending():
                raise PilotProfileError("pending_state_conflict", attention=True)
            # The profile lock serializes marker creation. Write/reopen replaces
            # the prior file atomically; failure cannot erase an existing marker.
            temporary = marker.with_name("pending-" + uuid4().hex + ".tmp")
            with temporary.open("xb") as stream:
                stream.write(json.dumps(record, sort_keys=True).encode("ascii") + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, marker)
        except (ValueError, OSError):
            raise PilotProfileError("pending_state_unavailable", attention=True) from None

    def clear_pending(self):
        try:
            self._pending_path().unlink()
        except OSError:
            raise PilotProfileError("pending_state_unavailable", attention=True) from None


def load_profile() -> PilotProfile:
    if os.name != "nt":
        raise PilotProfileError("windows_required")
    try:
        # Receipts, SQLite files and markers receive the process default owner.
        if process_default_owner_sid() != storage._win_user_sid():
            raise PilotProfileError("state_default_owner_unsupported")
        root = storage._absolute(_pilot_root())
        state = root / "state"
        workspace = root / "workspace"
        storage._check_windows_drive(root)
        storage._check_exclusions(root, ())
        with storage._chain(state, checked_from=state, private=True, exclude_worktrees=True) as directory:
            _private_inheritance(directory)
            with storage._read_fd(state / "profile.json", directory, private=True) as stream:
                raw = stream.read(8193)
        if len(raw) > 8192:
            raise PilotProfileError("profile_invalid")
        doc = _decode_profile(raw)
        descriptor = MediatedFileDescriptor(doc["target_file_id"], doc["target_name"], doc["maximum_size_bytes"])
        with storage._chain(workspace, exclude_worktrees=True):
            entry = TrustedTargetEntry(descriptor.target_file_id, descriptor.canonical_relpath, descriptor.maximum_size_bytes)
            registry = build_target_registry(str(workspace), (entry,))
        bound = {"profile": doc, "workspace": str(workspace), "state": str(state)}
        wire = json.dumps(bound, sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest = "sha256:" + hashlib.sha256(wire).hexdigest()
        return PilotProfile(state, doc["approver_id"], doc["credential_id"], digest, descriptor, registry)
    except (OSError, Win32AdapterError, ValueError, TypeError):
        raise PilotProfileError("profile_unavailable") from None
