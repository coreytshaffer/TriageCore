"""Verified local, read-only file access for checklist-review stores (CR-139).

Reads that matter for review evidence and store integrity go through
``Folder``: the review folder, each folder below it, and each file are opened
as objects whose identity is checked, and bytes are read only from the object
that passed the check.

* A folder or file is opened without following any link or reparse point
  (Windows: ``CreateFileW`` with ``FILE_FLAG_OPEN_REPARSE_POINT``; POSIX:
  ``O_NOFOLLOW`` relative to the parent folder's descriptor).
* Its type, attributes, reparse tag, volume, file ID, size, and modification
  time are read from the opened handle. Any reparse point, offline or
  recall-on-access cloud entry, unrecognized attribute, or unreadable identity
  is refused.
* A folder's children are listed from the opened folder handle itself, not by
  pathname. Each child is then opened and must have the volume and file ID
  that the listing reported (and, on Windows, the expected final path). A
  child that was swapped, redirected, or changed between listing and opening
  is refused before any of its content is read or, for a folder, before it is
  listed.
* File bytes, their SHA-256, and the size and modification time reported for
  the file all come from the same verified handle, and the file must not
  change while it is read.
* Names are the native directory-entry names the file system listed, kept
  exactly as stored. Two entries are the same name only if their names are
  identical, so names that a case or Unicode folding would merge (``Maße.txt``
  and ``Masse.txt`` on Windows) stay two files. A folder listing that names
  the same child twice is refused, so no dictionary or set built from it can
  hide the repeat.
* Looking up a child by name uses the platform's own rules. An exact native
  name is used as listed. Otherwise the file system itself resolves the name
  (on Windows, without following a reparse point), and the result must be
  exactly one entry of the verified listing, which is returned under its
  stored spelling. On Windows, ``checklist_review.sqlite3`` therefore finds
  ``CHECKLIST_REVIEW.SQLITE3``, the file SQLite opens for that name.

A failure says how far it got. ``ReadRefused`` means no content of the
refused entry was read. ``ReadInterrupted`` means content access began and a
read failed part way. ``ReadInconsistent`` means the whole file was read but
its final consistency check failed or could not be made. Integrity readings
also report the verified root they were taken below, so two passes can be
bound to the same folder object.

Nothing here writes, follows a link, or reaches the network. Tests replace
methods of ``IO`` with deterministic doubles.
"""

from __future__ import annotations

import hashlib
import os
import stat
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

DIRECTORY = 0x10
REPARSE_POINT = 0x400
_ATTRIBUTE_NAMES = {
    0x1: "read-only", 0x2: "hidden", 0x4: "system", 0x10: "directory", 0x20: "archive", 0x80: "normal",
    0x100: "temporary", 0x200: "sparse", 0x800: "compressed", 0x2000: "not content indexed", 0x4000: "encrypted",
    0x8000: "integrity stream", 0x20000: "no scrub data",
}
KNOWN_ATTRIBUTES = sum(_ATTRIBUTE_NAMES)
REFUSED_ATTRIBUTES = REPARSE_POINT | 0x1000 | 0x40000 | 0x400000  # reparse, offline, recall on open or access
LOCAL_DRIVE_TYPES = (2, 3, 6)  # removable, fixed, RAM disk
CHUNK = 1 << 20


def plain(attributes: int) -> bool:
    """No reparse point, no cloud recall, and only recognized attributes."""
    return not attributes & REFUSED_ATTRIBUTES and not attributes & ~KNOWN_ATTRIBUTES


class ReadFailed(Exception):
    """A verified read did not produce a complete, verified result.
    ``bytes_read`` counts the content bytes delivered before it stopped."""

    bytes_read = 0


class ReadRefused(ReadFailed):
    """Refused before any content of the entry was read: its identity or type
    could not be established, it is not a plain local entry, it changed
    between being listed and being opened, or its folder's listing named a
    child twice."""


class ReadInterrupted(ReadFailed):
    """Content access began on a verified file and a read failed part way,
    after ``bytes_read`` bytes had been delivered."""

    def __init__(self, reason: str, bytes_read: int) -> None:
        super().__init__(reason)
        self.bytes_read = bytes_read


