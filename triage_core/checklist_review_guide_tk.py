"""Native operator guide and shared window for the CR-139 saved-run checks.

Double-clicking **Open TriageCore Review** starts the local launcher, which
calls ``run_guide(plan)``. The guide opens one Tk window that walks the
operator through each saved-run check one instruction at a time, with a
visible step count. **Choose review folder** opens a keyboard-operable folder
chooser inside the same window. **Open action timeline** mounts the existing
timeline views (``checklist_review_timeline_tk``) in that window, and **Back to
guide** returns to the same case, step, observations, and control. One Tk
root, one event loop, and one **Text size** control serve both views.

The launcher owns everything machine-specific and injects it through
``GuidePlan`` and ``OperatorHooks``: the case instructions, the candidate pin
and clean-tree check, the passive port-11434 check, local-drive and database
validation, and the integrity reading. The guards run in the background before
each case and before every new viewer or run-list opening. A guard that does
not pass shows its fixed reason with **Check again** and **Pause**. The guide
itself checks every folder's drive, parents, entry, and database file from
their own directory-entry metadata, never following a link or reparse point,
before browsing, marking, choosing, or reading it, and before handing it to the
launcher's validator. It checks again where each read happens: when a later
chooser page is shown, inside the fresh viewer before it loads the store, and
at every listing and file open during an integrity reading.

Only **Reopen in a fresh process** performs the restart check. It starts a new
viewer process (``--fresh-viewer``) at the same candidate and store, carries
the guided text size, hides the guide while that viewer is the one visible
window, and returns to the pending step when the viewer closes. The step can
be recorded **Passed** only after a viewer with a new process ID opened and
closed normally. A failed launch stays unverified.

Observations are explicit operator choices held in memory: **Passed**,
**Failed**, or **Not tested**, plus **Verified absent** for the later DC-03 run
once the separate run list has been opened. No result defaults to Passed, and
nothing appends a checklist decision. Each case compares the store's relative
file names, sizes, modification times, and SHA-256 digests before and after,
including on pause or close, and shows a mismatch or an incomplete comparison.
The handback shows only the candidate and run IDs, explicitly confirmed event
IDs, per-step outcomes, and integrity status.

The guide writes no file, setting, recent-folder list, log, or export, opens
no network connection, and never reads or writes the clipboard. The store is
opened only through the timeline's read-only loader.
"""

from __future__ import annotations

import json
import os
import queue
import stat
import subprocess
import sys
import threading
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import ttk
from typing import Any, Callable, Mapping, Optional, Sequence

import triage_core
from triage_core import checklist_review_readonly as readonly
from triage_core import checklist_review_timeline as timeline
from triage_core import checklist_review_timeline_tk as timeline_tk
from triage_core.checklist_review import ChecklistReviewError
from triage_core.checklist_review_store import DATABASE_NAME
from triage_core.checklist_review_timeline import ERROR_CODES, Navigator, StoreSnapshot
from triage_core.checklist_review_ui_scale import (
    BACKGROUND,
    DEFAULT_SIZE,
    FOCUS,
    PAPER,
    FlowRow,
    ScrollPage,
    TargetButton,
    TargetChoice,
    UiScale,
    WrapLabel,
    bind_ring,
    enable_dpi_awareness,
    install_page_behaviour,
    size_name,
)

TITLE = "TriageCore Review"
PASSED = "Passed"
FAILED = "Failed"
NOT_TESTED = "Not tested"
VERIFIED_ABSENT = "Verified absent"
NOT_RECORDED = "Not recorded (unverified)"
STEP_OBSERVE = "observe"
STEP_RESTART = "restart"
STEP_RUN_LIST = "run_list"
INTEGRITY_SAME = "no differences"
INTEGRITY_DIFFERENT = "differences found"
INTEGRITY_INCOMPLETE = "incomplete (the after reading did not complete)"
INTEGRITY_PENDING = "not yet compared (check in progress)"
FRESH_VIEWER_FLAG = "--fresh-viewer"
VIEWER_MODULE = "triage_core.checklist_review_guide_tk"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
REPLY_LIMIT = 4096
CONFIG_LIMIT = 65536
FOLDER_PAGE = 500
SHOW_MORE = "Show more folders"
_HIDDEN = 0x2
_SYSTEM = 0x4
_DIRECTORY = 0x10
_REPARSE = 0x400
LOCAL_DRIVE_TYPES = (2, 3, 6)  # removable, fixed, RAM disk
UNEXPECTED_FAILURE = "The local check could not complete. Its result is unverified."
NOT_LOCAL_FOLDER = "Select a folder on a local drive that is not a link, junction, or shortcut."
NOT_A_STORE_FOLDER = "Select the local folder containing checklist_review.sqlite3."
UNCHECKED_FOLDER = "This folder could not be checked. Select it again."


class Blocked(Exception):
    """A guard did not pass. ``reason`` is fixed, shareable text with no path,
    and ``code`` the closed reason code a store loader would report."""

    def __init__(self, reason: str, code: str = "store_unreadable") -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


@dataclass(frozen=True)
class GuideStep:
    label: str
    task: str
    kind: str = STEP_OBSERVE
    confirms: Optional[str] = None


@dataclass(frozen=True)
class GuideCase:
    case_id: str
    title: str
    run_id: str
    steps: tuple[GuideStep, ...]


def local_folder_roots() -> list[Path]:
    """The home folder, then every local fixed, removable, or RAM drive.
    Network drives are left out."""
    roots = [Path.home()]
    if sys.platform != "win32":
        return roots + [Path("/")]
    import ctypes
    import string

    mask = ctypes.windll.kernel32.GetLogicalDrives()
    for index, letter in enumerate(string.ascii_uppercase):
        drive = f"{letter}:\\"
        if mask >> index & 1 and ctypes.windll.kernel32.GetDriveTypeW(drive) in (2, 3, 6):
            roots.append(Path(drive))
    return roots


def viewer_command(python: Optional[str] = None) -> list[str]:
    """The fresh viewer's command line: isolated from environment variables
    and user site-packages, writing no bytecode."""
    return [python or sys.executable, "-E", "-s", "-B", "-m", VIEWER_MODULE, FRESH_VIEWER_FLAG]


def read_store_manifest(root: Any) -> Mapping[str, Any]:
    """The hashing pass of an integrity reading: the repository's verified
    reader, which also records the stored name of the database file that the
    read-only store would open in that folder."""
    return readonly.read_manifest(root, marker=DATABASE_NAME)


@dataclass(frozen=True)
class OperatorHooks:
    """The launcher's guarded callbacks. Guards raise ``Blocked``.

    ``read_integrity`` is the launcher's own pathname-based reader. It is
    accepted so the launcher's ``build_plan`` keeps working, but the guide's
    before and after readings are routed to ``integrity_reader``, the
    repository's verified reader (``read_store_manifest``), which reads every
    file through a checked handle. Tests replace ``integrity_reader`` with
    doubles."""

    candidate: str
    verify_pin: Callable[[], None]
    check_listener: Callable[[], None]
    validate_store: Callable[[Path], Path]
    viewer_cwd: Path
    read_integrity: Optional[Callable[[Path], Any]] = None
    integrity_reader: Callable[[Path], Mapping[str, Any]] = read_store_manifest
    viewer_command: Sequence[str] = field(default_factory=viewer_command)
    expected_origin: Optional[Path] = None
    folder_roots: Callable[[], Sequence[Path]] = local_folder_roots
    load_snapshot: Callable[[Any], StoreSnapshot] = timeline.load_snapshot
    viewer_timeout: float = 60.0


@dataclass(frozen=True)
class GuidePlan:
    title: str
    cases: tuple[GuideCase, ...]
    hooks: OperatorHooks


@dataclass
class CaseAttempt:
    """One attempt at one case, held in memory only."""

    case: GuideCase
    number: int
    before: Any
    step: int = 0
    results: dict[int, str] = field(default_factory=dict)
    status: str = "in progress"
    integrity: Optional[str] = None
    # The fixed reason an after reading did not complete, shown with the result.
    integrity_detail: str = ""
    restart_verified: bool = False
    restart_note: str = ""
    viewer_pids: list[int] = field(default_factory=list)
    run_list_opened: bool = False
    run_view: Optional[tuple[StoreSnapshot, Navigator]] = None
    # Fresh-viewer launches are numbered from 1. Only the latest launch can
    # make Passed available, and a saved restart result keeps the number of
    # the verified launch it was based on.
    launches: int = 0
    verified_launch: Optional[int] = None
    result_launch: dict[int, int] = field(default_factory=dict)
    # The verified launch (or None) when each restart-step result was saved.
    # The form preselects a saved result only for that same launch.
    saved_for_launch: dict[int, Optional[int]] = field(default_factory=dict)

    def result_text(self, number: int) -> Optional[str]:
        result = self.results.get(number)
        if result is not None and number in self.result_launch:
            return f"{result} (fresh viewer launch {self.result_launch[number]})"
        return result