class ReadInconsistent(ReadFailed):
    """A verified file was read to its end, but the final consistency check
    failed or could not be made: the bytes delivered did not match its size,
    the file changed while it was read, or its identity could not be read
    again afterwards."""

    def __init__(self, reason: str, bytes_read: int) -> None:
        super().__init__(reason)
        self.bytes_read = bytes_read


@dataclass(frozen=True)
class Identity:
    """What an opened handle reports about the object it refers to."""

    volume: int
    file_id: int
    attributes: int
    reparse_tag: int
    size: int
    mtime_ns: int

    @property
    def is_dir(self) -> bool:
        return bool(self.attributes & DIRECTORY)


@dataclass(frozen=True)
class RootId:
    """The volume and file ID of an opened review folder: which folder object
    a pass was taken below."""

    volume: int
    file_id: int


@dataclass(frozen=True)
class Entry:
    """One child as listed from its parent folder's handle."""

    name: str
    file_id: int
    attributes: int
    reparse_tag: int = 0

    @property
    def is_dir(self) -> bool:
        return bool(self.attributes & DIRECTORY)

    @property
    def plain_dir(self) -> bool:
        return plain(self.attributes) and self.is_dir

    @property
    def plain_file(self) -> bool:
        return plain(self.attributes) and not self.is_dir


# --- Platform input and output ------------------------------------------------------------


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _create = _kernel32.CreateFileW
    _create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                        wintypes.DWORD, wintypes.HANDLE]
    _create.restype = wintypes.HANDLE
    _info = _kernel32.GetFileInformationByHandleEx
    _info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _info.restype = wintypes.BOOL
    _final = _kernel32.GetFinalPathNameByHandleW
    _final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    _final.restype = wintypes.DWORD
    _close = _kernel32.CloseHandle
    _close.argtypes = [wintypes.HANDLE]
    _close.restype = wintypes.BOOL
    _readfile = _kernel32.ReadFile
    _readfile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                          ctypes.c_void_p]
    _readfile.restype = wintypes.BOOL
    _drive = _kernel32.GetDriveTypeW
    _drive.argtypes = [wintypes.LPCWSTR]
    _drive.restype = wintypes.UINT
    _INVALID = wintypes.HANDLE(-1).value
    _SHARE_ALL = 0x1 | 0x2 | 0x4
    _OPEN_EXISTING = 3
    _BACKUP_SEMANTICS = 0x02000000
    _OPEN_REPARSE_POINT = 0x00200000
    _SEQUENTIAL = 0x08000000
    _DIR_ACCESS = 0x1 | 0x80 | 0x00100000  # list directory, read attributes, synchronize
    _FILE_ACCESS = 0x1 | 0x80 | 0x00100000  # read data, read attributes, synchronize
    _LOOKUP_ACCESS = 0x80 | 0x00100000  # read attributes, synchronize: no content access
    _BASIC, _STANDARD, _TAG, _ID, _ID_EXTD_DIR, _ID_EXTD_DIR_RESTART = 0, 1, 9, 18, 19, 20

    def _windows_error(error: int) -> OSError:
        if error in (2, 3):
            return FileNotFoundError(error, "not found")
        if error == 5:
            return PermissionError(error, "access denied")
        return OSError(error, "file system error")


class _WindowsIO:
    """Handles opened without following reparse points; identity and listings from the handle."""

    def open_root(self, path: str) -> Any:
        return self._open(path, directory=True)

    def open_child(self, parent: Any, parent_path: str, name: str, directory: bool) -> Any:
        return self._open(os.path.join(parent_path, name), directory=directory)

    def _open(self, path: str, *, directory: bool) -> Any:
        flags = _OPEN_REPARSE_POINT | (_BACKUP_SEMANTICS if directory else _SEQUENTIAL)
        handle = _create(path, _DIR_ACCESS if directory else _FILE_ACCESS, _SHARE_ALL, None, _OPEN_EXISTING, flags,
                         None)
        if handle in (_INVALID, None):
            raise _windows_error(ctypes.get_last_error())
        return handle

    def lookup(self, parent: Any, parent_path: str, name: str) -> tuple[int, int, Optional[str]]:
        """The volume, file ID, and final path of the object the file system
        resolves ``name`` to in the folder, as it would for any open of that
        name. The object is opened for its attributes only, without following
        a reparse point, and closed again; none of its content is read."""
        handle = _create(os.path.join(parent_path, name), _LOOKUP_ACCESS, _SHARE_ALL, None, _OPEN_EXISTING,
                         _BACKUP_SEMANTICS | _OPEN_REPARSE_POINT, None)
        if handle in (_INVALID, None):
            raise _windows_error(ctypes.get_last_error())
        try:
            identity = _WindowsIO.identity(self, handle)
            return identity.volume, identity.file_id, _WindowsIO.final_path(self, handle)
        finally:
            _close(handle)

    def _query(self, handle: Any, kind: int, size: int) -> bytes:
        buffer = ctypes.create_string_buffer(size)
        if not _info(handle, kind, buffer, size):
            raise _windows_error(ctypes.get_last_error())
        return buffer.raw

    def identity(self, handle: Any) -> Identity:
        attributes, tag = struct.unpack_from("<II", self._query(handle, _TAG, 8))
        file_info = self._query(handle, _ID, 24)
        volume = struct.unpack_from("<Q", file_info)[0]
        file_id = int.from_bytes(file_info[8:24], "little")
        write_time = struct.unpack_from("<q", self._query(handle, _BASIC, 40), 16)[0]
        size = struct.unpack_from("<q", self._query(handle, _STANDARD, 24), 8)[0]
        return Identity(volume, file_id, attributes, tag if attributes & REPARSE_POINT else 0, size,
                        (write_time - 116444736000000000) * 100)

    def final_path(self, handle: Any) -> Optional[str]:
        buffer = ctypes.create_unicode_buffer(32768)
        length = _final(handle, buffer, 32768, 0)
        if length == 0 or length >= 32768:
            raise _windows_error(ctypes.get_last_error())
        text = buffer.value
        if text.startswith("\\\\?\\UNC\\"):
            raise ReadRefused("network path")
        return text[4:] if text.startswith("\\\\?\\") else text

    def entries(self, handle: Any) -> list[Entry]:
        found: list[Entry] = []
        size = 64 * 1024
        kind = _ID_EXTD_DIR_RESTART
        while True:
            buffer = ctypes.create_string_buffer(size)
            if not _info(handle, kind, buffer, size):
                error = ctypes.get_last_error()
                if error == 18:  # no more files
                    return found
                raise _windows_error(error)
            raw = buffer.raw
            offset = 0
            while True:
                following, = struct.unpack_from("<I", raw, offset)
                attributes, name_length, _ea, tag = struct.unpack_from("<IIII", raw, offset + 56)
                file_id = int.from_bytes(raw[offset + 72:offset + 88], "little")
                name = raw[offset + 88:offset + 88 + name_length].decode("utf-16-le")
                if name not in (".", ".."):
                    found.append(Entry(name, file_id, attributes, tag if attributes & REPARSE_POINT else 0))
                if following == 0:
                    break
                offset += following
            kind = _ID_EXTD_DIR

    def read(self, handle: Any, size: int) -> bytes:
        """The next bytes from the verified handle itself (ReadFile)."""
        buffer = ctypes.create_string_buffer(size)
        count = wintypes.DWORD(0)
        if not _readfile(handle, buffer, size, ctypes.byref(count), None):
            raise _windows_error(ctypes.get_last_error())
        return buffer.raw[:count.value]

    def close(self, handle: Any) -> None:
        _close(handle)

    def drive_type(self, anchor: str) -> int:
        return int(_drive(anchor))