# --- Local folders, checked from their own directory entries ---------------------------
#
# Python 3.12's os.lstat opens symbolic links and junctions without following
# them, but lets Windows resolve other kinds of reparse point. The checks here
# therefore read each path's directory entry instead (FindFirstFileExW, or
# GetFileAttributesW for a drive root), which reports the entry's attributes
# and reparse tag without opening or resolving its target. Any reparse point,
# of any kind, is refused, as are offline and recall-on-access cloud entries
# and attributes this module does not recognize.
#
# A folder is used only after its drive, every ancestor, and the folder itself
# have passed, and its database marker only after the folder has. The checks
# run again where each read happens: before a chooser page marks its rows,
# inside the fresh viewer before it loads the store, and during an integrity
# reading at every enumeration and every file opened.

# The same attribute rules as the verified reader in checklist_review_readonly.
_KNOWN_ATTRIBUTES = readonly.KNOWN_ATTRIBUTES
_REFUSED_ATTRIBUTES = readonly.REFUSED_ATTRIBUTES
# Fixed, path-free reasons for a reading that did not complete. Each says how
# far the reading got: refused before reading an entry, interrupted while
# reading a file, or read but not confirmed by the final checks.
INTEGRITY_REFUSED = ("The integrity reading met a link, a redirected or cloud file, or an entry that could not be "
                     "checked, and stopped before reading it.")
INTEGRITY_INTERRUPTED = ("The integrity reading was interrupted part way through reading a file, so the reading is "
                         "incomplete.")
INTEGRITY_CHANGED = ("The integrity reading read a file but could not confirm that it stayed the same while it was "
                     "read, so the reading is incomplete.")
INTEGRITY_UNCONFIRMED = ("The integrity reading read the review folder but could not confirm the result with a "
                         "second listing of the same folder, so the reading is incomplete.")
INTEGRITY_NO_DATABASE = "The integrity reading did not find checklist_review.sqlite3 in the review folder."
INTEGRITY_PARTIAL = ("The integrity reading did not return one complete result for every file in the review "
                        "folder.")


@dataclass(frozen=True)
class EntryInfo:
    """A path's own directory-entry metadata."""

    attributes: int
    reparse_tag: int = 0

    @property
    def is_dir(self) -> bool:
        return bool(self.attributes & _DIRECTORY)

    @property
    def plain(self) -> bool:
        """No reparse point of any kind, no cloud recall, and only recognized attributes."""
        return not self.attributes & _REFUSED_ATTRIBUTES and not self.attributes & ~_KNOWN_ATTRIBUTES

    @property
    def plain_dir(self) -> bool:
        return self.plain and self.is_dir

    @property
    def plain_file(self) -> bool:
        return self.plain and not self.is_dir


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _FileTime(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    class _FindData(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD), ("created", _FileTime), ("accessed", _FileTime),
            ("written", _FileTime), ("size_high", wintypes.DWORD), ("size_low", wintypes.DWORD),
            ("reserved0", wintypes.DWORD), ("reserved1", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260), ("short_name", wintypes.WCHAR * 14),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _find_first = _kernel32.FindFirstFileExW
    _find_first.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                            wintypes.DWORD]
    _find_first.restype = wintypes.HANDLE
    _find_close = _kernel32.FindClose
    _find_close.argtypes = [wintypes.HANDLE]
    _find_close.restype = wintypes.BOOL
    _get_attributes = _kernel32.GetFileAttributesW
    _get_attributes.argtypes = [wintypes.LPCWSTR]
    _get_attributes.restype = wintypes.DWORD
    _get_drive_type = _kernel32.GetDriveTypeW
    _get_drive_type.argtypes = [wintypes.LPCWSTR]
    _get_drive_type.restype = wintypes.UINT
    _INVALID_HANDLE = wintypes.HANDLE(-1).value


def _entry_metadata(path: Any) -> EntryInfo:
    """The entry's own attributes and reparse tag, read from its directory
    entry. The target of a link or other reparse point is never opened."""
    text = os.fspath(path)
    if sys.platform != "win32":
        info = os.lstat(text)  # POSIX lstat never follows the final component
        if stat.S_ISLNK(info.st_mode):
            return EntryInfo(_REPARSE)
        if stat.S_ISDIR(info.st_mode):
            return EntryInfo(_DIRECTORY)
        return EntryInfo(0x20 if stat.S_ISREG(info.st_mode) else 0x40)
    if any(character in text for character in "*?"):
        raise OSError("wildcards are not folder names")
    if Path(text) == Path(Path(text).anchor):
        attributes = _get_attributes(text)
        if attributes == 0xFFFFFFFF:
            raise OSError(ctypes.get_last_error(), "drive root metadata unavailable")
        return EntryInfo(int(attributes))
    data = _FindData()
    handle = _find_first(text, 1, ctypes.byref(data), 0, None, 0)  # FindExInfoBasic, FindExSearchNameMatch
    if handle == _INVALID_HANDLE or handle is None:
        error = ctypes.get_last_error()
        if error in (2, 3):
            raise FileNotFoundError(error, "entry not found")
        raise OSError(error, "entry metadata unavailable")
    _find_close(handle)
    attributes = int(data.attributes)
    return EntryInfo(attributes, int(data.reserved0) if attributes & _REPARSE else 0)


def _scandir(path: Any) -> Any:
    return os.scandir(path)


def _drive_type(anchor: str) -> int:
    if sys.platform != "win32":
        return 3
    return int(_get_drive_type(anchor))


def _components(path: Path) -> list[Path]:
    """The drive root, then each folder down to ``path``."""
    current = Path(path.anchor)
    found = [current]
    for part in path.parts[1:]:
        current = current / part
        found.append(current)
    return found


def check_local_folder(path: Any, *, marker: bool = False) -> Path:
    """Return ``path`` if it is a plain folder on a local drive whose drive,
    ancestors, and own entry have no reparse point, cloud recall, or
    unrecognized attribute, and, with ``marker``, whose database file passes
    the same check. Raise ``Blocked`` with fixed text otherwise. Hidden
    folders are allowed."""
    path = Path(path)
    text = str(path)
    if not path.is_absolute() or text.startswith(("\\\\", "//")) or any(part in (".", "..") for part in path.parts):
        raise Blocked(NOT_LOCAL_FOLDER)
    try:
        if _drive_type(path.anchor) not in LOCAL_DRIVE_TYPES:
            raise Blocked(NOT_LOCAL_FOLDER)
        for current in _components(path):
            if not _entry_metadata(current).plain_dir:
                raise Blocked(NOT_LOCAL_FOLDER)
        if marker and not _entry_metadata(path / DATABASE_NAME).plain_file:
            raise Blocked(NOT_A_STORE_FOLDER)
    except FileNotFoundError:
        raise Blocked(NOT_A_STORE_FOLDER if marker else UNCHECKED_FOLDER, "store_missing") from None
    except (OSError, ValueError):
        raise Blocked(UNCHECKED_FOLDER) from None
    return path


@dataclass(frozen=True)
class FolderEntry:
    path: Path
    hidden: bool
    link: bool


def list_folders(path: Path) -> list[FolderEntry]:
    """Every sub-folder of ``path``, sorted by name, from each entry's own
    metadata. Folders that are not plain are listed as links so they can be
    shown as unavailable. Operating-system folders that are both hidden and
    system are skipped. Call only after ``check_local_folder(path)`` passed."""
    found: list[FolderEntry] = []
    with _scandir(path) as entries:
        for entry in entries:
            try:
                info = _entry_metadata(entry.path)
            except OSError:
                continue
            if not info.is_dir or (info.attributes & _HIDDEN and info.attributes & _SYSTEM):
                continue
            found.append(FolderEntry(Path(entry.path), bool(info.attributes & _HIDDEN), not info.plain))
    found.sort(key=lambda item: (item.path.name.lower(), item.path.name))
    return found


def _has_marker(path: Path) -> bool:
    """Whether a folder already checked by ``check_local_folder`` holds a plain
    review database file. Reads the marker's own entry only."""
    try:
        return _entry_metadata(path / DATABASE_NAME).plain_file
    except OSError:
        return False


# --- Integrity readings ---------------------------------------------------------------
#
# Both readings of a check use the repository's verified reader
# (``checklist_review_readonly.read_manifest``). It opens the review folder,
# each folder below it, and each file as objects whose identity is checked,
# lists children from the opened folder, and hashes only bytes read from the
# verified file, taking the size and modification time from that same object.
# The launcher's pathname-based ``read_integrity`` callback keeps its place in
# ``OperatorHooks`` but no longer performs the reading.
#
# Each reading has two passes: the hashing pass, then a separate verified
# inventory. Each pass records the identity of the folder object it opened,
# and the two must be the same folder. Each pass also looks up the database
# file the way the read-only store does (``Folder.find``): the exact native
# name if listed, otherwise the entry the file system resolves the name to,
# under its stored spelling. Relative names are the native names listed, so
# two files whose names differ only under a case or Unicode folding stay two
# rows.