class _PosixIO:
    """Descriptors opened with O_NOFOLLOW relative to the parent folder."""

    _NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
    _DIRECTORY = getattr(os, "O_DIRECTORY", 0)
    _CLOEXEC = getattr(os, "O_CLOEXEC", 0)

    def open_root(self, path: str) -> Any:
        return os.open(path, os.O_RDONLY | self._DIRECTORY | self._NOFOLLOW | self._CLOEXEC)

    def open_child(self, parent: Any, parent_path: str, name: str, directory: bool) -> Any:
        flags = os.O_RDONLY | self._NOFOLLOW | self._CLOEXEC | (self._DIRECTORY if directory else 0)
        return os.open(name, flags, dir_fd=parent)

    def lookup(self, parent: Any, parent_path: str, name: str) -> tuple[int, int, Optional[str]]:
        """The device and inode the name resolves to in the folder, without
        following a final symbolic link. POSIX has no final-path check."""
        info = os.lstat(name, dir_fd=parent)
        return info.st_dev, info.st_ino, None

    @staticmethod
    def _attributes(mode: int) -> int:
        if stat.S_ISLNK(mode):
            return REPARSE_POINT
        if stat.S_ISDIR(mode):
            return DIRECTORY
        return 0x20 if stat.S_ISREG(mode) else 0x40

    def identity(self, handle: Any) -> Identity:
        info = os.fstat(handle)
        return Identity(info.st_dev, info.st_ino, self._attributes(info.st_mode), 0, info.st_size, info.st_mtime_ns)

    def final_path(self, handle: Any) -> Optional[str]:
        return None

    def entries(self, handle: Any) -> list[Entry]:
        found = []
        with os.scandir(handle) as listing:
            for item in listing:
                info = item.stat(follow_symlinks=False)
                found.append(Entry(item.name, info.st_ino, self._attributes(info.st_mode)))
        return found

    def read(self, handle: Any, size: int) -> bytes:
        return os.read(handle, size)

    def close(self, handle: Any) -> None:
        os.close(handle)

    def drive_type(self, anchor: str) -> int:
        return 3


IO = _WindowsIO() if sys.platform == "win32" else _PosixIO()


# --- Verified folders and files -------------------------------------------------------------


def _same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


class Folder:
    """An opened, verified folder. Children are listed from this handle, and a
    child is used only if its opened handle matches the listed entry."""

    def __init__(self, path: str, handle: Any, identity: Identity) -> None:
        self.path = path
        self.handle = handle
        self.identity = identity
        self._closed = False

    @classmethod
    def open_root(cls, root: Any) -> "Folder":
        """Open the review folder itself. A missing folder raises
        ``FileNotFoundError``; one that exists but is not a folder raises
        ``NotADirectoryError``; anything else that cannot be verified raises
        ``ReadRefused``."""
        text = os.path.abspath(os.fspath(root))
        if text.startswith(("\\\\", "//")) or IO.drive_type(Path(text).anchor) not in LOCAL_DRIVE_TYPES:
            raise ReadRefused("not a local folder")
        try:
            handle = IO.open_root(text)
        except NotADirectoryError:
            raise
        except FileNotFoundError:
            raise
        except OSError as exc:
            if getattr(exc, "errno", None) == getattr(os, "ELOOP", -1):
                raise ReadRefused("link") from None
            raise ReadRefused("cannot be opened") from None
        try:
            identity = IO.identity(handle)
            if not identity.is_dir:
                raise NotADirectoryError(text)
            if not plain(identity.attributes):
                raise ReadRefused("not a plain folder")
            final = IO.final_path(handle)
            if final is not None and not _same_path(final, text):
                raise ReadRefused("redirected")
        except NotADirectoryError:
            IO.close(handle)
            raise
        except ReadRefused:
            IO.close(handle)
            raise
        except OSError:
            IO.close(handle)
            raise ReadRefused("identity unavailable") from None
        return cls(text, handle, identity)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            IO.close(self.handle)

    def __enter__(self) -> "Folder":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def object_id(self) -> RootId:
        """This folder's volume and file ID, from its own opened handle."""
        return RootId(self.identity.volume, self.identity.file_id)

    def entries(self) -> list[Entry]:
        """The children listed from this folder's handle, under the native
        names the file system stored. A listing that names the same child
        twice, with an identical name, is refused. Names that differ in any
        way are distinct entries, even where a case or Unicode folding would
        merge them."""
        try:
            found = IO.entries(self.handle)
        except OSError:
            raise ReadRefused("cannot be listed") from None
        if len({entry.name for entry in found}) != len(found):
            raise ReadRefused("repeated name")
        return found

    def find(self, name: str, listing: Optional[Sequence[Entry]] = None) -> Entry:
        """The listed entry that ``name`` refers to, under its stored spelling.

        ``listing`` is a listing already taken from this folder; without it
        the folder is listed now. An entry whose native name is exactly
        ``name`` is that entry. Otherwise the file system resolves ``name``
        by its own rules for this folder (on Windows, case-insensitively
        unless the folder is case-sensitive, and without following a reparse
        point), and the object it resolves to
        must be exactly one entry of the listing, on this folder's volume and
        directly in this folder. ``FileNotFoundError`` if the name resolves
        to nothing the listing holds; ``ReadRefused`` if the lookup fails
        otherwise or its result cannot be tied to one listed entry."""
        found = self.entries() if listing is None else list(listing)
        for entry in found:
            if entry.name == name:
                return entry
        try:
            volume, file_id, final = IO.lookup(self.handle, self.path, name)
        except (FileNotFoundError, NotADirectoryError):
            raise FileNotFoundError(name) from None
        except ReadRefused:
            raise
        except (OSError, ValueError):
            raise ReadRefused("cannot be looked up") from None
        if volume != self.identity.volume:
            raise ReadRefused("redirected")
        same_object = [entry for entry in found if entry.file_id == file_id]
        if not same_object:
            raise FileNotFoundError(name)  # not an object this listing holds
        if final is not None:
            parent, stored = os.path.split(final)
            if not _same_path(parent, self.path):
                raise ReadRefused("redirected")
            same_object = [entry for entry in same_object if entry.name == stored]
        if len(same_object) != 1:
            raise ReadRefused("lookup not tied to one entry")
        return same_object[0]

    def _open_child(self, entry: Entry, *, directory: bool) -> tuple[Any, Identity]:
        if not plain(entry.attributes) or entry.is_dir != directory:
            raise ReadRefused("not a plain entry")
        try:
            handle = IO.open_child(self.handle, self.path, entry.name, directory)
        except FileNotFoundError:
            raise ReadRefused("changed after listing") from None
        except OSError:
            raise ReadRefused("cannot be opened") from None
        try:
            identity = IO.identity(handle)
            if identity.file_id != entry.file_id or identity.volume != self.identity.volume:
                raise ReadRefused("changed after listing")
            if identity.is_dir != directory or not plain(identity.attributes):
                raise ReadRefused("not a plain entry")
            final = IO.final_path(handle)
            if final is not None and not _same_path(final, os.path.join(self.path, entry.name)):
                raise ReadRefused("redirected")
        except ReadRefused:
            IO.close(handle)
            raise
        except OSError:
            IO.close(handle)
            raise ReadRefused("identity unavailable") from None
        return handle, identity

    def open_folder(self, entry: Entry) -> "Folder":
        handle, identity = self._open_child(entry, directory=True)
        return Folder(os.path.join(self.path, entry.name), handle, identity)

    def consume(self, entry: Entry, sink: Callable[[bytes], None]) -> Identity:
        """Feed the verified file's bytes to ``sink`` and return the identity
        they were read from. The file must not change while it is read.

        ``ReadRefused``: refused before any content was read.
        ``ReadInterrupted``: a read failed after content access began.
        ``ReadInconsistent``: read to the end, but the final check failed."""
        handle, identity = self._open_child(entry, directory=False)
        total = 0
        try:
            while True:
                try:
                    chunk = IO.read(handle, CHUNK)
                except OSError:
                    raise ReadInterrupted("read failed", total) from None
                if not chunk:
                    break
                total += len(chunk)
                sink(chunk)
            try:
                after = IO.identity(handle)
            except OSError:
                raise ReadInconsistent("identity unavailable after reading", total) from None
        finally:
            IO.close(handle)
        if total != identity.size or (after.size, after.mtime_ns, after.file_id) != (
                identity.size, identity.mtime_ns, identity.file_id):
            raise ReadInconsistent("changed while read", total)
        return identity

    def read_file(self, entry: Entry) -> bytes:
        parts: list[bytes] = []
        self.consume(entry, parts.append)
        return b"".join(parts)

    def read_path(self, parts: Sequence[str]) -> bytes:
        """The bytes of the file at ``parts`` below this folder, verifying each
        folder on the way. A missing component raises ``FileNotFoundError``."""
        if not parts:
            raise FileNotFoundError("")
        folder: Folder = self
        opened: list[Folder] = []
        try:
            for name in parts[:-1]:
                folder = folder.open_folder(folder.find(name))
                opened.append(folder)
            return folder.read_file(folder.find(parts[-1]))
        finally:
            for item in reversed(opened):
                item.close()

    def walk(self, prefix: str = "",
             listing: Optional[Sequence[Entry]] = None) -> Iterator[tuple[str, "Folder", Entry]]:
        """Every file below this folder as (relative name, its folder, its
        entry), refusing at the first entry that is not plain. Relative names
        join the native names the file system listed. ``listing`` is this
        folder's own listing when the caller already took it."""
        for entry in sorted(self.entries() if listing is None else listing, key=lambda item: item.name):
            name = f"{prefix}{entry.name}"
            if not plain(entry.attributes):
                raise ReadRefused("not a plain entry")
            if entry.is_dir:
                with self.open_folder(entry) as child:
                    yield from child.walk(name + "/")
            else:
                yield name, self, entry