def read_store_integrity(root: Any, reader: Optional[Callable[[Path], Any]] = None) -> Mapping[str, Any]:
    """One integrity reading of the review folder: a complete manifest of
    every file's size, modification time, and SHA-256.

    The folder and its marker are checked first. The hashing pass then reads
    every file and reports the identity of the folder object it read below. A
    separate verified inventory of the folder lists the expected files and
    reports its own folder identity. The reading fails unless both passes
    report the same folder, both found the plain database file the store
    opens under the same stored spelling, and the hashing pass accounts for
    exactly the inventoried relative names, each with an integer size and
    modification time and a complete SHA-256. A listing that repeats a name
    fails either pass. Any failure raises ``Blocked`` with a fixed reason that
    says how far the reading got, so an incomplete reading can never compare
    as unchanged."""
    root = check_local_folder(root, marker=True)
    try:
        manifest = (reader or read_store_manifest)(root)
    except readonly.ReadInterrupted:
        raise Blocked(INTEGRITY_INTERRUPTED) from None
    except readonly.ReadInconsistent:
        raise Blocked(INTEGRITY_CHANGED) from None
    except (readonly.ReadRefused, FileNotFoundError, NotADirectoryError):
        raise Blocked(INTEGRITY_REFUSED) from None
    except (readonly.ManifestIncomplete, OSError):  # the reading stopped part way
        raise Blocked(INTEGRITY_PARTIAL) from None
    try:
        inventory = readonly.read_inventory(root, marker=DATABASE_NAME)
    except (readonly.ReadFailed, OSError):
        raise Blocked(INTEGRITY_UNCONFIRMED) from None
    bound = getattr(manifest, "root", None)
    if not isinstance(bound, readonly.RootId) or bound != inventory.root:
        raise Blocked(INTEGRITY_UNCONFIRMED)
    # The database file the store opens, under its stored spelling, as each
    # pass found it in its own listing of the folder.
    hashed, listed = getattr(manifest, "marker", None), inventory.marker
    if hashed is None or listed is None or listed not in inventory.names:
        raise Blocked(INTEGRITY_NO_DATABASE)
    if hashed != listed:
        raise Blocked(INTEGRITY_UNCONFIRMED)
    try:
        readonly.validate_manifest(manifest, inventory.names)  # so the manifest has the database row too
    except readonly.ManifestIncomplete:
        raise Blocked(INTEGRITY_PARTIAL) from None
    return readonly.Manifest(bound, manifest, marker=inventory.marker)


# --- Fresh viewer process -------------------------------------------------------------


def _parse_reply(line: bytes) -> Optional[dict]:
    try:
        value = json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