# --- Integrity manifests -------------------------------------------------------------------


class ManifestIncomplete(Exception):
    """A reading did not return exactly one completed result per file."""


class Manifest(dict):
    """``{relative name: (size, modification time, SHA-256)}`` for every file
    read below one verified folder. ``root`` is that folder's identity, taken
    from the handle every file was reached through. ``marker`` is the stored
    name of the marker file found in that folder, when one was asked for."""

    def __init__(self, root: RootId, rows: Any = (), marker: Optional[str] = None) -> None:
        super().__init__(rows)
        self.root = root
        self.marker = marker


@dataclass(frozen=True)
class Inventory:
    """The relative names of every file below one verified folder, that
    folder's identity, and the stored name of the marker file found in it,
    when one was asked for."""

    root: RootId
    names: frozenset[str]
    marker: Optional[str] = None


def _stored_marker(folder: Folder, marker: Optional[str], listing: Sequence[Entry]) -> Optional[str]:
    """The stored name of the plain file that ``marker`` refers to in
    ``folder`` (see ``Folder.find``), looked up in the same listing the pass
    walks. ``None`` if no marker was asked for, nothing answers to it, or it
    is a plain folder. A marker entry that is not plain is refused."""
    if marker is None:
        return None
    try:
        entry = folder.find(marker, listing)
    except FileNotFoundError:
        return None
    if not plain(entry.attributes):
        raise ReadRefused("marker not plain")
    return None if entry.is_dir else entry.name


def read_inventory(root: Any, marker: Optional[str] = None) -> Inventory:
    """Every file's relative name under ``root``, from verified listings, with
    the identity of the root they were listed from and, given ``marker``, the
    stored name of the marker file found in the root. A repeated name refuses
    the listing it appears in."""
    with Folder.open_root(root) as folder:
        listing = folder.entries()
        stored = _stored_marker(folder, marker, listing)
        return Inventory(folder.object_id, frozenset(name for name, _, _ in folder.walk(listing=listing)), stored)


def read_manifest(root: Any, marker: Optional[str] = None) -> Manifest:
    """Size, modification time, and SHA-256 for every file under ``root``,
    each taken from the same verified handle the bytes were read from, and,
    given ``marker``, the stored name of the marker file found in the root. A
    repeated name refuses its listing before any file in it is read twice."""
    with Folder.open_root(root) as folder:
        listing = folder.entries()
        manifest = Manifest(folder.object_id, marker=_stored_marker(folder, marker, listing))
        for name, parent, entry in folder.walk(listing=listing):
            digest = hashlib.sha256()
            identity = parent.consume(entry, digest.update)
            manifest[name] = (identity.size, identity.mtime_ns, digest.hexdigest())
    return manifest


def validate_manifest(manifest: Any, expected: set[str]) -> None:
    """Require exactly the expected names, each with an integer size and
    modification time and a complete lowercase SHA-256."""
    if not isinstance(manifest, Mapping) or set(manifest) != set(expected) or len(manifest) != len(expected):
        raise ManifestIncomplete("names differ")
    for name in expected:
        value = manifest[name]
        if not isinstance(value, (tuple, list)) or len(value) != 3:
            raise ManifestIncomplete("malformed row")
        size, mtime, digest = value
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ManifestIncomplete("size")
        if isinstance(mtime, bool) or not isinstance(mtime, int):
            raise ManifestIncomplete("modification time")
        if not isinstance(digest, str) or len(digest) != 64 or digest.strip("0123456789abcdef"):
            raise ManifestIncomplete("digest")