class FreshViewer:
    """One fresh viewer process for the restart check.

    The guide sends the store, run, and text size as one JSON line on the
    viewer's stdin, so they never appear on a command line. The viewer reports
    its process ID, size, run, and package directory when its window opens.
    When the window closes, it asks the guide to close stdin so its input
    thread can finish. The guide can also initiate closure by closing stdin."""

    def __init__(self, command: Sequence[str], cwd: Path, config: dict,
                 post: Callable[["FreshViewer", str, Any], None], *, timeout: float, launch: int = 0) -> None:
        self.command = list(command)
        self.cwd = Path(cwd)
        self.config = dict(config)
        self.post = post
        self.timeout = timeout
        self.launch = launch
        self.process: Optional[subprocess.Popen] = None
        self.info: Optional[dict] = None
        self.accepted = False
        self._closed = False

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            process = subprocess.Popen(
                self.command,
                cwd=str(self.cwd),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
        except (OSError, ValueError):
            self.post(self, "exit", None)
            return
        self.process = process
        try:
            process.stdin.write(json.dumps(self.config).encode("utf-8") + b"\n")
            process.stdin.flush()
        except (OSError, ValueError):
            pass
        if self._closed:
            self._close_stdin()
        box: list[bytes] = []
        reader = threading.Thread(target=lambda: box.append(process.stdout.readline(REPLY_LIMIT)), daemon=True)
        reader.start()
        reader.join(self.timeout)
        self.info = _parse_reply(box[0]) if box else None
        if self.info is None or self.info.get("ready") is not True:
            self._stop(process)
            self.post(self, "exit", process.returncode)
            return
        self.post(self, "ready", self.info)
        # A title-bar close finishes Tk while the viewer is still reading stdin.
        # Release the reader before waiting for the interpreter to exit.
        notice = process.stdout.readline(REPLY_LIMIT)
        if notice and _parse_reply(notice) != {"closing": True}:
            self._stop(process)
            self.post(self, "exit", None)
            return
        self._close_stdin()
        code = process.wait()
        self.post(self, "exit", code)

    def _stop(self, process: subprocess.Popen) -> None:
        self._close_stdin()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _close_stdin(self) -> None:
        process = self.process
        if process is not None and process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass

    def close(self) -> None:
        """Ask the viewer to close."""
        self._closed = True
        self._close_stdin()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def error_code(self) -> Optional[str]:
        code = self.info.get("error") if self.info else None
        return code if code in ERROR_CODES else None


def fresh_viewer_main(stdin: Any = None, stdout: Any = None) -> int:
    """Child side of **Reopen in a fresh process**: open the standalone
    timeline on the requested run at the carried size, report readiness, and
    close when the guide closes stdin or the operator closes the window."""
    stdin = stdin if stdin is not None else getattr(sys.stdin, "buffer", None)
    stdout = stdout if stdout is not None else getattr(sys.stdout, "buffer", None)
    if stdin is None or stdout is None:
        return 2

    def reply(payload: dict) -> None:
        try:
            stdout.write(json.dumps(payload).encode("utf-8") + b"\n")
            stdout.flush()
        except (OSError, ValueError):
            pass

    try:
        config = json.loads(stdin.readline(CONFIG_LIMIT).decode("utf-8"))
        store, run, size = config["store"], config["run"], size_name(config["size"])
        if not isinstance(store, str) or not isinstance(run, str):
            raise TypeError
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        reply({"ready": False})
        return 2
    try:
        # Checked here, immediately before the store is read, even though the
        # guide checked the same folder before starting this process.
        check_local_folder(store, marker=True)
    except Blocked as exc:
        reply({"ready": False, "error": exc.code})
        return 1
    try:
        snapshot = timeline.load_snapshot(store)
        navigator = Navigator.enter(snapshot, run_id=run)
    except ChecklistReviewError as exc:
        reply({"ready": False, "error": exc.reason_code})
        return 1
    closing = threading.Event()

    def watch() -> None:
        try:
            while stdin.read(1024):
                pass
        except (OSError, ValueError):
            pass
        closing.set()

    watcher = threading.Thread(target=watch, daemon=True)

    def ready(window: timeline_tk.TimelineWindow) -> None:
        root = window.root
        root.deiconify()
        root.lift()
        root.focus_force()
        reply({
            "ready": True,
            "pid": os.getpid(),
            "size": window.scale.size,
            "body_px": window.scale.body_px,
            "run": navigator.run_id,
            "origin": str(Path(triage_core.__file__).resolve().parent),
        })
        watcher.start()

        def poll() -> None:
            if closing.is_set():
                try:
                    root.destroy()
                except tk.TclError:
                    pass
                return
            root.after(100, poll)

        root.after(100, poll)

    try:
        return timeline_tk.launch(snapshot, navigator, size=size, on_ready=ready)
    except ChecklistReviewError as exc:
        reply({"ready": False, "error": exc.reason_code})
        return 1
    finally:
        if watcher.is_alive():
            reply({"closing": True})
            watcher.join()


# --- The guide window -------------------------------------------------------------------


def _create_root() -> tk.Tk:
    return tk.Tk()


def run_guide(plan: GuidePlan, *, size: str = DEFAULT_SIZE) -> int:
    """Open the guide and run until it closes. Raises ``ChecklistReviewError``
    with ``timeline_display_unavailable`` if Tk cannot open a window."""
    enable_dpi_awareness()
    try:
        root = _create_root()
    except tk.TclError:
        raise ChecklistReviewError("timeline_display_unavailable") from None
    guide: Optional[ReviewGuide] = None
    try:
        try:
            guide = ReviewGuide(root, plan, size=size)
        except tk.TclError:
            raise ChecklistReviewError("timeline_display_unavailable") from None
        root.mainloop()
    finally:
        if guide is not None:
            guide.shutdown()
        try:
            root.destroy()
        except tk.TclError:
            pass
    return 0


class ReviewGuide:
    """The operator guide, its folder chooser, and the mounted timeline."""

    POLL_MS = 50

    def __init__(self, root: tk.Tk, plan: GuidePlan, *, size: str = DEFAULT_SIZE) -> None:
        self.root = root
        self.plan = plan
        self.hooks = plan.hooks
        self.scale = UiScale(root, size)
        self.store: Optional[Path] = None
        self.attempts: list[CaseAttempt] = []
        self.active: Optional[CaseAttempt] = None
        self.view = "guide"
        self.page_name = ""
        self.timeline: Optional[timeline_tk.TimelineWindow] = None
        self.viewer: Optional[FreshViewer] = None
        self._viewer_attempt: Optional[CaseAttempt] = None
        self._initiator: Optional[tk.Widget] = None
        self._events: queue.Queue = queue.Queue()
        self._job: Optional[object] = None
        # The after reading of an ending attempt has its own slot: Pause, which
        # cancels ordinary background checks, cannot cancel it.
        self._comparison: Optional[object] = None
        self.comparing: Optional[CaseAttempt] = None
        self._close_requested = False
        self._chooser_paths: dict[str, Path] = {}
        self._chooser_unavailable: set[str] = set()
        self._chooser_more: dict[str, tuple[str, list[FolderEntry], int]] = {}
        self._pages: dict[str, ttk.Frame] = {}
        self._poll_id: Optional[str] = None
        self._alive = True

        scale = self.scale
        root.title(TITLE)
        root.configure(bg=BACKGROUND)
        root.report_callback_exception = self._callback_error
        root.protocol("WM_DELETE_WINDOW", self.request_close)
        screen_w = root.winfo_screenwidth() / scale.factor
        screen_h = root.winfo_screenheight() / scale.factor
        width = max(900, min(timeline_tk.STANDALONE_WINDOW[0], screen_w - 60))
        height = max(560, min(timeline_tk.STANDALONE_WINDOW[1], screen_h - 90))
        root.geometry(f"{scale.px(width)}x{scale.px(height)}")
        root.minsize(*scale.min_window())
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        bar = ttk.Frame(root, padding=(scale.px(12), scale.px(8)))
        bar.grid(row=0, column=0, sticky="ew")
        bar.columnconfigure(0, weight=1)
        self.toolbar = FlowRow(bar, scale)
        self.toolbar.grid(row=0, column=0, sticky="ew")
        self.size_control = self.toolbar.add(scale.size_control(self.toolbar))
        self.back_to_guide_button = self.toolbar.add(
            scale.button(self.toolbar, "Back to guide", self.back_to_guide, primary=True), visible=False
        )
        self.toolbar_record_button = self.toolbar.add(
            scale.button(self.toolbar, "Record observation", self.record_from_timeline), visible=False
        )
        self.status = WrapLabel(root, scale, text="", style="Error.TLabel")
        self.status.grid(row=1, column=0, sticky="ew", padx=scale.px(12))
        self.status.grid_remove()

        self.page = ScrollPage(root, scale)
        self.page.grid(row=2, column=0, sticky="nsew")
        install_page_behaviour(root, self.page)
        self.timeline_frame = ttk.Frame(self.page.inner)
        self.timeline_frame.columnconfigure(0, weight=1)
        self.timeline_frame.rowconfigure(0, weight=1)

        self._build_start()
        self._build_chooser()
        self._build_checks()
        self._build_busy()
        self._build_blocked()
        self._build_step()
        self._build_observe()
        self._build_handback()
        root.bind("<Escape>", self._on_escape, add="+")
        self.page.canvas.bind("<Configure>", lambda _e: self._fit_chooser(), add="+")
        scale.subscribe(self._fit_chooser)
        self._poll_id = root.after(self.POLL_MS, self._poll)
        self.startup()

    # --- Building blocks ----------------------------------------------------------------

    def _page(self, name: str) -> ttk.Frame:
        frame = ttk.Frame(self.page.inner, padding=self.scale.px(16))
        frame.columnconfigure(0, weight=1)
        self._pages[name] = frame
        return frame

    def _text(self, parent: tk.Misc, row: int, text: str = "", style: str = "TLabel", pady: int = 6) -> WrapLabel:
        label = WrapLabel(parent, self.scale, text=text, style=style)
        label.grid(row=row, column=0, sticky="ew", pady=(self.scale.px(pady), 0))
        return label

    def _actions(self, parent: tk.Misc, row: int) -> FlowRow:
        actions = FlowRow(parent, self.scale)
        actions.grid(row=row, column=0, sticky="ew", pady=(self.scale.px(14), 0))
        return actions

    def _build_start(self) -> None:
        page = self._page("start")
        short = self.hooks.candidate[:7]
        self._text(page, 0, f"Candidate {short} · read-only saved-run checks", "Muted.TLabel", 0)
        self._text(page, 1, self.plan.title, "Heading.TLabel")
        self._text(
            page,
            2,
            "Choose the local review folder that holds checklist_review.sqlite3. Keep Ollama stopped. "
            "Each check opens its saved run read-only and compares the folder's files before and after.",
        )
        actions = self._actions(page, 3)
        self.choose_button = actions.add(self.scale.button(actions, "Choose review folder", self.choose_folder,
                                                           primary=True))
        self.start_close_button = actions.add(self.scale.button(actions, "Close", self.close))

    def _build_chooser(self) -> None:
        scale = self.scale
        page = self._page("chooser")
        page.rowconfigure(2, weight=1)
        self._text(page, 0, "Choose review folder", "Heading.TLabel", 0)
        self._text(
            page,
            1,
            "Select the local folder that contains checklist_review.sqlite3. Up and Down move, Right opens a "
            "folder, Left closes it, and Enter chooses the focused folder. On a Show more folders row, Enter "
            "or Space shows the next folders. Links and network folders are not available. Nothing is remembered.",
        )
        ring = scale.ring(page)
        ring.grid(row=2, column=0, sticky="new", pady=(scale.px(10), 0))
        ring.columnconfigure(0, weight=1)
        tree = ttk.Treeview(ring, columns=("note",), show="tree", selectmode="browse", height=4)
        tree.column("#0", width=scale.px(520), stretch=True, anchor="w")
        tree.column("note", width=scale.px(360), stretch=True, anchor="w")
        vertical = ttk.Scrollbar(ring, orient="vertical", command=tree.yview, takefocus=0)
        horizontal = ttk.Scrollbar(ring, orient="horizontal", command=tree.xview, takefocus=0)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        bind_ring(ring, tree)
        tree.bind("<<TreeviewOpen>>", self._chooser_open)
        for sequence in ("<Return>", "<KP_Enter>"):
            tree.bind(sequence, self._chooser_enter)
        tree.bind("<Key-space>", self._chooser_space)
        tree.bind("<ButtonRelease-1>", self._chooser_click, add="+")
        for sequence, move in (("<Home>", "home"), ("<End>", "end"), ("<Prior>", "page-up"), ("<Next>", "page-down")):
            tree.bind(sequence, lambda _e, move=move: self._chooser_move(move))
        self.chooser_tree = tree
        self.chooser_status = self._text(page, 3, "", "Error.TLabel")
        actions = self._actions(page, 4)
        self.use_folder_button = actions.add(scale.button(actions, "Use this folder", self.chooser_use, primary=True))
        self.chooser_cancel_button = actions.add(scale.button(actions, "Cancel", self.chooser_cancel))

    def _build_checks(self) -> None:
        page = self._page("checks")
        self._text(page, 0, "Select a check", "Heading.TLabel", 0)
        self._text(
            page,
            1,
            "Review folder selected. It contains checklist_review.sqlite3. Each check takes its own before "
            "and after reading of the folder.",
        )
        self.case_labels: dict[str, WrapLabel] = {}
        self.case_buttons: dict[str, TargetButton] = {}
        row = 2
        for case in self.plan.cases:
            self.case_labels[case.case_id] = self._text(page, row, "", "Bold.TLabel", 12)
            actions = self._actions(page, row + 1)
            actions.grid_configure(pady=(self.scale.px(4), 0))
            self.case_buttons[case.case_id] = actions.add(
                self.scale.button(actions, f"Start {case.title}", lambda case=case: self.start_case(case),
                                  primary=True)
            )
            row += 2
        actions = self._actions(page, row)
        self.show_handback_button = actions.add(self.scale.button(actions, "Show handback", self.show_handback))
        self.other_folder_button = actions.add(self.scale.button(actions, "Choose another folder", self.choose_folder))
        self.checks_close_button = actions.add(self.scale.button(actions, "Close", self.close))

    def _build_busy(self) -> None:
        page = self._page("busy")
        self.busy_heading = self._text(page, 0, "", "Heading.TLabel", 0)
        self.busy_text = self._text(page, 1, "")
        actions = self._actions(page, 2)
        self.busy_pause_button = actions.add(self.scale.button(actions, "Pause", self.pause))

    def _build_blocked(self) -> None:
        page = self._page("blocked")
        self._text(page, 0, "This check did not pass", "Heading.TLabel", 0)
        self.blocked_reason = self._text(page, 1, "", "Error.TLabel")
        self._text(page, 2, "Nothing was opened. Fix the cause, then check again, or pause.")
        actions = self._actions(page, 3)
        self.check_again_button = actions.add(self.scale.button(actions, "Check again", self._check_again,
                                                                primary=True))
        self.blocked_pause_button = actions.add(self.scale.button(actions, "Pause", self.pause))
        self._retry: Optional[Callable[[], None]] = None

    def _build_step(self) -> None:
        scale = self.scale
        page = self._page("step")
        self.step_kicker = self._text(page, 0, "", "Muted.TLabel", 0)
        self.step_heading = self._text(page, 1, "", "Heading.TLabel")
        self.step_task = self._text(page, 2, "")
        self.step_run = self._text(page, 3, "", "Notice.TLabel", 10)
        self.step_result = self._text(page, 4, "", "Bold.TLabel", 10)
        self.step_note = self._text(page, 5, "")
        actions = self._actions(page, 6)
        self.restart_button = actions.add(scale.button(actions, "Reopen in a fresh process", self.reopen_fresh,
                                                       primary=True), visible=False)
        self.run_list_button = actions.add(scale.button(actions, "Open run list", self.open_run_list, primary=True),
                                           visible=False)
        self.timeline_button = actions.add(scale.button(actions, "Open action timeline", self.open_timeline,
                                                        primary=True))
        self.record_button = actions.add(scale.button(actions, "Record observation", self.show_observe))
        self.previous_button = actions.add(scale.button(actions, "Previous step", self.previous_step))
        self.next_button = actions.add(scale.button(actions, "Next step", self.next_step))
        self.pause_button = actions.add(scale.button(actions, "Pause check", self.pause))
        self.step_actions = actions
        self._text(page, 7, "Your progress", "Bold.TLabel", 16)
        self.step_progress = self._text(page, 8, "")

    def _build_observe(self) -> None:
        scale = self.scale
        page = self._page("observe")
        self.observe_kicker = self._text(page, 0, "", "Muted.TLabel", 0)
        self._text(page, 1, "Record your observation", "Heading.TLabel")
        self.observe_question = self._text(page, 2, "")
        self.observe_note = self._text(page, 3, "")
        self._text(page, 4, "Your result", "Bold.TLabel", 12)
        choices = ttk.Frame(page)
        choices.grid(row=5, column=0, sticky="ew", pady=(scale.px(6), 0))
        choices.columnconfigure(0, weight=1)
        self.observe_var = tk.StringVar(self.root, value="")
        self.choices: dict[str, TargetChoice] = {}
        for row, value in enumerate((PASSED, FAILED, NOT_TESTED, VERIFIED_ABSENT)):
            choice = scale.choice(choices, value, self.observe_var, value)
            choice.grid(row=row, column=0, sticky="ew", pady=(0, scale.px(6)))
            self.choices[value] = choice
        self.observe_var.trace_add("write", lambda *_a: self.observe_error.configure(text=""))
        self.observe_error = self._text(page, 6, "", "Error.TLabel")
        actions = self._actions(page, 7)
        self.save_button = actions.add(scale.button(actions, "Save result", self.save_observation, primary=True))
        self.observe_back_button = actions.add(scale.button(actions, "Back to step", self.back_to_step))

    def _build_handback(self) -> None:
        scale = self.scale
        page = self._page("handback")
        page.rowconfigure(3, weight=1)
        self.handback_heading = self._text(page, 0, "", "Heading.TLabel", 0)
        self.handback_reason = self._text(page, 1, "")
        self.handback_integrity = self._text(page, 2, "", "Bold.TLabel", 10)
        self.handback_text = tk.Text(
            page,
            wrap="word",
            width=20,
            height=8,
            font="TkTextFont",
            exportselection=False,
            takefocus=1,
            highlightthickness=scale.ring_px,
            highlightcolor=FOCUS,
            highlightbackground=BACKGROUND,
            relief="flat",
            bg=PAPER,
            padx=scale.px(8),
            pady=scale.px(6),
        )
        self.handback_text.grid(row=3, column=0, sticky="nsew", pady=(scale.px(10), 0))
        self.handback_text.configure(state="disabled")
        self._text(page, 4, "The handback carries IDs, step results, and the integrity result only. The folder "
                            "path and evidence stay on this computer.", "Muted.TLabel", 8)
        actions = self._actions(page, 5)
        self.handback_back_button = actions.add(scale.button(actions, "Back to checks", self._handback_back,
                                                             primary=True))
        self.handback_close_button = actions.add(scale.button(actions, "Close", self.close))

    # --- Page switching ----------------------------------------------------------------

    def _show(self, name: str, focus: Optional[tk.Widget] = None) -> None:
        if self.timeline is not None:
            self.timeline.hide()
        self.timeline_frame.grid_remove()
        for frame in self._pages.values():
            frame.grid_remove()
        self._pages[name].grid(row=0, column=0, sticky="nsew")
        self.page_name = name
        self.view = "guide"
        self.toolbar.set_visible(self.back_to_guide_button, False)
        self.toolbar.set_visible(self.toolbar_record_button, False)
        self.root.title(TITLE)
        self.page.to_top()
        self.page.schedule()
        if focus is not None:
            focus.focus_set()

    def _set_status(self, text: str) -> None:
        self.status.configure(text=text)
        if text:
            self.status.grid()
        else:
            self.status.grid_remove()

    def _callback_error(self, kind: Any, exc: BaseException, traceback: Any) -> None:
        timeline_tk._report_callback_error(kind, exc, traceback)
        self._set_status(
            f"An action could not complete ({timeline_tk.callback_code(exc)}). Recorded results are kept. "
            "Check the current step again."
        )

    # --- Background work ----------------------------------------------------------------

    def _poll(self) -> None:
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            if event[0] == "job":
                _, token, outcome, value, done, failed = event
                if token is self._job:
                    self._job = None
                    (done if outcome == "ok" else failed)(value)
                elif token is self._comparison:
                    self._comparison = None
                    (done if outcome == "ok" else failed)(value)
            elif event[0] == "viewer":
                _, viewer, kind, payload = event
                self._on_viewer(viewer, kind, payload)
        if self._alive:
            self._poll_id = self.root.after(self.POLL_MS, self._poll)

    def _run_job(self, work: Callable[[], Any], done: Callable[[Any], None], failed: Callable[[str], None], *,
                 comparison: bool = False) -> None:
        token = object()
        if comparison:
            self._comparison = token
        else:
            self._job = token

        def worker() -> None:
            try:
                outcome = ("ok", work())
            except Blocked as exc:
                outcome = ("blocked", exc.reason)
            except ChecklistReviewError as exc:
                outcome = ("blocked", f"The review folder could not be opened ({exc.reason_code}).")
            except Exception:  # noqa: BLE001 - any failure is reported with fixed text only
                outcome = ("blocked", UNEXPECTED_FAILURE)
            self._events.put(("job", token, outcome[0], outcome[1], done, failed))

        threading.Thread(target=worker, daemon=True).start()

    def _show_busy(self, heading: str, text: str, *, pausable: bool = True) -> None:
        self.busy_heading.configure(text=heading)
        self.busy_text.configure(text=text)
        self.busy_pause_button.configure(state="normal" if pausable else "disabled")
        self._show("busy", focus=self.busy_pause_button)

    def _guard(self, heading: str, then: Callable[[Any], None], prepare: Optional[Callable[[], Any]] = None, *,
               listener: bool = True) -> None:
        """Run the pin and clean-tree check, the passive listener check, and
        store validation in the background, then ``prepare`` there too, then
        ``then`` on the Tk thread with its result. The chosen folder is checked
        again, without following links, before the launcher's validator or any
        store read sees it."""
        store = self.store
        hooks = self.hooks

        def work() -> Any:
            hooks.verify_pin()
            if listener:
                hooks.check_listener()
            if store is not None:
                check_local_folder(store, marker=True)
                hooks.validate_store(store)
            return prepare() if prepare is not None else None

        def blocked(reason: str) -> None:
            self._retry = lambda: self._guard(heading, then, prepare, listener=listener)
            self.blocked_reason.configure(text=reason)
            self._show("blocked", focus=self.check_again_button)

        text = "Checking the candidate pin and the clean worktree"
        text += ", and that nothing listens on port 11434." if listener else "."
        self._show_busy(heading, text)
        self._run_job(work, then, blocked)

    def _check_again(self) -> None:
        if self._retry is not None:
            self._retry()

    # --- Start and folder choice --------------------------------------------------------

    def startup(self) -> None:
        self._guard("Starting TriageCore Review", lambda _r: self._show("start", focus=self.choose_button),
                    listener=False)

    def choose_folder(self) -> None:
        self.chooser_status.configure(text="")
        self._chooser_fill()
        self._show("chooser", focus=self.chooser_tree)
        self._fit_chooser()

    def _fit_chooser(self) -> None:
        if not self._alive:
            return
        scale = self.scale
        try:
            viewport = self.page.viewport_height()
        except tk.TclError:
            return
        reserve = (scale.heading.metrics("linespace") + 4 * scale.body.metrics("linespace")
                   + scale.target_px + scale.px(90))
        rows = max(3, int((viewport - reserve) // max(1, scale.target_px)))
        if int(self.chooser_tree.cget("height")) != rows:
            self.chooser_tree.configure(height=rows)

    def _chooser_fill(self) -> None:
        tree = self.chooser_tree
        self._chooser_clear()
        try:
            roots = list(self.hooks.folder_roots())
        except OSError:
            roots = []
        for root in roots:
            try:
                check_local_folder(root)
            except Blocked:
                # Shown so the operator knows why it cannot be used; never
                # opened, marked, or selected.
                self._chooser_add_unavailable("", Path(root), str(root), "not a local folder or a link: unavailable")
                continue
            self._chooser_add("", Path(root), str(root), "")
        children = tree.get_children()
        if children:
            tree.focus(children[0])
            tree.selection_set(children[0])

    def _chooser_add(self, parent: str, path: Path, label: str, note: str) -> str:
        """A folder whose entry and ancestors have been checked; only now is
        its database marker read, and only from the marker's own entry."""
        notes = [note] if note else []
        if _has_marker(path):
            notes.insert(0, f"review folder ({DATABASE_NAME})")
        iid = self.chooser_tree.insert(parent, "end", text=label, values=(", ".join(notes),))
        self._chooser_paths[iid] = path
        self.chooser_tree.insert(iid, "end", text="Opening…", tags=("placeholder",))
        return iid

    def _chooser_add_unavailable(self, parent: str, path: Path, label: str, note: str) -> str:
        iid = self.chooser_tree.insert(parent, "end", text=label, values=(note,), tags=("unavailable",))
        self._chooser_unavailable.add(iid)
        return iid

    def _chooser_open(self, _event: Any = None) -> None:
        tree = self.chooser_tree
        iid = tree.focus()
        children = tree.get_children(iid)
        if not children or "placeholder" not in tree.item(children[0], "tags"):
            return
        tree.delete(*children)
        path = self._chooser_paths.get(iid)
        if path is None:
            return
        try:
            check_local_folder(path)
            folders = list_folders(path)
        except (Blocked, OSError):
            tree.insert(iid, "end", text="(this folder cannot be opened)", tags=("empty",))
            return
        if not folders:
            tree.insert(iid, "end", text="(no folders here)", tags=("empty",))
            return
        self._chooser_page(iid, folders, 0)

    def _chooser_page(self, parent: str, folders: list[FolderEntry], start: int) -> Optional[str]:
        """Add folders ``start`` to ``start + FOLDER_PAGE`` of the folder's full
        sorted listing under ``parent``, then a **Show more folders** row with
        the absolute position and original total if any remain. Returns the
        first row added.

        The parent folder and each row's own entry are checked again now,
        before any row's database marker is read, so a page shown later never
        relies on what an earlier page found."""
        tree = self.chooser_tree
        parent_path = self._chooser_paths.get(parent)
        try:
            if parent_path is None:
                raise Blocked(UNCHECKED_FOLDER)
            check_local_folder(parent_path)
        except Blocked:
            tree.insert(parent, "end", text="(this folder can no longer be opened)", tags=("empty",))
            return None
        first = None
        page = folders[start:start + FOLDER_PAGE]
        for entry in page:
            try:
                info: Optional[EntryInfo] = _entry_metadata(entry.path)
            except OSError:
                info = None
            name = entry.path.name
            if info is None:
                iid = self._chooser_add_unavailable(parent, entry.path, name, "cannot be checked: unavailable")
            elif info.attributes & _REPARSE:
                iid = self._chooser_add_unavailable(parent, entry.path, name, "link: unavailable")
            elif not info.plain:
                iid = self._chooser_add_unavailable(parent, entry.path, name, "not a plain local folder: unavailable")
            elif not info.is_dir:
                iid = self._chooser_add_unavailable(parent, entry.path, name, "no longer a folder: unavailable")
            else:
                iid = self._chooser_add(parent, entry.path, name, "hidden" if info.attributes & _HIDDEN else "")
            first = first or iid
        shown = start + len(page)
        if shown < len(folders):
            more = tree.insert(parent, "end", text=f"{SHOW_MORE} ({shown + 1} to "
                               f"{min(shown + FOLDER_PAGE, len(folders))} of {len(folders)})", tags=("more",))
            self._chooser_more[more] = (parent, folders, shown)
        return first

    def chooser_show_more(self, iid: Optional[str] = None) -> bool:
        """Replace a **Show more folders** row with the next page and focus its
        first folder. Showing folders never selects one."""
        tree = self.chooser_tree
        iid = iid or tree.focus()
        if iid not in self._chooser_more:
            return False
        parent, folders, shown = self._chooser_more.pop(iid)
        tree.delete(iid)
        first = self._chooser_page(parent, folders, shown)
        if first is not None:
            tree.focus(first)
            tree.selection_set(first)
            tree.see(first)
        self.chooser_status.configure(text="")
        return True

    def _chooser_enter(self, _event: Any = None) -> str:
        if not self.chooser_show_more():
            self.chooser_use()
        return "break"

    def _chooser_space(self, _event: Any = None) -> Optional[str]:
        return "break" if self.chooser_show_more() else None

    def _chooser_move(self, move: str) -> str:
        """Home, End, Page Up, and Page Down move the focused row through the
        rows currently shown, as Up and Down do one row at a time."""
        tree = self.chooser_tree
        rows: list[str] = []

        def walk(parent: str) -> None:
            for iid in tree.get_children(parent):
                rows.append(iid)
                if tree.item(iid, "open"):
                    walk(iid)

        walk("")
        if not rows:
            return "break"
        current = tree.focus()
        index = rows.index(current) if current in rows else 0
        page = max(1, int(tree.cget("height")) - 1)
        index = {"home": 0, "end": len(rows) - 1, "page-up": index - page, "page-down": index + page}[move]
        target = rows[max(0, min(len(rows) - 1, index))]
        tree.focus(target)
        tree.selection_set(target)
        tree.see(target)
        return "break"

    def _chooser_click(self, event: Any) -> None:
        row = self.chooser_tree.identify_row(event.y)
        if row in self._chooser_more:
            self.chooser_tree.focus(row)
            self.chooser_show_more(row)

    def _chooser_clear(self) -> None:
        self.chooser_tree.delete(*self.chooser_tree.get_children())
        self._chooser_paths.clear()
        self._chooser_unavailable.clear()
        self._chooser_more.clear()

    def chooser_use(self) -> None:
        iid = self.chooser_tree.focus()
        if iid in self._chooser_unavailable:
            self.chooser_status.configure(text=NOT_LOCAL_FOLDER)
            return
        path = self._chooser_paths.get(iid)
        if path is None:
            self.chooser_status.configure(text="Select a folder first.")
            return
        try:
            check_local_folder(path, marker=True)
            store = Path(self.hooks.validate_store(path))
        except Blocked as exc:
            self.chooser_status.configure(text=exc.reason)
            return
        self.store = store
        self._chooser_clear()
        self.show_checks()

    def chooser_cancel(self) -> None:
        self._chooser_clear()
        if self.store is None:
            self._show_handback("Paused", "Paused before a review folder was selected. Nothing was opened.")
        else:
            self.show_checks()

    def show_checks(self, focus: Optional[tk.Widget] = None) -> None:
        for case in self.plan.cases:
            attempts = [attempt for attempt in self.attempts if attempt.case.case_id == case.case_id]
            if not attempts:
                state = "not started"
            else:
                last = attempts[-1]
                state = f"attempt {last.number} {last.status}, store integrity {last.integrity or INTEGRITY_PENDING}"
            self.case_labels[case.case_id].configure(text=f"{case.title} · {state}")
            self.case_buttons[case.case_id].configure(
                text=f"Start {case.title}" + (" again" if attempts else "")
            )
        first = self.case_buttons[self.plan.cases[0].case_id] if self.plan.cases else self.checks_close_button
        self._show("checks", focus=focus or first)

    # --- Cases and steps -----------------------------------------------------------------

    def start_case(self, case: GuideCase) -> None:
        store = self.store
        if store is None:
            return
        self._guard(
            f"Starting the {case.title}",
            lambda before: self._begin_case(case, before),
            lambda: read_store_integrity(store, self.hooks.integrity_reader),
        )

    def _begin_case(self, case: GuideCase, before: Any) -> None:
        number = 1 + sum(1 for attempt in self.attempts if attempt.case.case_id == case.case_id)
        attempt = CaseAttempt(case=case, number=number, before=before)
        self.attempts.append(attempt)
        self.active = attempt
        self.show_step()

    def _step(self) -> GuideStep:
        attempt = self.active
        assert attempt is not None
        return attempt.case.steps[attempt.step]

    def _primary_action(self) -> TargetButton:
        kind = self._step().kind
        if kind == STEP_RESTART:
            return self.restart_button
        if kind == STEP_RUN_LIST:
            return self.run_list_button
        return self.timeline_button

    def show_step(self, focus: Optional[tk.Widget] = None) -> None:
        attempt = self.active
        if attempt is None:
            self.show_checks()
            return
        case, index = attempt.case, attempt.step
        step = case.steps[index]
        total = len(case.steps)
        self.step_kicker.configure(text=f"{case.title} · Step {index + 1} of {total}")
        self.step_heading.configure(text=step.label)
        self.step_task.configure(text=step.task)
        self.step_run.configure(text=f"Saved run {case.run_id}")
        recorded = attempt.result_text(index + 1)
        self.step_result.configure(text=f"Your result: {recorded or 'not recorded yet'}")
        if step.kind == STEP_RESTART:
            note = attempt.restart_note or (
                "Fresh viewer: not opened yet. Passed becomes available after a fresh viewer process opens "
                "and closes."
            )
        elif step.kind == STEP_RUN_LIST:
            note = ("Run list: opened. Passed and Verified absent are available." if attempt.run_list_opened
                    else "Run list: not opened yet. Passed and Verified absent become available after you open it.")
        else:
            note = ""
        self.step_note.configure(text=note)
        actions = self.step_actions
        actions.set_visible(self.restart_button, step.kind == STEP_RESTART)
        actions.set_visible(self.run_list_button, step.kind == STEP_RUN_LIST)
        UiScale.set_primary(self.timeline_button, step.kind == STEP_OBSERVE)
        actions.set_visible(self.previous_button, index > 0)
        self.next_button.configure(text="Finish check" if index == total - 1 else "Next step")
        actions.refresh()
        self.step_progress.configure(text="\n".join(
            f"{number}. {item.label}: {attempt.result_text(number) or 'not recorded yet'}"
            + ("   ← current step" if number == index + 1 else "")
            for number, item in enumerate(case.steps, 1)
        ))
        self._show("step", focus=focus or self._primary_action())

    def previous_step(self) -> None:
        if self.active is not None and self.active.step > 0:
            self.active.step -= 1
            self.show_step()

    def next_step(self) -> None:
        attempt = self.active
        if attempt is None:
            return
        if attempt.step < len(attempt.case.steps) - 1:
            attempt.step += 1
            self.show_step()
        else:
            self._end_attempt("finished", "The check finished.")

    # --- Observations -------------------------------------------------------------------

    def allowed_results(self, attempt: CaseAttempt, step: GuideStep) -> tuple[list[str], set[str]]:
        """The results offered for a step, and which of them can be chosen now."""
        offered = [PASSED, FAILED, NOT_TESTED]
        if step.kind == STEP_RUN_LIST:
            offered.append(VERIFIED_ABSENT)
        enabled = set(offered)
        if step.kind == STEP_RESTART and not attempt.restart_verified:
            enabled.discard(PASSED)
        if step.kind == STEP_RUN_LIST and not attempt.run_list_opened:
            enabled -= {PASSED, VERIFIED_ABSENT}
        return offered, enabled

    def show_observe(self) -> None:
        attempt = self.active
        if attempt is None:
            return
        step = self._step()
        number = attempt.step + 1
        offered, enabled = self.allowed_results(attempt, step)
        self.observe_kicker.configure(
            text=f"{attempt.case.title} · Step {number} of {len(attempt.case.steps)}"
        )
        self.observe_question.configure(text=f"{step.label}. {step.task}")
        notes = []
        if step.kind == STEP_RESTART and not attempt.restart_verified:
            notes.append("Passed needs a fresh viewer process that opened and closed. Use Reopen in a fresh process "
                         "first.")
        if step.kind == STEP_RUN_LIST and not attempt.run_list_opened:
            notes.append("Passed and Verified absent need the separate run list. Use Open run list first.")
        previous = attempt.results.get(number, "")
        if step.kind == STEP_RESTART and number in attempt.results and (
                attempt.saved_for_launch.get(number) != attempt.verified_launch):
            # An answer saved for another launch is kept, credited to that
            # launch, but is not offered as this launch's answer.
            previous = ""
            launch = attempt.verified_launch
            if launch is not None:
                notes.append(f"Your saved result, {attempt.result_text(number)}, is kept unless you choose and save "
                             f"a result for fresh viewer launch {launch}.")
        self.observe_note.configure(text=" ".join(notes))
        self.observe_var.set(previous if previous in enabled else "")
        for value, choice in self.choices.items():
            if value in offered:
                choice.grid()
            else:
                choice.grid_remove()
            choice.configure(state="normal" if value in enabled else "disabled")
        self.observe_error.configure(text="")
        first = next((self.choices[value] for value in offered if value in enabled), self.save_button)
        selected = self.choices.get(self.observe_var.get())
        self._show("observe", focus=selected or first)

    def save_observation(self) -> None:
        attempt = self.active
        if attempt is None:
            return
        step = self._step()
        _, enabled = self.allowed_results(attempt, step)
        value = self.observe_var.get()
        if value not in enabled:
            self.observe_error.configure(text="Choose one result before saving.")
            first = next((choice for name, choice in self.choices.items() if name in enabled), None)
            if first is not None:
                first.focus_set()
            return
        number = attempt.step + 1
        attempt.results[number] = value
        if step.kind == STEP_RESTART:
            # Only this explicit save credits the launch verified now.
            attempt.saved_for_launch[number] = attempt.verified_launch
            if value == PASSED:
                attempt.result_launch[number] = attempt.verified_launch or 0
            else:
                attempt.result_launch.pop(number, None)
        if attempt.step < len(attempt.case.steps) - 1:
            attempt.step += 1
            self.show_step()
        else:
            self.show_step(focus=self.next_button)

    def back_to_step(self) -> None:
        self.show_step(focus=self.record_button)

    # --- Evidence in the same window -------------------------------------------------------

    def _timeline_title(self, text: str) -> None:
        self.root.title(f"{TITLE} · {text}")

    def _mount(self, snapshot: StoreSnapshot, navigator: Navigator, initiator: tk.Widget) -> None:
        self._initiator = initiator
        for frame in self._pages.values():
            frame.grid_remove()
        self.timeline_frame.grid(row=0, column=0, sticky="nsew")
        self.view = "timeline"
        self.page_name = "timeline"
        self.toolbar.set_visible(self.back_to_guide_button, True)
        self.toolbar.set_visible(self.toolbar_record_button, self.active is not None)
        self.page.to_top()
        if self.timeline is None:
            self.timeline = timeline_tk.TimelineWindow(
                self.root, snapshot, navigator, scale=self.scale, page=self.page, container=self.timeline_frame,
                set_title=self._timeline_title,
            )
        else:
            self.timeline.show(snapshot, navigator)
        self.page.schedule()

    def open_timeline(self) -> None:
        attempt = self.active
        store = self.store
        if attempt is None or store is None:
            return
        hooks = self.hooks

        def prepare() -> tuple[StoreSnapshot, Navigator]:
            if attempt.run_view is not None:
                return attempt.run_view
            snapshot = hooks.load_snapshot(store)
            return snapshot, Navigator.enter(snapshot, run_id=attempt.case.run_id)

        def then(view: tuple[StoreSnapshot, Navigator]) -> None:
            attempt.run_view = view
            self._mount(view[0], view[1], self.timeline_button)

        self._guard("Opening the action timeline", then, prepare)

    def open_run_list(self) -> None:
        attempt = self.active
        store = self.store
        if attempt is None or store is None:
            return
        hooks = self.hooks

        def prepare() -> tuple[StoreSnapshot, Navigator]:
            snapshot = hooks.load_snapshot(store)
            return snapshot, Navigator(snapshot)

        def then(view: tuple[StoreSnapshot, Navigator]) -> None:
            self._mount(view[0], view[1], self.run_list_button)
            attempt.run_list_opened = True

        self._guard("Opening the run list", then, prepare)

    def back_to_guide(self) -> None:
        """Return to the same case, step, observations, and initiating control."""
        if self.active is None:
            self.show_checks()
            return
        self.show_step(focus=self._initiator)

    def record_from_timeline(self) -> None:
        self._initiator = self.record_button
        self.show_observe()

    # --- Restart in a fresh process -----------------------------------------------------

    def reopen_fresh(self) -> None:
        """Start a new launch. Passed stops being available now, before the
        guards run, and returns only if this launch opens and closes normally."""
        attempt = self.active
        if attempt is None or self.store is None:
            return
        attempt.launches += 1
        launch = attempt.launches
        attempt.restart_verified = False
        attempt.verified_launch = None
        attempt.restart_note = (
            f"Fresh viewer launch {launch} has not opened and closed yet. Passed is unavailable until it does."
        )
        self._guard("Opening a fresh viewer", lambda _r: self._launch_viewer(attempt, launch))

    def _launch_viewer(self, attempt: CaseAttempt, launch: int) -> None:
        if launch != attempt.launches or self.active is not attempt:
            return
        config = {"store": str(self.store), "run": attempt.case.run_id, "size": self.scale.size}
        viewer = FreshViewer(
            self.hooks.viewer_command, self.hooks.viewer_cwd, config,
            lambda source, kind, payload: self._events.put(("viewer", source, kind, payload)),
            timeout=self.hooks.viewer_timeout,
            launch=launch,
        )
        self.viewer = viewer
        self._viewer_attempt = attempt
        self._show_busy(
            "Opening a fresh viewer process",
            "The guide hides while the new viewer is open. Close that viewer to return to this step.",
        )
        viewer.start()

    def _accepts(self, viewer: FreshViewer, info: dict) -> bool:
        pid = info.get("pid")
        seen = {pid for attempt in self.attempts for pid in attempt.viewer_pids}
        if not isinstance(pid, int) or pid <= 0 or pid == os.getpid() or pid in seen:
            return False
        if info.get("size") != viewer.config["size"] or info.get("run") != viewer.config["run"]:
            return False
        expected = self.hooks.expected_origin
        if expected is not None:
            try:
                return Path(str(info.get("origin", ""))).resolve() == Path(expected).resolve()
            except OSError:
                return False
        return True

    def _on_viewer(self, viewer: FreshViewer, kind: str, payload: Any) -> None:
        if viewer is not self.viewer:
            return
        attempt = self._viewer_attempt
        if kind == "ready":
            if viewer.closed:
                return  # paused or closed while the viewer started; it closes itself
            if self._accepts(viewer, payload):
                viewer.accepted = True
                self.root.withdraw()
            else:
                viewer.close()
            return
        self.viewer = None
        self._viewer_attempt = None
        if self._alive:
            self.root.deiconify()
            self.root.lift()
        if attempt is None:
            return
        latest = viewer.launch == attempt.launches
        if latest and viewer.accepted and payload == 0 and viewer.info is not None:
            attempt.restart_verified = True
            attempt.verified_launch = viewer.launch
            attempt.viewer_pids.append(int(viewer.info["pid"]))
            attempt.restart_note = (
                f"Fresh viewer launch {viewer.launch} opened at text size {self.scale.var.get()} and closed. "
                "Record what you observed."
            )
        elif latest:
            attempt.restart_verified = False
            attempt.verified_launch = None
            code = viewer.error_code
            if viewer.accepted:
                outcome = "opened but did not close cleanly"
            else:
                outcome = f"did not open ({code})" if code else "did not open"
            attempt.restart_note = (
                f"Fresh viewer launch {viewer.launch} {outcome}. "
                "This step stays unverified until a new fresh viewer opens and closes."
            )
        if self.active is attempt and self._alive:
            self.show_step(focus=self.restart_button)

    # --- Pause, finish, close, and handback ---------------------------------------------

    def pause(self) -> None:
        if self.comparing is not None:
            return  # the after reading is running; its result is shown next
        self._job = None
        if self.active is not None:
            self._end_attempt("paused", "The check was paused.")
        elif self.store is not None:
            self.show_checks()
        else:
            self._show_handback("Paused", "Paused before a review folder was selected. Nothing was opened.")

    def _end_attempt(self, status: str, reason: str) -> None:
        """End the active attempt with exactly one after reading. Until its
        result is on screen, Pause does nothing and closing the window only
        notes the request; the handback then needs a close action of its own."""
        if self.comparing is not None:
            return
        attempt = self.active
        store = self.store
        if attempt is None or store is None:
            self._show_handback("Paused", reason)
            return
        if self.viewer is not None:
            self.viewer.close()
        self._job = None  # an ordinary background check must not replace this page
        attempt.status = status
        self.active = None
        self.comparing = attempt
        heading = "Check finished" if status == "finished" else "Check paused"

        def show(result: str, detail: str = "") -> None:
            attempt.integrity = result
            attempt.integrity_detail = detail
            self.comparing = None
            if self._alive:
                self._show_handback(heading, reason)

        def read() -> Any:
            return read_store_integrity(store, self.hooks.integrity_reader)

        self._show_busy("Comparing the review folder", "Reading the folder again and comparing it with the "
                                                        "reading taken when the check started. The result is "
                                                        "shown before the guide can close.", pausable=False)
        self._run_job(read, lambda after: show(INTEGRITY_SAME if after == attempt.before else INTEGRITY_DIFFERENT),
                      lambda failure: show(INTEGRITY_INCOMPLETE, failure), comparison=True)

    def handback_lines(self) -> list[str]:
        lines = ["--- CR-139 handback ---", f"Candidate {self.hooks.candidate}"]
        if not self.attempts:
            lines.append("No check was started.")
        for attempt in self.attempts:
            case = attempt.case
            lines.append(f"{case.case_id} requested run {case.run_id} (attempt {attempt.number}, {attempt.status})")
            for number, step in enumerate(case.steps, 1):
                lines.append(f"Step {number} {step.label}: {attempt.result_text(number) or NOT_RECORDED}")
            for number, step in enumerate(case.steps, 1):
                if step.confirms and attempt.results.get(number) == PASSED:
                    lines.append(f"Step {number} confirmed ID {step.confirms}")
            lines.append(f"Store integrity: {attempt.integrity or INTEGRITY_PENDING}")
        lines.append("--- End handback ---")
        return lines

    def handback_text_value(self) -> str:
        return self.handback_text.get("1.0", "end-1c")

    def show_handback(self) -> None:
        self._show_handback("Handback", "Results so far, for every check in this session.")

    def _show_handback(self, heading: str, reason: str) -> None:
        self.handback_heading.configure(text=heading)
        self.handback_reason.configure(text=reason)
        latest = self.attempts[-1] if self.attempts else None
        if latest is None:
            integrity, style = "Store integrity: no reading was taken.", "Bold.TLabel"
        else:
            value = latest.integrity or INTEGRITY_PENDING
            integrity = f"Store integrity for {latest.case.case_id}: {value}"
            if latest.integrity == INTEGRITY_INCOMPLETE and latest.integrity_detail:
                integrity += f". {latest.integrity_detail}"
            style = "Bold.TLabel" if value == INTEGRITY_SAME else "Error.TLabel"
        self.handback_integrity.configure(text=integrity, style=style)
        text = self.handback_text
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.insert("1.0", "\n".join(self.handback_lines()))
        text.configure(state="disabled")
        self.handback_back_button.configure(text="Back to checks" if self.store is not None else "Start again")
        if self._close_requested:
            self.handback_reason.configure(text=reason + " Select Close to close the guide.")
        self._show("handback", focus=self.handback_back_button if not self._close_requested
                   else self.handback_close_button)

    def _handback_back(self) -> None:
        self._close_requested = False
        if self.store is not None:
            self.show_checks()
        else:
            self._show("start", focus=self.choose_button)

    def request_close(self) -> None:
        """Window close. During a check, end it and show the integrity result
        first. While the after reading runs, the request is only noted: the
        handback stays until a close action after it is shown."""
        if self.comparing is not None:
            self._close_requested = True
            self.busy_text.configure(text="Reading the folder again and comparing it with the reading taken when "
                                          "the check started. The guide closes only after you see the result.")
            return
        if self.active is None:
            self.close()
            return
        self._close_requested = True
        self._end_attempt("paused", "The window was closed during the check.")

    def close(self) -> None:
        self.shutdown()
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def shutdown(self) -> None:
        self._alive = False
        self._job = None
        if self.viewer is not None:
            self.viewer.close()
        if self._poll_id is not None:
            try:
                self.root.after_cancel(self._poll_id)
            except tk.TclError:
                pass
            self._poll_id = None

    def _on_escape(self, _event: Any = None) -> Optional[str]:
        if self.page_name == "chooser":
            self.chooser_cancel()
            return "break"
        if self.page_name == "observe":
            self.back_to_step()
            return "break"
        return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == [FRESH_VIEWER_FLAG]:
        return fresh_viewer_main()
    if sys.stderr is not None:
        sys.stderr.write(f"usage: python -m {VIEWER_MODULE} {FRESH_VIEWER_FLAG}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
