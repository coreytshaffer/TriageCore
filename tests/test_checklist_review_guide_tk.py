"""CR-139 checks for the native operator guide and its shared window.

These drive the real guide, folder chooser, mounted timeline, and fresh viewer
process with generated pointer and key events, through an injected fixture
plan whose review folder is a disposable offline store holding TL-02S (TL-02
with twelve superseding reviews), TL-03S, and TL-03OK. Nothing reads or copies
a private store. The guards are test doubles that can be made to block; the
fresh viewer is a real child process of this interpreter.

The checks skip with a recorded reason when ``tkinter`` cannot be imported,
when Tk cannot open a display, or (for the keyboard checks only) when the test
window cannot take keyboard focus. The clipboard checks use the test-owned
clipboard from ``test_checklist_review_timeline_tk``.
"""

import ast
import contextlib
import dataclasses
import gc
import hashlib
import io
import json
import os
import pathlib
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

tk = pytest.importorskip("tkinter", reason="timeline_display_unavailable: tkinter is not importable")

sys.path.insert(0, str(Path(__file__).parent))
from test_checklist_review_timeline import (  # noqa: E402
    CASE_SENTINEL,
    DC02_RUN,
    DC03_OK_RUN,
    DC03_STOP_RUN,
    NOTE_SENTINEL,
    PROJECT_ROOT,
    SEALED_REASON,
    SEALED_REPLY,
    TL03OK_REPLY,
    OfflineModel,
    add_review,
    add_run,
    connection_attempts,  # noqa: F401 - shared fixture
    new_store,
    no_store_writes,  # noqa: F401 - shared fixture
    store_snapshot,
)
from test_checklist_review_timeline_tk import (  # noqa: E402
    INSTALL_TEST_CLIPBOARD,
    REMOVE_TEST_CLIPBOARD,
    IsolatedClipboard,
    focused_widget,
    focused_windows_button,
    fully_visible,
    pointer_at,
    press,
    pump,
    tcl_standard_channels,  # noqa: F401 - shared module fixture
)

from triage_core import checklist_review as cr  # noqa: E402
from triage_core import checklist_review_guide_tk as guide  # noqa: E402
from triage_core import checklist_review_local as local  # noqa: E402
from triage_core import checklist_review_timeline as tl  # noqa: E402
from triage_core import checklist_review_timeline_tk as tkview  # noqa: E402
from triage_core import checklist_review_ui_scale as ui  # noqa: E402
from triage_core.checklist_review_store import DATABASE_NAME  # noqa: E402

try:  # the verified reader and its I/O doubles; absent from parents before CR-139's read-path correction
    from triage_core import checklist_review_readonly as readonly  # noqa: E402
    from test_checklist_review_store import REPARSE, UNKNOWN, IODouble, PathnameReads  # noqa: E402
except ImportError:
    readonly = IODouble = PathnameReads = None
    REPARSE, UNKNOWN = 0x400, 0x10000000

DPI_MODE = ui.enable_dpi_awareness()
CANDIDATE = "c139" * 10
KEYPAD_ENTER = "keypad-enter"
NOT_A_STORE = "Select the local folder containing checklist_review.sqlite3."
GUIDE_MODULES = (
    PROJECT_ROOT / "triage_core" / "checklist_review_guide_tk.py",
    PROJECT_ROOT / "triage_core" / "checklist_review_ui_scale.py",
)


# --- Fixture review folder, plan, and guards -----------------------------------------------


def build_review_folder(parent: Path) -> dict:
    """One disposable review folder: TL-02S, TL-03S, and TL-03OK."""
    parent.mkdir(parents=True)
    store = new_store(parent / "review-folder")
    dc02 = add_run(store, "DC-02", OfflineModel(SEALED_REPLY, label="offline fixture TL-02", refers_to=DC02_RUN))
    model = dc02["events"][("model", "result")]
    humans = [add_review(store, dc02["run_id"], model.event_id)]
    for number in range(12):
        humans.append(add_review(store, dc02["run_id"], model.event_id, supersedes=humans[-1].event_id,
                                 note=f"Fixture superseding review {number + 1}."))
    stop = add_run(store, "DC-03", OfflineModel(
        None, label="offline fixture TL-03S", refers_to=DC03_STOP_RUN,
        preflight=local.PreflightResult("stopped", "tags_invalid_response", "observed"),
    ))
    ok = add_run(store, "DC-03", OfflineModel(TL03OK_REPLY, label="offline fixture TL-03OK", refers_to=DC03_OK_RUN))
    (parent / "not-a-review-folder").mkdir()
    return {"parent": parent, "store": store, "dc02": dc02, "model": model, "humans": humans, "stop": stop, "ok": ok}


class Guards:
    """Test doubles for the launcher's guards. Each can be made to block.

    ``gate`` holds an integrity reading until the test releases it, and
    ``refused`` lists folders whose validator, reader, or loader must never be
    called: such a call is recorded in ``violations`` and refused."""

    def __init__(self):
        self.pin = None
        self.listener = None
        self.integrity_error = False
        self.calls = []
        self.gate = threading.Event()
        self.gate.set()
        self.held = threading.Event()
        self.refused = []
        self.violations = []

    def _refuse(self, name, path):
        target = os.path.normcase(os.path.abspath(str(path)))
        for refused in self.refused:
            base = os.path.normcase(os.path.abspath(str(refused)))
            if target == base or target.startswith(base + os.sep):
                self.violations.append(f"{name}: {path}")
                raise PermissionError("refused by the test")

    def load_snapshot(self, path):
        self.calls.append("load")
        self._refuse("load_snapshot", path)
        return tl.load_snapshot(path)

    def verify_pin(self):
        self.calls.append("pin")
        if self.pin:
            raise guide.Blocked(self.pin)

    def check_listener(self):
        self.calls.append("listener")
        if self.listener:
            raise guide.Blocked(self.listener)

    def validate_store(self, path):
        self.calls.append("store")
        self._refuse("validate_store", path)
        path = Path(path)
        if not (path / DATABASE_NAME).is_file():
            raise guide.Blocked(NOT_A_STORE)
        return path

    def _integrity(self, path, read):
        self.calls.append("integrity")
        self._refuse("read_integrity", path)
        if not self.gate.is_set():
            self.held.set()
            assert self.gate.wait(90), "the test never released the held reading"
        if self.integrity_error:
            raise OSError("fixture: the integrity reading failed")
        return read(Path(path))

    def read_integrity(self, path):
        """The launcher's callback shape (``read_integrity=snapshot``)."""
        return self._integrity(path, store_snapshot)

    def integrity_reader(self, path):
        """The verified reading seam, around the repository reader."""
        return self._integrity(path, verified_manifest)


def verified_manifest(path):
    """The guide's own hashing pass: the repository's verified reader, which
    also reports the database file it found (``read_store_manifest``, or the
    plain reader on parents that predate it)."""
    return (getattr(guide, "read_store_manifest", None) or readonly.read_manifest)(path)


def hook_fields():
    return {item.name for item in dataclasses.fields(guide.OperatorHooks)}


def make_plan(folder: dict, guards: Guards, **hooks) -> guide.GuidePlan:
    """The launcher's two cases, pointed at the fixture runs."""
    human = folder["humans"][-1].event_id
    model = folder["model"].event_id
    preflight = folder["stop"]["events"][("model", "preflight")].event_id
    step = guide.GuideStep
    dc02 = guide.GuideCase("DC-02", "DC-02 correction check", folder["dc02"]["run_id"], (
        step("Saved human decision", "Verify the saved human decision.", confirms=human),
        step("Based on and Back", "Follow Based on to the model event.", confirms=model),
        step("Source evidence", "Inspect the header and the whole register."),
        step("Pinned details", "Preview another row while details stay open."),
        step("Human correction", "Open the human review and its note."),
        step("Restart", "Reopen in a fresh process and compare.", guide.STEP_RESTART),
        step("D5 Windows touch", "Tap to open and close details."),
    ))
    dc03 = guide.GuideCase("DC-03", "DC-03 preflight-stop check", folder["stop"]["run_id"], (
        step("Stopped attempt", "The decision is none."),
        step("Four saved rows", "Verify the four rows in order.", confirms=preflight),
        step("Preflight evidence", "Verify the saved reason and none observed."),
        step("Restart", "Reopen in a fresh process and compare.", guide.STEP_RESTART),
        step("Later DC-03", "Open the run list and look for the later run.", guide.STEP_RUN_LIST,
             confirms=folder["ok"]["run_id"]),
    ))
    options = dict(
        candidate=CANDIDATE,
        verify_pin=guards.verify_pin,
        check_listener=guards.check_listener,
        validate_store=guards.validate_store,
        read_integrity=guards.read_integrity,
        load_snapshot=guards.load_snapshot,
        viewer_cwd=PROJECT_ROOT,
        viewer_command=guide.viewer_command(sys.executable),
        expected_origin=PROJECT_ROOT / "triage_core",
        folder_roots=lambda: [folder["parent"]],
        viewer_timeout=90.0,
    )
    if "integrity_reader" in hook_fields():
        options["integrity_reader"] = guards.integrity_reader
    options.update(hooks)
    fields = hook_fields()
    return guide.GuidePlan("CR-139 saved-run checks", (dc02, dc03),
                           guide.OperatorHooks(**{name: value for name, value in options.items() if name in fields}))


def launcher_shaped_plan(folder, guards, reader, **hooks):
    """The hooks exactly as the staged launcher's ``build_plan`` builds them:
    ``read_integrity=<its reader>`` and no other integrity seam."""
    plan = make_plan(folder, guards, read_integrity=reader, **hooks)
    if "integrity_reader" in hook_fields():
        defaults = guide.OperatorHooks.__dataclass_fields__["integrity_reader"].default
        plan = guide.GuidePlan(plan.title, plan.cases, dataclasses.replace(plan.hooks, integrity_reader=defaults))
    return plan


def plan_with_reader(folder, guards, reader, **hooks):
    """A plan whose integrity readings come from ``reader``: the verified seam
    where it exists, otherwise the launcher callback the parent reads with."""
    if "integrity_reader" in hook_fields():
        return make_plan(folder, guards, integrity_reader=reader, **hooks)
    return make_plan(folder, guards, read_integrity=reader, **hooks)


@pytest.fixture
def root():
    gc.collect()
    try:
        window_root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"timeline_display_unavailable: Tk could not open a display ({type(exc).__name__}: {exc})")
    yield window_root
    with contextlib.suppress(tk.TclError):
        window_root.destroy()


@pytest.fixture
def folder(tmp_path):
    return build_review_folder(tmp_path / "folders")


@pytest.fixture
def guards():
    return Guards()


@pytest.fixture
def isolated_clipboard(root):
    root.tk.eval(INSTALL_TEST_CLIPBOARD)
    yield IsolatedClipboard(root)
    with contextlib.suppress(tk.TclError):
        root.tk.eval(REMOVE_TEST_CLIPBOARD)


def wait_until(root, predicate, timeout=90.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pump(root)
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for the guide")


def open_guide(root, plan) -> guide.ReviewGuide:
    window = guide.ReviewGuide(root, plan)
    wait_until(root, lambda: window.page_name in ("start", "blocked"))
    return window


def choose(window, folder, name="review-folder"):
    window.choose_button.invoke()
    pump(window.root)
    tree = window.chooser_tree
    top = tree.get_children()[0]
    tree.focus(top)
    tree.item(top, open=True)
    tree.event_generate("<<TreeviewOpen>>")
    pump(window.root)
    target = next(iid for iid in tree.get_children(top) if tree.item(iid, "text") == name)
    tree.focus(target)
    tree.selection_set(target)
    window.use_folder_button.invoke()
    pump(window.root)


def start(window, case_id):
    window.case_buttons[case_id].invoke()
    wait_until(window.root, lambda: window.page_name == "step")


def mount(window, button):
    button.invoke()
    wait_until(window.root, lambda: window.page_name == "timeline")


def record(window, value):
    window.record_button.invoke()
    pump(window.root)
    window.choices[value].invoke()
    window.save_button.invoke()
    pump(window.root)


def require_keyboard_focus(root, widget):
    root.deiconify()
    root.lift()
    widget.focus_force()
    pump(root)
    if root.focus_get() is not widget:
        pytest.skip("keyboard focus unavailable: the test window could not take focus from the desktop")


def key(root, sequence):
    """A key press delivered where keyboard focus is."""
    focused = root.focus_get()
    assert focused is not None, "no widget has keyboard focus"
    if sequence == KEYPAD_ENTER:
        # Tk 8.6 on Windows delivers the keypad Enter key as Return with the
        # extended-key state bit, which is how a real keypad press arrives.
        focused.event_generate("<KeyPress>", keycode=13, state=0x40000)
    else:
        focused.event_generate(sequence)
    pump(root)


def open_chooser_with_enter(root, window):
    if sys.platform != "win32":
        require_keyboard_focus(root, window.choose_button)
        key(root, "<Return>")
        return
    # Tk's focus_get() cannot name a native child. Establish Tk focus first,
    # then send Enter to the actual Windows focus owner and check the handback.
    require_keyboard_focus(root, window.scale.size_box)
    hwnd, send = focused_windows_button(root, window.choose_button, "Choose review folder")
    send(hwnd, 0x0100, 13, 1)
    send(hwnd, 0x0101, 13, 0xC0000001)
    wait_until(root, lambda: window.page_name == "chooser")


def tab_to(root, widget, limit=60):
    for _ in range(limit):
        if root.focus_get() is widget:
            return
        key(root, "<Tab>")
    raise AssertionError(f"Tab did not reach {widget}")


def visible_text(window) -> str:
    """Every label, button, and title in the guide window, as shown."""
    texts = [window.root.title()]

    def walk(widget):
        for child in widget.winfo_children():
            if child.winfo_ismapped():
                with contextlib.suppress(tk.TclError):
                    texts.append(str(child.cget("text")))
            walk(child)

    walk(window.root)
    return "\n".join(texts)


# --- Cold start, blocked start, and Tk failure ----------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows push-button contract")
def test_choose_exposes_one_native_button_with_the_visible_caption(root, folder, guards, monkeypatch):
    import ctypes
    from ctypes import wintypes

    calls = []
    choose_folder = guide.ReviewGuide.choose_folder

    def counted(window):
        calls.append("choose")
        choose_folder(window)

    monkeypatch.setattr(guide.ReviewGuide, "choose_folder", counted)
    window = open_guide(root, make_plan(folder, guards))
    user = ctypes.WinDLL("user32")
    find = user.FindWindowExW
    find.argtypes = (wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
    find.restype = wintypes.HWND
    host = window.choose_button.winfo_id()
    host = find(host, None, "Static", None) or host
    button = find(host, None, "Button", "Choose review folder")
    assert button, "Choose must host a native Windows button with its visible caption"
    assert not find(host, button, "Button", None)
    send = user.SendMessageW
    send.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    send.restype = wintypes.LPARAM
    window.scale.set_size("largest")
    width, height = window.scale.min_window()
    root.geometry(f"{width}x{height}")
    pump(root)
    rect = wintypes.RECT()
    user.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    assert user.GetClientRect(button, ctypes.byref(rect))
    assert rect.bottom >= window.scale.target_px - 1
    assert int(window.choose_button.cget("highlightthickness")) == window.scale.ring_px
    assert window.choose_button.winfo_viewable()
    window.choose_button.configure(state="disabled")
    user.IsWindowEnabled.argtypes = (wintypes.HWND,)
    assert not user.IsWindowEnabled(button)
    assert window.start_close_button.tk_focusPrev() is not window.choose_button
    send(button, 0x00F5, 0, 0)
    pump(root)
    window.choose_button.configure(state="normal")
    assert not calls and window.page_name == "start"
    assert user.IsWindowEnabled(button)
    send(button, 0x00F5, 0, 0)  # BM_CLICK through the real control.
    wait_until(root, lambda: window.page_name == "chooser")
    assert calls == ["choose"]
    assert window.page_name == "chooser"
    assert root.focus_lastfor() is window.chooser_tree


@pytest.mark.skipif(sys.platform != "win32", reason="Windows push-button contract")
def test_start_close_native_button_closes_idle_guide_once(root, folder, guards, monkeypatch):
    calls = []
    close = guide.ReviewGuide.close

    def counted(window):
        calls.append(window.page_name)
        close(window)

    monkeypatch.setattr(guide.ReviewGuide, "close", counted)
    window = open_guide(root, make_plan(folder, guards))
    require_keyboard_focus(root, window.scale.size_box)
    hwnd, send = focused_windows_button(root, window.start_close_button, "Close")
    send(hwnd, 0x00F5, 0, 0)  # BM_CLICK
    root.after(150, root.quit)
    root.mainloop()
    assert calls == ["start"] and not window._alive


@pytest.mark.skipif(sys.platform != "win32", reason="Windows keyboard traversal")
@pytest.mark.parametrize("start", ["Choose review folder", "Close"])
@pytest.mark.parametrize("key", [13, 32], ids=["Enter", "Space"])
def test_native_tab_then_activate_uses_next_control(root, folder, guards, start, key):
    window = open_guide(root, make_plan(folder, guards))
    require_keyboard_focus(root, window.scale.size_box)
    size_keys = []
    window.scale.size_box.bind("<KeyPress>", lambda event: size_keys.append(event.keysym), add="+")
    button = window.choose_button if start == "Choose review folder" else window.start_close_button
    hwnd, send = focused_windows_button(root, button, start)
    # Two keystrokes can reach the same child before the Tk loop polls Windows.
    for vk in (9, key):
        send(hwnd, 0x0100, vk, 1)
        send(hwnd, 0x0101, vk, 0xC0000001)
    root.after(100, root.quit)
    root.mainloop()
    if start == "Choose review folder":
        assert not window._alive, "Activating after Tab from Choose should close the idle guide"
    else:
        assert window._alive, "Activating after leaving Close should keep the guide open"
        assert size_keys == ["Return" if key == 13 else "space"]
        if key == 13:
            assert root.focus_get() is window.scale.size_box


def test_cold_start_opens_at_larger_with_choose_folder_and_cancel_pauses(root, folder, guards, isolated_clipboard):
    before = store_snapshot(folder["store"])
    window = open_guide(root, make_plan(folder, guards))
    scale = window.scale
    assert window.page_name == "start"
    assert root.title() == "TriageCore Review"
    assert scale.size == "larger" and scale.var.get() == "Larger" and scale.size_box.get() == "Larger"
    assert scale.body_px == round(26 * scale.factor)
    assert scale.target_px == round(max(56, 2.7 * 26) * scale.factor)
    assert root.focus_lastfor() is window.choose_button
    assert window.choose_button.winfo_height() >= scale.target_px - 1
    assert guards.calls == ["pin"], "start-up checks the candidate pin and clean tree only"

    window.choose_button.invoke()
    pump(root)
    assert window.page_name == "chooser"
    tree = window.chooser_tree
    assert [tree.item(iid, "text") for iid in tree.get_children()] == [str(folder["parent"])]
    assert root.focus_lastfor() is tree

    window.chooser_cancel_button.invoke()
    pump(root)
    assert window.page_name == "handback"
    assert window.store is None and window.attempts == []
    assert "Paused before a review folder was selected" in visible_text(window)
    assert "No check was started." in window.handback_text_value()
    assert tree.get_children() == (), "the chooser forgets the folders it listed"
    assert isolated_clipboard.calls() == []
    assert store_snapshot(folder["store"]) == before


def test_blocked_startup_and_case_guards_offer_check_again_and_pause(root, folder, guards):
    guards.pin = "Candidate pin or clean-worktree check did not pass."
    window = open_guide(root, make_plan(folder, guards))
    assert window.page_name == "blocked"
    assert guards.pin in visible_text(window)
    assert root.focus_lastfor() is window.check_again_button

    window.check_again_button.invoke()
    wait_until(root, lambda: window.page_name == "blocked" and guards.calls.count("pin") == 2)
    guards.pin = None
    window.check_again_button.invoke()
    wait_until(root, lambda: window.page_name == "start")

    choose(window, folder)
    assert window.page_name == "checks"
    guards.listener = "Windows could not confirm the listener state."
    window.case_buttons["DC-02"].invoke()
    wait_until(root, lambda: window.page_name == "blocked")
    assert guards.listener in visible_text(window)
    assert window.active is None and "integrity" not in guards.calls, "nothing is read before the guards pass"
    window.blocked_pause_button.invoke()
    pump(root)
    assert window.page_name == "checks"

    guards.listener = None
    start(window, "DC-02")
    guards.listener = "Port 11434 is listening. Quit Ollama, then check again."
    window.timeline_button.invoke()
    wait_until(root, lambda: window.page_name == "blocked")
    assert window.timeline is None, "no viewer opens while a guard is blocked"
    guards.listener = None
    window.check_again_button.invoke()
    wait_until(root, lambda: window.page_name == "timeline")


def test_tk_unavailable_is_reported_with_the_closed_code(folder, guards, monkeypatch):
    def no_display():
        raise tk.TclError("no display name and no $DISPLAY environment variable")

    monkeypatch.setattr(guide, "_create_root", no_display)
    with pytest.raises(cr.ChecklistReviewError) as caught:
        guide.run_guide(make_plan(folder, guards))
    assert caught.value.reason_code == "timeline_display_unavailable"


# --- Folder chooser -------------------------------------------------------------------------


def test_chooser_is_keyboard_operable_and_validates_the_folder(root, folder, guards):
    window = open_guide(root, make_plan(folder, guards))
    open_chooser_with_enter(root, window)
    tree = window.chooser_tree
    assert window.page_name == "chooser" and root.focus_get() is tree
    key(root, "<Right>")
    top = tree.get_children()[0]
    names = [tree.item(iid, "text") for iid in tree.get_children(top)]
    assert names == ["not-a-review-folder", "review-folder"]
    marked = {tree.item(iid, "text"): tree.item(iid, "values") for iid in tree.get_children(top)}
    assert "review folder" in marked["review-folder"][0]
    assert not marked["not-a-review-folder"][0]

    key(root, "<Down>")
    assert tree.item(tree.focus(), "text") == "not-a-review-folder"
    key(root, "<Return>")
    assert window.page_name == "chooser" and window.store is None
    assert str(window.chooser_status.cget("text")) == NOT_A_STORE

    key(root, "<Down>")
    assert tree.item(tree.focus(), "text") == "review-folder"
    key(root, KEYPAD_ENTER)
    assert window.page_name == "checks"
    assert window.store == folder["store"]
    text = visible_text(window)
    assert str(folder["store"]) not in text and str(folder["parent"]) not in text


# --- The guided route in one window ---------------------------------------------------------


def test_guided_dc02_route_mounts_the_timeline_in_the_same_window_and_returns_to_the_step(
    root, folder, guards, isolated_clipboard, connection_attempts, tmp_path, monkeypatch  # noqa: F811
):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    before = store_snapshot(folder["store"])
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    start(window, "DC-02")
    assert guards.calls == ["pin", "store", "pin", "listener", "store", "integrity"]
    assert str(window.step_kicker.cget("text")).endswith("Step 1 of 7")

    mount(window, window.timeline_button)
    view = window.timeline
    assert view.root is root and view.scale is window.scale
    assert [child for child in root.winfo_children() if isinstance(child, tk.Toplevel)] == []
    assert window.back_to_guide_button.winfo_ismapped() and window.toolbar_record_button.winfo_ismapped()
    assert folder["dc02"]["run_id"] in root.title() and str(folder["store"]) not in root.title()
    assert view.nav.level == "run"
    assert folder["humans"][-1].event_id in str(view.decision_label.cget("text"))

    view.based_on_button.invoke()
    pump(root)
    model = folder["model"].event_id
    assert view.nav.shown_details == model and SEALED_REASON in view.details_text.get("1.0", "end")
    view.close_button.invoke()
    pump(root)
    assert view.tree.focus() == model

    window.back_to_guide_button.invoke()
    pump(root)
    assert window.page_name == "step" and window.active.step == 0
    assert root.focus_lastfor() is window.timeline_button, "Back to guide restores the initiating control"
    assert not view.active and not view.timeline_page.winfo_ismapped()
    record(window, guide.PASSED)
    assert window.active.step == 1 and window.active.results == {1: guide.PASSED}

    mount(window, window.timeline_button)
    assert view.nav.level == "timeline" and view.tree.focus() == model, "the evidence position is kept"
    tree = view.tree
    rows = tree.get_children()
    tree.see(model)
    pump(root)
    pointer_at(tree, 20, tree.bbox(model)[1] + 5, "<ButtonPress-1>")
    pointer_at(tree, 20, tree.bbox(model)[1] + 5, "<ButtonRelease-1>")
    pump(root)
    assert view.nav.shown_details == model
    other = next(row for row in rows if row != model and fully_visible(tree, row))
    x, y, _, height = tree.bbox(other)
    pointer_at(tree, x + 20, y + height // 2)
    pump(root)
    assert other[:8] in view.preview_text() and view.nav.shown_details == model

    view.details_text.tag_add("sel", "1.0", "end-1c")
    for sequence in ("<<Copy>>", "<<Cut>>"):
        view.details_text.event_generate(sequence)
        pump(root)

    window.toolbar_record_button.invoke()
    pump(root)
    assert window.page_name == "observe" and window.active.step == 1
    window.choices[guide.PASSED].invoke()
    window.save_button.invoke()
    pump(root)
    while window.active.step < 6:
        window.next_button.invoke()
        pump(root)
    assert str(window.next_button.cget("text")) == "Finish check"
    window.next_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")

    handback = window.handback_text_value()
    assert handback.splitlines() == [
        "--- CR-139 handback ---",
        f"Candidate {CANDIDATE}",
        f"DC-02 requested run {folder['dc02']['run_id']} (attempt 1, finished)",
        "Step 1 Saved human decision: Passed",
        "Step 2 Based on and Back: Passed",
        "Step 3 Source evidence: Not recorded (unverified)",
        "Step 4 Pinned details: Not recorded (unverified)",
        "Step 5 Human correction: Not recorded (unverified)",
        "Step 6 Restart: Not recorded (unverified)",
        "Step 7 D5 Windows touch: Not recorded (unverified)",
        f"Step 1 confirmed ID {folder['humans'][-1].event_id}",
        f"Step 2 confirmed ID {model}",
        "Store integrity: no differences",
        "--- End handback ---",
    ]
    for private in (str(folder["store"]), NOTE_SENTINEL, SEALED_REASON, CASE_SENTINEL, "EQ-INV-07"):
        assert private not in handback
        assert private not in visible_text(window)
    assert connection_attempts == []
    assert isolated_clipboard.calls() == [], "neither the guide nor the evidence pane touched the clipboard"
    assert store_snapshot(folder["store"]) == before
    assert list(workdir.iterdir()) == []


def test_dc03_keyboard_only_completion_with_the_separate_run_list(root, folder, guards):
    window = open_guide(root, make_plan(folder, guards))
    open_chooser_with_enter(root, window)
    key(root, "<Right>")
    key(root, "<Down>")
    key(root, "<Down>")
    key(root, "<Return>")
    assert window.page_name == "checks"
    tab_to(root, window.case_buttons["DC-03"])
    key(root, "<Key-space>")
    wait_until(root, lambda: window.page_name == "step")
    assert root.focus_get() is window.timeline_button

    key(root, "<Return>")
    wait_until(root, lambda: window.page_name == "timeline")
    view = window.timeline
    assert view.nav.level == "run" and "none (attempt stopped" in str(view.decision_label.cget("text"))
    assert root.focus_get() is view.items_tree
    key(root, "<Return>")
    preflight = folder["stop"]["events"][("model", "preflight")].event_id
    assert view.nav.level == "timeline" and view.tree.focus() == preflight
    assert view.tree.get_children() == tuple(folder["stop"]["ids"])
    assert focused_widget(root) is view.tree
    press(view.tree, "<Return>")
    body = view.details_text.get("1.0", "end")
    assert "Saved reason: tags_invalid_response" in body and "Observed tag: none observed" in body
    press(view.tree, "<Escape>")
    assert view.nav.shown_details is None and focused_widget(root) is view.tree
    press(view.tree, "<Alt-Left>")
    assert view.nav.level == "run" and root.focus_get() is view.items_tree

    tab_to(root, window.back_to_guide_button)
    key(root, "<Return>")
    assert window.page_name == "step" and root.focus_get() is window.timeline_button

    def record_by_keyboard(value):
        tab_to(root, window.record_button)
        key(root, "<Key-space>")
        assert window.page_name == "observe"
        tab_to(root, window.choices[value])
        key(root, "<Key-space>")
        tab_to(root, window.save_button)
        key(root, "<Return>")

    record_by_keyboard(guide.PASSED)
    record_by_keyboard(guide.PASSED)
    record_by_keyboard(guide.FAILED)
    assert window.active.step == 3

    tab_to(root, window.record_button)
    key(root, "<Return>")
    assert str(window.choices[guide.PASSED].cget("state")) == "disabled", "no restart was observed"
    tab_to(root, window.save_button)
    key(root, "<Return>")
    assert str(window.observe_error.cget("text")) == "Choose one result before saving."
    assert window.active.results.get(4) is None
    key(root, "<Escape>")
    assert window.page_name == "step"
    record_by_keyboard(guide.NOT_TESTED)

    assert window.active.step == 4 and not window.active.run_list_opened
    tab_to(root, window.record_button)
    key(root, "<Return>")
    assert window.choices[guide.VERIFIED_ABSENT].winfo_ismapped()
    for value in (guide.PASSED, guide.VERIFIED_ABSENT):
        assert str(window.choices[value].cget("state")) == "disabled"
    key(root, "<Escape>")

    tab_to(root, window.run_list_button)
    key(root, "<Return>")
    wait_until(root, lambda: window.page_name == "timeline")
    assert view.nav.level == "runs" and window.active.run_list_opened
    assert set(view.runs_tree.get_children()) == {
        folder["dc02"]["run_id"], folder["stop"]["run_id"], folder["ok"]["run_id"]
    }
    tab_to(root, window.back_to_guide_button)
    key(root, "<Return>")
    assert root.focus_get() is window.run_list_button
    record_by_keyboard(guide.PASSED)
    assert window.page_name == "step" and root.focus_get() is window.next_button
    key(root, "<Return>")
    wait_until(root, lambda: window.page_name == "handback")
    lines = window.handback_text_value().splitlines()
    assert "Step 4 Restart: Not tested" in lines
    assert "Step 5 Later DC-03: Passed" in lines
    assert f"Step 2 confirmed ID {preflight}" in lines
    assert f"Step 5 confirmed ID {folder['ok']['run_id']}" in lines
    assert "Store integrity: no differences" in lines


# --- Text size, targets, and the stationary pointer ------------------------------------------


def assert_targets(window, buttons):
    for button in buttons:
        if button.winfo_ismapped():
            assert button.winfo_height() >= window.scale.target_px - 1, button.cget("text")


def test_text_size_changes_in_both_directions_keep_row_pinned_details_and_keyboard_preview(root, folder, guards):
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    start(window, "DC-02")
    mount(window, window.timeline_button)
    view = window.timeline
    view.open_item_button.invoke()
    pump(root)
    tree = view.tree
    rows = tree.get_children()
    k = folder["humans"][0].event_id
    tree.see(k)
    pump(root)
    x, y, _, height = tree.bbox(k)
    pointer_at(tree, x + 20, y + height // 2, "<ButtonPress-1>")
    pointer_at(tree, x + 20, y + height // 2, "<ButtonRelease-1>")
    pump(root)
    assert view.nav.shown_details == k
    point = (x + 30, y + height // 2)
    pointer_at(tree, *point)  # the pointer rests over row k from here on
    pump(root)
    view._move_focus(1)  # keyboard Down
    pump(root)
    m = rows[rows.index(k) + 1]
    assert tree.focus() == m and m[:8] in view.preview_text()

    def stationary():
        rx, ry = view._pointer
        tree.event_generate("<Motion>", x=rx - tree.winfo_rootx(), y=ry - tree.winfo_rooty(), rootx=rx, rooty=ry)
        pump(root)

    stationary()
    assert m[:8] in view.preview_text(), "a pointer that has not moved keeps the keyboard preview"

    for size, body in (("largest", 30), ("large", 22), ("larger", 26), ("largest", 30)):
        window.scale.var.set(ui.SIZE_LABELS[size])
        window.scale.size_box.event_generate("<<ComboboxSelected>>")
        pump(root)
        scale = window.scale
        assert scale.size == size and scale.body_px == round(body * scale.factor)
        assert int(scale.style.lookup("Treeview", "rowheight")) == scale.target_px
        assert abs(scale.target_px - max(56, 2.7 * body) * scale.factor) <= 1
        assert tree.focus() == m and tree.selection() == (m,)
        assert view.nav.shown_details == k and f"Event: {k}" in view.details_header_text()
        assert m[:8] in view.preview_text()
        tree.yview_scroll(1, "units")
        pump(root)
        stationary()
        assert m[:8] in view.preview_text(), "scrolling and resizing under a still pointer keep the preview"
        assert_targets(window, [view.back_button, view.close_button, window.back_to_guide_button])

    root.geometry(f"{root.winfo_width() - 60}x{root.winfo_height() - 40}")
    pump(root)
    stationary()
    assert m[:8] in view.preview_text()
    target = next(row for row in rows if row != m and fully_visible(tree, row))
    tx, ty, _, th = tree.bbox(target)
    pointer_at(tree, tx + 40, ty + th // 2)
    pump(root)
    assert target[:8] in view.preview_text(), "a pointer that moves takes the preview"
    assert view.nav.shown_details == k and tree.focus() == m


def actionable(widget):
    found = []
    for child in widget.winfo_children():
        if isinstance(child, (ui.TargetButton, ui.TargetChoice, tk.Text, tk.ttk.Treeview, tk.ttk.Combobox)):
            if child.winfo_ismapped():
                found.append(child)
        found.extend(actionable(child))
    return found


def assert_reachable(window, page):
    """Every mapped control can be scrolled fully into view inside the window."""
    root = window.root
    pump(root)
    root.update_idletasks()
    page.refresh()  # let the page take the height its contents now ask for
    pump(root)
    controls = actionable(root)
    assert controls
    for control in controls:
        page.ensure_visible(control)
        pump(root)
        top = control.winfo_rooty()
        left = control.winfo_rootx()
        if page.contains(control):
            view_top = page.canvas.winfo_rooty()
            view_bottom = view_top + page.canvas.winfo_height()
            tall = control.winfo_height() > page.canvas.winfo_height()
            assert top >= view_top - 1, control
            assert tall or top + control.winfo_height() <= view_bottom + 1, control
        assert left >= root.winfo_rootx() - 1, control
        assert left + min(control.winfo_width(), root.winfo_width()) <= root.winfo_rootx() + root.winfo_width() + 1
        if isinstance(control, ui.TargetButton):
            assert control.winfo_height() >= window.scale.target_px - 1, control.cget("text")
    return controls


def test_largest_at_the_minimum_window_keeps_every_control_reachable(root, folder, guards):
    window = open_guide(root, make_plan(folder, guards))
    window.scale.set_size("largest")
    width, height = window.scale.min_window()
    root.geometry(f"{width}x{height}")
    pump(root)
    assert (root.winfo_width(), root.winfo_height()) == (width, height)
    page = window.page
    assert_reachable(window, page)
    window.choose_button.invoke()
    assert_reachable(window, page)
    window.chooser_cancel_button.invoke()
    choose(window, folder)
    assert_reachable(window, page)
    start(window, "DC-03")
    assert_reachable(window, page)
    window.record_button.invoke()
    assert_reachable(window, page)
    window.observe_back_button.invoke()
    for _ in range(4):
        window.next_button.invoke()
    pump(root)
    assert window.run_list_button.winfo_ismapped()
    assert_reachable(window, page)
    window.timeline_button.invoke()
    wait_until(root, lambda: window.page_name == "timeline")
    view = window.timeline
    assert_reachable(window, page)
    view.open_item_button.invoke()
    pump(root)
    view.open_details(view.tree.focus())
    pump(root)
    controls = assert_reachable(window, page)
    assert view.close_button in controls and view.details_text in controls
    window.back_to_guide_button.invoke()
    window.run_list_button.invoke()
    wait_until(root, lambda: window.page_name == "timeline")
    assert_reachable(window, page)
    window.back_to_guide_button.invoke()
    pump(root)
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert_reachable(window, page)


def test_enter_and_space_activate_each_button_and_choice_once(root):
    scale = ui.UiScale(root)
    hits = []
    button = scale.button(root, "Count", lambda: hits.append("button"), primary=True)
    button.pack()
    variable = tk.StringVar(root, value="")
    choice = scale.choice(root, "Passed", variable, "Passed")
    choice.pack()
    require_keyboard_focus(root, button)
    for sequence in ("<Return>", KEYPAD_ENTER, "<Key-space>"):
        key(root, sequence)
    assert hits == ["button"] * 3
    choice.focus_force()
    pump(root)
    key(root, "<Key-space>")
    assert (ord(ui.SELECTED_MARK), ord(ui.UNSELECTED_MARK)) == (0x25CF, 0x25CB), "selection marks are circles"
    assert variable.get() == "Passed" and str(choice.cget("text")) == f"{chr(0x25CF)} Passed"
    button.configure(state="disabled")
    button.focus_force()
    for sequence in ("<Return>", "<Key-space>"):
        button.event_generate(sequence)
        pump(root)
    assert hits == ["button"] * 3


def test_tab_shows_the_focus_ring_and_skips_disabled_controls(root):
    scale = ui.UiScale(root)
    first, disabled, last = (scale.button(root, text, lambda: None) for text in ("First", "Disabled", "Last"))
    for button in (first, disabled, last):
        button.pack()
    disabled.configure(state="disabled")
    require_keyboard_focus(root, first)
    key(root, "<Tab>")
    assert root.focus_get() is last, "Tab skips a disabled control"
    assert str(last.cget("highlightbackground")) == ui.FOCUS
    assert str(first.cget("highlightbackground")) == ui.BACKGROUND
    assert int(last.cget("highlightthickness")) == scale.ring_px >= round(4 * scale.factor)
    assert last.winfo_height() >= scale.target_px - 1


# --- Restart in a fresh process --------------------------------------------------------------


def go_to_restart(window, case_id):
    start(window, case_id)
    target = next(i for i, step in enumerate(window.active.case.steps) if step.kind == guide.STEP_RESTART)
    while window.active.step < target:
        window.next_button.invoke()
        pump(window.root)
    assert window.restart_button.winfo_ismapped()


def test_reopen_in_a_fresh_process_carries_the_size_and_returns_to_the_pending_step(root, folder, guards):
    before = store_snapshot(folder["store"])
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    go_to_restart(window, "DC-02")
    window.record_button.invoke()
    pump(root)
    assert str(window.choices[guide.PASSED].cget("state")) == "disabled"
    window.observe_back_button.invoke()
    window.scale.set_size("largest")
    pump(root)

    pids = []
    for _ in range(2):
        window.restart_button.invoke()
        wait_until(root, lambda: window.viewer is not None)  # the guards passed and the process started
        viewer = window.viewer
        wait_until(root, lambda: root.state() == "withdrawn" or window.viewer is None)
        assert viewer is not None and viewer.accepted, "the fresh viewer did not open"
        info = viewer.info
        assert root.state() == "withdrawn", "the guide hides while the fresh viewer is the visible window"
        assert info["pid"] != os.getpid() and info["pid"] not in pids
        assert info["size"] == "largest" and info["body_px"] == window.scale.px(30)
        assert info["run"] == folder["dc02"]["run_id"]
        assert Path(info["origin"]) == (PROJECT_ROOT / "triage_core").resolve()
        pids.append(info["pid"])
        viewer.close()
        wait_until(root, lambda: window.viewer is None and window.page_name == "step")
        assert root.state() == "normal"
        assert viewer.process.returncode == 0
        assert window.active.step == 5 and window.active.restart_verified
        assert root.focus_lastfor() is window.restart_button
        assert "opened at text size Largest and closed" in str(window.step_note.cget("text"))
    assert window.active.viewer_pids == pids

    window.record_button.invoke()
    pump(root)
    assert str(window.choices[guide.PASSED].cget("state")) == "normal"
    window.choices[guide.PASSED].invoke()
    window.save_button.invoke()
    pump(root)
    assert window.active.results[6] == guide.PASSED
    assert store_snapshot(folder["store"]) == before


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows title-bar close")
@pytest.mark.parametrize("case_id", ["DC-02", "DC-03"])
def test_operator_closing_the_viewer_window_verifies_the_restart(root, folder, guards, case_id):
    import ctypes
    from ctypes import wintypes

    viewer_python = Path(sys.executable).with_name("pythonw.exe")
    plan = make_plan(folder, guards, viewer_command=guide.viewer_command(str(viewer_python)))
    window = open_guide(root, plan)
    choose(window, folder)
    go_to_restart(window, case_id)
    window.restart_button.invoke()
    wait_until(root, lambda: window.viewer is not None)
    viewer = window.viewer
    try:
        wait_until(root, lambda: viewer.accepted or window.viewer is None)
        assert viewer.accepted
        # Deliver the title bar's WM_CLOSE only to the fixture run's own window.
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        title = f"{tkview.TITLE} - run {window.active.case.run_id}"
        hwnd = user32.FindWindowW(None, title)
        owner = wintypes.DWORD()
        assert hwnd and user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        assert owner.value == viewer.info["pid"]
        assert user32.PostMessageW(hwnd, 0x0010, 0, 0)
        wait_until(root, lambda: window.viewer is None and window.page_name == "step")
    finally:
        if viewer.process is not None and viewer.process.poll() is None:
            viewer.close()

    assert viewer.process.returncode == 0
    assert window.active.restart_verified
    window.record_button.invoke()
    assert str(window.choices[guide.PASSED].cget("state")) == "normal"
    assert window.observe_var.get() == ""


def test_accepted_viewer_with_abnormal_exit_reports_shutdown_failure(root, folder, guards):
    command = [sys.executable, "-E", "-s", "-B", "-c",
               "from triage_core.checklist_review_guide_tk import fresh_viewer_main\n"
               "raise SystemExit(fresh_viewer_main() or 7)"]
    window = open_guide(root, make_plan(folder, guards, viewer_command=command))
    choose(window, folder)
    go_to_restart(window, "DC-02")
    viewer = launch_and_close(window)
    assert viewer.accepted and viewer.process.returncode == 7
    assert not window.active.restart_verified
    assert "opened but did not close cleanly" in window.active.restart_note
    window.record_button.invoke()
    assert str(window.choices[guide.PASSED].cget("state")) == "disabled"


def same_process_reply(folder):
    """A child that claims to be this test process: a recreated frame, not a restart."""
    reply = {"ready": True, "pid": os.getpid(), "size": "larger", "run": folder["dc02"]["run_id"],
             "origin": str(PROJECT_ROOT / "triage_core")}
    return [sys.executable, "-c", f"import sys; sys.stdin.readline(); print({json.dumps(reply)!r}, flush=True); "
                                  "sys.stdin.read()"]


@pytest.mark.parametrize(
    ("command", "run", "code"),
    [
        pytest.param(lambda folder: [sys.executable, "-c", "import sys; sys.exit(3)"], None, None, id="exits"),
        pytest.param(lambda folder: [sys.executable, "-c", "import time; time.sleep(60)"], None, None,
                     id="never-ready"),
        pytest.param(same_process_reply, None, None, id="same-process-id"),
        pytest.param(lambda folder: guide.viewer_command(sys.executable), "no-such-run", "run_unknown",
                     id="unknown-run"),
    ],
)
def test_a_failed_viewer_launch_stays_unverified(root, folder, guards, command, run, code):
    plan = make_plan(folder, guards, viewer_command=command(folder), viewer_timeout=8.0)
    if run is not None:
        case = plan.cases[0]
        plan = guide.GuidePlan(plan.title, (guide.GuideCase(case.case_id, case.title, run, case.steps),
                                            plan.cases[1]), plan.hooks)
    window = open_guide(root, plan)
    choose(window, folder)
    go_to_restart(window, "DC-02")
    window.restart_button.invoke()
    wait_until(root, lambda: window.viewer is not None)
    viewer = window.viewer
    wait_until(root, lambda: window.viewer is None and window.page_name == "step")
    assert root.state() == "normal"
    assert not window.active.restart_verified and window.active.viewer_pids == []
    note = str(window.step_note.cget("text"))
    assert "did not open" in note and "stays unverified" in note
    if code is not None:
        assert f"({code})" in note
    assert viewer.process is not None and viewer.process.poll() is not None, "no viewer is left running"
    window.record_button.invoke()
    pump(root)
    assert str(window.choices[guide.PASSED].cget("state")) == "disabled"


# --- Pause, close, and the integrity comparison ----------------------------------------------


def test_pause_and_close_complete_the_integrity_comparison_and_show_its_result(root, folder, guards):
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    start(window, "DC-02")
    record(window, guide.FAILED)
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert window.attempts[0].integrity == guide.INTEGRITY_SAME
    assert "Store integrity for DC-02: no differences" in visible_text(window)
    assert "Step 1 Saved human decision: Failed" in window.handback_text_value()

    window.handback_back_button.invoke()
    start(window, "DC-03")
    (folder["store"] / "fixture-added-after-the-before-reading.txt").write_text("x", encoding="utf-8")
    window.request_close()  # the window's close button
    wait_until(root, lambda: window.page_name == "handback")
    assert root.winfo_exists(), "the comparison result is shown before the window closes"
    assert window.attempts[1].integrity == guide.INTEGRITY_DIFFERENT
    assert "Store integrity for DC-03: differences found" in visible_text(window)
    assert str(window.handback_integrity.cget("style")) == "Error.TLabel"
    assert "Select Close to close the guide" in visible_text(window)
    lines = window.handback_text_value().splitlines()
    assert lines.count("Store integrity: no differences") == 1
    assert lines.count("Store integrity: differences found") == 1

    window.handback_back_button.invoke()
    start(window, "DC-03")
    guards.integrity_error = True
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert window.attempts[2].integrity == guide.INTEGRITY_INCOMPLETE
    assert "incomplete" in visible_text(window)

    window.request_close()
    with pytest.raises(tk.TclError):
        root.winfo_exists()


# --- Module boundary ---------------------------------------------------------------------------


def test_guide_modules_have_no_network_write_model_or_clipboard_path():
    forbidden_imports = {"socket", "http", "requests", "urllib", "urllib3", "httpx", "ssl", "asyncio",
                         "triage_core.checklist_review_local"}
    forbidden_names = {
        "ReviewModel", "RecordedReply", "run_review", "save_definition", "append_event",
        "record_human_assessment", "begin_run", "_append", "_publish", "clipboard_append", "clipboard_clear",
        "clipboard_get",
    }
    for path in GUIDE_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_imports, (path.name, alias.name)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert module.split(".")[0] not in forbidden_imports and module not in forbidden_imports, path.name
            elif isinstance(node, ast.Attribute):
                assert node.attr not in forbidden_names, (path.name, node.attr)
                if isinstance(node.value, ast.Name) and node.value.id == "ReviewStore":
                    raise AssertionError(f"{path.name} uses ReviewStore directly")
            elif isinstance(node, ast.Name):
                assert node.id not in forbidden_names, (path.name, node.id)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
                raise AssertionError(f"{path.name} calls open()")


def test_fresh_viewer_usage_and_bad_config_fail_closed(tmp_path):
    import io
    import subprocess

    assert guide.main([]) == 2
    out = io.BytesIO()
    assert guide.fresh_viewer_main(io.BytesIO(b"not json\n"), out) == 2
    assert json.loads(out.getvalue()) == {"ready": False}
    out = io.BytesIO()
    config = json.dumps({"store": str(tmp_path / "missing"), "run": "x", "size": "larger"}).encode() + b"\n"
    assert guide.fresh_viewer_main(io.BytesIO(config), out) == 1
    assert json.loads(out.getvalue()) == {"ready": False, "error": "store_missing"}
    assert list(tmp_path.iterdir()) == [], "no store is created"
    child = subprocess.run([*guide.viewer_command(sys.executable)], cwd=PROJECT_ROOT, input=b"{}\n",
                           capture_output=True, timeout=120)
    assert child.returncode == 2 and json.loads(child.stdout) == {"ready": False}


# --- Corrective regressions for the grant on 7c17cab ------------------------------------------
#
# Each test drives the operator controls on disposable fixtures. Names of
# corrective behaviour are read with getattr, so the same file also runs
# against the parent and reports the observed failure there.


def close_window(root):
    """Exactly what the window's close button does: run the WM_DELETE_WINDOW handler."""
    root.tk.call(root.wm_protocol("WM_DELETE_WINDOW"))
    with contextlib.suppress(tk.TclError):
        pump(root)


def window_alive(root):
    try:
        return bool(root.winfo_exists())
    except tk.TclError:
        return False


DELIBERATE_CHANGE = "TEST-DELIBERATE-CHANGE-after-the-before-reading.txt"
EXPECTED_INTEGRITY = {
    "identical": "no differences",
    "changed-by-test": "differences found",
    "read-fails": "incomplete (the after reading did not complete)",
}


# Finding 1: the final integrity result survives repeated Pause and Close.


@pytest.mark.parametrize("extra", ["pause", "close"])
@pytest.mark.parametrize("ending", ["finish", "pause", "close"])
@pytest.mark.parametrize("after", ["identical", "changed-by-test", "read-fails"])
def test_one_final_integrity_result_survives_repeated_pause_and_close(root, folder, guards, ending, extra, after):
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    start(window, "DC-02")
    record(window, guide.FAILED)
    record(window, guide.PASSED)
    attempt = window.active
    recorded = dict(attempt.results)
    assert recorded == {1: guide.FAILED, 2: guide.PASSED}
    store_before = store_snapshot(folder["store"])
    reads_before = guards.calls.count("integrity")  # the before reading
    guards.gate.clear()
    try:
        if ending == "finish":
            while window.active.step < len(window.active.case.steps) - 1:
                window.next_button.invoke()
                pump(root)
            window.next_button.invoke()
        elif ending == "pause":
            window.pause_button.invoke()
        else:
            close_window(root)
        assert guards.held.wait(30), "the after reading did not start"
        pump(root)

        # Further operator input while the after reading is held.
        for _ in range(2):
            if extra == "pause":
                window.busy_pause_button.invoke()
                pump(root)
                window.pause()
                pump(root)
            else:
                close_window(root)
            assert window_alive(root), f"{extra} during the after reading dismissed the guide"

        if after == "changed-by-test":
            (folder["store"] / DELIBERATE_CHANGE).write_text("changed by the test, not the guide", encoding="utf-8")
        elif after == "read-fails":
            guards.integrity_error = True
    finally:
        guards.gate.set()

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not (window.page_name == "handback" and attempt.integrity):
        pump(root)
        time.sleep(0.02)
    expected = EXPECTED_INTEGRITY[after]
    assert window_alive(root)
    assert window.page_name == "handback", f"the handback is not shown (page {window.page_name!r})"
    assert attempt.integrity == expected
    assert guards.calls.count("integrity") == reads_before + 1, "exactly one after reading"
    assert attempt.results == recorded, "the recorded steps are unchanged"
    assert f"Store integrity for DC-02: {expected}" in visible_text(window)
    lines = window.handback_text_value().splitlines()
    assert "Step 1 Saved human decision: Failed" in lines and "Step 2 Based on and Back: Passed" in lines
    assert f"Store integrity: {expected}" in lines

    files_after, folders_after = store_snapshot(folder["store"])
    files_before, folders_before = store_before
    if after == "changed-by-test":
        assert set(files_after) - set(files_before) == {DELIBERATE_CHANGE}, "only the test changed the folder"
        files_after = {name: value for name, value in files_after.items() if name != DELIBERATE_CHANGE}
    assert (files_after, folders_after) == store_before, "the guide changed nothing in the review folder"

    pump(root)
    assert window_alive(root) and window.page_name == "handback", "the result stays until a close action"
    close_window(root)
    assert not window_alive(root), "a close action after the result is shown closes the guide"


# Finding 2: a restart retry is unverified until its own launch opens and closes.


def exits_before_ready():
    return [sys.executable, "-c", "import sys; sys.stdin.readline(); sys.exit(4)"]


def launch_and_close(window):
    """Select Reopen in a fresh process, then close the viewer if it opened."""
    root = window.root
    window.restart_button.invoke()
    wait_until(root, lambda: window.viewer is not None or window.page_name == "blocked")
    viewer = window.viewer
    if viewer is None:
        return None
    wait_until(root, lambda: root.state() == "withdrawn" or window.viewer is None)
    if window.viewer is viewer and viewer.accepted:
        viewer.close()
    wait_until(root, lambda: window.viewer is None and window.page_name == "step")
    return viewer


def passed_choice_state(window):
    window.record_button.invoke()
    pump(window.root)
    state = str(window.choices[guide.PASSED].cget("state"))
    preselected = window.observe_var.get()
    window.observe_back_button.invoke()
    pump(window.root)
    return state, preselected


def test_a_failed_restart_retry_clears_passed_until_a_new_verified_launch(root, folder, guards):
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    go_to_restart(window, "DC-02")
    attempt = window.active
    number = attempt.step + 1

    first = launch_and_close(window)
    assert first is not None and first.accepted and attempt.restart_verified
    assert passed_choice_state(window) == ("normal", "")

    # A retry blocked before any child starts.
    guards.listener = "Port 11434 is listening. Quit Ollama, then check again."
    window.restart_button.invoke()
    wait_until(root, lambda: window.page_name == "blocked")
    assert not attempt.restart_verified, "starting a retry clears Passed before its checks run"

    # The same retry, unblocked, with a child that exits before its ready message.
    window.hooks = dataclasses.replace(window.hooks, viewer_command=exits_before_ready())
    guards.listener = None
    window.check_again_button.invoke()
    wait_until(root, lambda: window.viewer is not None)
    failed = window.viewer
    wait_until(root, lambda: window.viewer is None and window.page_name == "step")
    assert not failed.accepted and failed.process.returncode == 4
    assert not attempt.restart_verified
    assert "did not open" in str(window.step_note.cget("text"))
    assert passed_choice_state(window) == ("disabled", "")

    window.record_button.invoke()
    pump(root)
    window.observe_var.set(guide.PASSED)  # as if the disabled choice had been chosen
    window.save_button.invoke()
    pump(root)
    assert window.page_name == "observe" and number not in attempt.results, "the save action refuses Passed"
    assert str(window.observe_error.cget("text")) == "Choose one result before saving."
    window.observe_back_button.invoke()
    pump(root)

    # Late events from the earlier viewers cannot restore it.
    window._events.put(("viewer", first, "ready", first.info))
    window._events.put(("viewer", first, "exit", 0))
    window._events.put(("viewer", failed, "exit", 0))
    for _ in range(10):
        pump(root)
        time.sleep(0.02)
    assert not attempt.restart_verified and root.state() == "normal"
    assert passed_choice_state(window) == ("disabled", "")

    # A third launch with a new, verified process ID and a normal close.
    window.hooks = dataclasses.replace(window.hooks, viewer_command=guide.viewer_command(sys.executable))
    third = launch_and_close(window)
    assert third is not None and third.accepted and third.info["pid"] != first.info["pid"]
    assert attempt.restart_verified
    assert passed_choice_state(window) == ("normal", ""), "Passed is available again, and not preselected"
    window.record_button.invoke()
    pump(root)
    window.choices[guide.PASSED].invoke()
    window.save_button.invoke()
    pump(root)
    assert attempt.results[number] == guide.PASSED
    assert attempt.result_text(number) == "Passed (fresh viewer launch 3)"


def test_an_earlier_restart_result_stays_attributed_to_its_successful_launch(root, folder, guards):
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    go_to_restart(window, "DC-02")
    attempt = window.active
    number = attempt.step + 1
    first = launch_and_close(window)
    assert first is not None and first.accepted
    record(window, guide.PASSED)
    window.previous_button.invoke()
    pump(root)
    assert attempt.step + 1 == number

    window.hooks = dataclasses.replace(window.hooks, viewer_command=exits_before_ready())
    retry = launch_and_close(window)
    assert retry is not None and not retry.accepted
    assert not attempt.restart_verified
    assert attempt.results[number] == guide.PASSED
    assert getattr(attempt, "result_text", lambda n: None)(number) == "Passed (fresh viewer launch 1)"
    assert passed_choice_state(window) == ("disabled", ""), "the earlier Passed is kept but not re-offered"
    while window.active.step < len(window.active.case.steps) - 1:
        window.next_button.invoke()
        pump(root)
    window.next_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert "Step 6 Restart: Passed (fresh viewer launch 1)" in window.handback_text_value().splitlines()


# Finding 3: folders are checked without following links before anything reads them.


@dataclasses.dataclass(frozen=True)
class _Entry:
    """Stand-in for ``EntryInfo`` when this file runs against a parent without it."""

    attributes: int
    reparse_tag: int = 0


class FollowSpy:
    """Simulated directory-entry metadata for chosen local fixture paths, a log
    of every metadata probe, and spies that record and refuse any lookup,
    enumeration, or read that could follow a watched path.

    ``links`` read as reparse points (tag IO_REPARSE_TAG_MOUNT_POINT),
    ``unknown`` carry a recall-on-access cloud attribute plus an unassigned
    bit, ``unreadable`` raise PermissionError, and ``hidden`` gain the hidden
    attribute. Everything else is the real metadata."""

    FOLLOWING = (
        (os, "scandir"), (os, "listdir"), (os, "walk"),
        (os.path, "isfile"), (os.path, "isdir"), (os.path, "exists"), (os.path, "realpath"),
        (pathlib.Path, "is_file"), (pathlib.Path, "is_dir"), (pathlib.Path, "exists"), (pathlib.Path, "resolve"),
        (pathlib.Path, "iterdir"), (pathlib.Path, "open"), (pathlib.Path, "read_bytes"),
    )

    def __init__(self, monkeypatch):
        self.links = set()
        self.hidden = set()
        self.unknown = set()
        self.unreadable = set()
        self.watched = []
        self.violations = []
        self.log = []
        real_stat = os.stat
        real_metadata = getattr(guide, "_entry_metadata", None)
        entry = getattr(guide, "EntryInfo", _Entry)
        spy = self

        def kind(path, key):
            try:
                return 0x10 if real_metadata(path).attributes & 0x10 else 0x20
            except OSError:
                return 0x20 if key.endswith(os.path.normcase(DATABASE_NAME)) else 0x10

        def simulated_metadata(path):
            key = self.key(path)
            self.log.append(("meta", key))
            if key in self.unreadable:
                raise PermissionError("simulated: metadata is not accessible")
            if key in self.links:
                return entry(kind(path, key) | 0x400, 0xA0000003)
            if key in self.unknown:
                return entry(kind(path, key) | 0x400000 | 0x10000000)
            info = real_metadata(path)
            if key in self.hidden:
                return entry(info.attributes | 0x2, info.reparse_tag)
            return info

        if real_metadata is not None:
            monkeypatch.setattr(guide, "_entry_metadata", simulated_metadata)
        for owner, name in self.FOLLOWING:
            original = getattr(owner, name)

            def wrapper(*args, _original=original, _name=name, **kwargs):
                if args and spy.hit(_name, args[0]):
                    raise PermissionError("refused by the test spy")
                return _original(*args, **kwargs)

            monkeypatch.setattr(owner, name, wrapper)

        def stat_spy(path, *args, follow_symlinks=True, **kwargs):
            if follow_symlinks and self.hit("stat", path):
                raise PermissionError("refused by the test spy")
            return real_stat(path, *args, follow_symlinks=follow_symlinks, **kwargs)

        monkeypatch.setattr(os, "stat", stat_spy)

    @staticmethod
    def key(path):
        return os.path.normcase(os.path.abspath(os.fspath(path)))

    def hit(self, name, path):
        try:
            target = self.key(path)
        except TypeError:
            return False
        for watched in self.watched:
            base = self.key(watched)
            if target == base or target.startswith(base.rstrip("\\/") + os.sep):
                self.violations.append(f"{name}: {path}")
                return True
        return False

    def link(self, path):
        self.links.add(self.key(path))

    def unlink(self, path):
        self.links.discard(self.key(path))


NOT_LOCAL = "Select a folder on a local drive that is not a link, junction, or shortcut."


def test_folder_browsing_never_follows_links_and_keeps_hidden_folders_usable(root, folder, guards, monkeypatch,
                                                                             tmp_path):
    unsafe_root = tmp_path / "simulated-junction-root"
    (unsafe_root / "inside").mkdir(parents=True)
    (unsafe_root / DATABASE_NAME).write_bytes(b"")
    linked = folder["parent"] / "simulated-linked-folder"
    linked.mkdir()
    (linked / DATABASE_NAME).write_bytes(b"")
    hidden = new_store(folder["parent"] / "hidden-only-review-folder")
    network = Path("\\\\fixture-server\\share\\review-folder")
    spy = FollowSpy(monkeypatch)
    spy.link(unsafe_root)
    spy.link(linked)
    spy.hidden.add(spy.key(hidden))
    spy.watched += [unsafe_root, linked, network]
    guards.refused += [unsafe_root, linked, network]

    plan = make_plan(folder, guards, folder_roots=lambda: [network, unsafe_root, folder["parent"]])
    window = open_guide(root, plan)
    window.choose_button.invoke()
    pump(root)
    tree = window.chooser_tree
    tops = tree.get_children()
    assert [tree.item(iid, "text") for iid in tops] == [str(network), str(unsafe_root), str(folder["parent"])]
    assert spy.violations == [], "listing the roots followed an unsafe root"
    for iid in tops[:2]:
        assert "unavailable" in " ".join(map(str, tree.item(iid, "values")))
        assert "review folder" not in " ".join(map(str, tree.item(iid, "values")))
        tree.focus(iid)
        tree.selection_set(iid)
        tree.event_generate("<<TreeviewOpen>>")
        pump(root)
        assert tree.get_children(iid) == (), "an unsafe root is never enumerated"
        window.use_folder_button.invoke()
        pump(root)
        assert window.store is None and window.page_name == "chooser"
        assert str(window.chooser_status.cget("text")) == NOT_LOCAL

    parent = tops[2]
    tree.focus(parent)
    tree.item(parent, open=True)
    tree.event_generate("<<TreeviewOpen>>")
    pump(root)
    rows = {tree.item(iid, "text"): iid for iid in tree.get_children(parent)}
    assert set(rows) == {"hidden-only-review-folder", "not-a-review-folder", "review-folder",
                         "simulated-linked-folder"}
    linked_row = rows["simulated-linked-folder"]
    assert "link" in str(tree.item(linked_row, "values")) and tree.get_children(linked_row) == ()
    tree.focus(linked_row)
    tree.event_generate("<<TreeviewOpen>>")
    window.use_folder_button.invoke()
    pump(root)
    assert window.store is None and str(window.chooser_status.cget("text")) == NOT_LOCAL
    assert spy.violations == [] and guards.violations == []
    assert "store" not in guards.calls, "the launcher's validator never saw an unsafe folder"

    hidden_row = rows["hidden-only-review-folder"]
    assert "hidden" in str(tree.item(hidden_row, "values")) and "review folder" in str(tree.item(hidden_row, "values"))
    tree.focus(hidden_row)
    tree.selection_set(hidden_row)
    window.use_folder_button.invoke()
    pump(root)
    assert window.page_name == "checks" and window.store == hidden, "a hidden-only local folder stays selectable"
    assert spy.violations == [] and guards.violations == []


def test_the_chosen_folder_is_rechecked_before_every_store_read(root, folder, guards, monkeypatch):
    spy = FollowSpy(monkeypatch)
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    store = folder["store"]
    assert window.store == store

    def refuse_store():
        spy.watched.append(store)
        guards.refused.append(store)

    def allow_store():
        spy.watched.remove(store)
        guards.refused.remove(store)

    # An ancestor becomes a link between selection and use.
    spy.link(folder["parent"])
    refuse_store()
    mark = len(guards.calls)
    window.case_buttons["DC-02"].invoke()
    wait_until(root, lambda: window.page_name == "blocked")
    assert str(window.blocked_reason.cget("text")) == NOT_LOCAL
    assert not {"store", "integrity", "load"} & set(guards.calls[mark:])
    assert spy.violations == [] and guards.violations == []

    # The database marker becomes a link.
    spy.unlink(folder["parent"])
    spy.link(store / DATABASE_NAME)
    mark = len(guards.calls)
    window.check_again_button.invoke()
    wait_until(root, lambda: window.page_name == "blocked" and len(guards.calls) > mark)
    assert str(window.blocked_reason.cget("text")) == NOT_A_STORE
    assert not {"store", "integrity", "load"} & set(guards.calls[mark:])
    assert spy.violations == [] and guards.violations == []

    # Restored: the case starts and takes its before reading.
    spy.unlink(store / DATABASE_NAME)
    allow_store()
    window.check_again_button.invoke()
    wait_until(root, lambda: window.page_name == "step")
    reads, loads = guards.calls.count("integrity"), guards.calls.count("load")
    assert reads == 1

    # Changed again during the check: no timeline load, and no after reading.
    spy.link(folder["parent"])
    refuse_store()
    window.timeline_button.invoke()
    wait_until(root, lambda: window.page_name == "blocked")
    assert guards.calls.count("load") == loads
    window.blocked_pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert window.attempts[-1].integrity == "incomplete (the after reading did not complete)"
    assert guards.calls.count("integrity") == reads, "the final reading stops before the reader"
    assert spy.violations == [] and guards.violations == []


# Finding 4: folders beyond the first 500 are reachable and still need explicit selection.


def build_many_folders(parent: Path) -> Path:
    parent.mkdir(parents=True)
    for number in range(501):
        (parent / f"folder-{number:03d}").mkdir()
    return new_store(parent / "zz-review-folder")


def child_names(tree, parent):
    return [tree.item(iid, "text") for iid in tree.get_children(parent)]


def test_folders_beyond_the_first_500_are_reachable_by_pointer_and_keyboard(root, folder, guards, tmp_path):
    many = tmp_path / "many"
    last = build_many_folders(many)
    expected = sorted((path.name for path in many.iterdir()), key=lambda name: (name.lower(), name))
    assert len(expected) == 502 and expected[-1] == "zz-review-folder"
    window = open_guide(root, make_plan(folder, guards, folder_roots=lambda: [many]))
    tree = window.chooser_tree

    def open_top():
        top = tree.get_children()[0]
        tree.focus(top)
        tree.item(top, open=True)
        tree.event_generate("<<TreeviewOpen>>")
        pump(root)
        return top

    # Pointer continuation, then Cancel: nothing is selected or opened.
    window.choose_button.invoke()
    pump(root)
    top = open_top()
    names = child_names(tree, top)
    assert len(names) == 501 and names[:500] == expected[:500]
    assert names[-1].startswith("Show more folders"), "the 501st folder needs an actionable continuation"
    more = tree.get_children(top)[-1]
    tree.see(more)
    pump(root)
    x, y, _, height = tree.bbox(more)
    pointer_at(tree, x + 30, y + height // 2, "<ButtonPress-1>")
    pointer_at(tree, x + 30, y + height // 2, "<ButtonRelease-1>")
    pump(root)
    assert child_names(tree, top) == expected, "every folder once, in order, with no gap at the page boundary"
    assert tree.item(tree.focus(), "text") == expected[500]
    assert window.store is None and window.page_name == "chooser", "showing more folders selects nothing"
    window.chooser_cancel_button.invoke()
    pump(root)
    assert window.store is None and "Paused before a review folder was selected" in visible_text(window)
    assert not {"store", "integrity", "load"} & set(guards.calls)

    # Keyboard only: open, go to the continuation, show more, and select the last folder.
    window.handback_back_button.invoke()
    pump(root)
    open_chooser_with_enter(root, window)
    assert root.focus_get() is tree
    key(root, "<Right>")
    top = tree.get_children()[0]
    assert child_names(tree, top)[-1].startswith("Show more folders")
    key(root, "<End>")
    assert tree.item(tree.focus(), "text").startswith("Show more folders")
    key(root, "<Return>")
    assert child_names(tree, top) == expected
    assert tree.item(tree.focus(), "text") == expected[500] and root.focus_get() is tree
    assert window.store is None and window.page_name == "chooser"
    key(root, "<Down>")
    assert tree.item(tree.focus(), "text") == "zz-review-folder"
    key(root, "<Return>")
    assert window.page_name == "checks" and window.store == last


# --- Corrective regressions for the grant on 5c33d4d ------------------------------------------


INTEGRITY_REFUSED = ("The integrity reading met a link, a redirected or cloud file, or an entry that could not be "
                     "checked, and stopped before reading it.")
INTEGRITY_PARTIAL = ("The integrity reading did not return one complete result for every file in the review "
                        "folder.")
INCOMPLETE = "incomplete (the after reading did not complete)"


# Finding 1: a saved restart result is credited only to the launch the operator chose.


def test_a_saved_restart_result_stays_credited_until_the_operator_chooses_again(root, folder, guards):
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    go_to_restart(window, "DC-02")
    attempt = window.active
    number = attempt.step + 1

    first = launch_and_close(window)
    assert first is not None and first.accepted
    window.record_button.invoke()
    pump(root)
    assert window.observe_var.get() == ""
    window.choices[guide.PASSED].invoke()
    window.save_button.invoke()
    pump(root)
    window.previous_button.invoke()
    pump(root)
    assert attempt.step + 1 == number

    second = launch_and_close(window)
    assert second is not None and second.accepted and second.info["pid"] != first.info["pid"]
    assert attempt.restart_verified

    def credited(launch):
        text = f"Passed (fresh viewer launch {launch})"
        assert getattr(attempt, "result_text", lambda n: None)(number) == text
        assert str(window.step_result.cget("text")) == f"Your result: {text}"
        assert f"{number}. Restart: {text}" in str(window.step_progress.cget("text"))
        assert f"Step {number} Restart: {text}" in window.handback_lines()

    window.show_step()
    pump(root)
    credited(1)

    # Reopen the form for launch 2: nothing is selected for this launch.
    window.record_button.invoke()
    pump(root)
    assert window.observe_var.get() == "", "the launch 1 answer is not offered as the answer for launch 2"
    assert str(window.choices[guide.PASSED].cget("state")) == "normal"
    # Save without choosing.
    window.save_button.invoke()
    pump(root)
    assert window.page_name == "observe"
    assert str(window.observe_error.cget("text")) == "Choose one result before saving."
    # Back, then reopen, then leave with Escape.
    window.observe_back_button.invoke()
    pump(root)
    credited(1)
    window.record_button.invoke()
    pump(root)
    assert window.observe_var.get() == ""
    window._on_escape()
    pump(root)
    credited(1)

    # Only an explicit choice of Passed, saved for launch 2, credits launch 2.
    window.record_button.invoke()
    pump(root)
    window.choices[guide.PASSED].invoke()
    window.save_button.invoke()
    pump(root)
    window.previous_button.invoke()
    pump(root)
    credited(2)


# Finding 3: continuation labels keep the original total and absolute position.


def build_folders(parent: Path, count: int, review: str = "zz-review-folder") -> Path:
    parent.mkdir(parents=True)
    for number in range(count):
        (parent / f"folder-{number:04d}").mkdir()
    return new_store(parent / review)


def click_row(tree, iid):
    tree.see(iid)
    pump(tree.winfo_toplevel())
    x, y, _, height = tree.bbox(iid)
    pointer_at(tree, x + 30, y + height // 2, "<ButtonPress-1>")
    pointer_at(tree, x + 30, y + height // 2, "<ButtonRelease-1>")
    pump(tree.winfo_toplevel())


def test_continuation_labels_keep_the_original_total_and_absolute_position(root, folder, guards, tmp_path):
    many = tmp_path / "thousand-and-one"
    last = build_folders(many, 1000)
    expected = sorted((path.name for path in many.iterdir()), key=lambda name: (name.lower(), name))
    assert len(expected) == 1001 and expected[-1] == "zz-review-folder"
    window = open_guide(root, make_plan(folder, guards, folder_roots=lambda: [many]))
    tree = window.chooser_tree

    def labels(top):
        return [name for name in child_names(tree, top) if name.startswith("Show more folders")]

    # Pointer through both continuations, then Cancel: nothing is opened.
    window.choose_button.invoke()
    pump(root)
    top = tree.get_children()[0]
    tree.focus(top)
    tree.item(top, open=True)
    tree.event_generate("<<TreeviewOpen>>")
    pump(root)
    assert labels(top) == ["Show more folders (501 to 1000 of 1001)"]
    click_row(tree, tree.get_children(top)[-1])
    assert labels(top) == ["Show more folders (1001 to 1001 of 1001)"]
    assert child_names(tree, top)[:1000] == expected[:1000]
    assert tree.item(tree.focus(), "text") == expected[500]
    click_row(tree, tree.get_children(top)[-1])
    assert labels(top) == [], "the last page has no continuation"
    assert child_names(tree, top) == expected, "every folder once, in order"
    assert tree.item(tree.focus(), "text") == expected[1000]
    assert window.store is None and window.page_name == "chooser"
    window.chooser_cancel_button.invoke()
    pump(root)
    assert window.store is None and "Paused before a review folder was selected" in visible_text(window)
    assert not {"store", "integrity", "load"} & set(guards.calls)

    # Keyboard only through both continuations, then an explicit selection.
    window.handback_back_button.invoke()
    pump(root)
    open_chooser_with_enter(root, window)
    key(root, "<Right>")
    top = tree.get_children()[0]
    for label, first_new in (("Show more folders (501 to 1000 of 1001)", expected[500]),
                             ("Show more folders (1001 to 1001 of 1001)", expected[1000])):
        key(root, "<End>")
        assert tree.item(tree.focus(), "text") == label
        key(root, "<Key-space>" if first_new == expected[1000] else "<Return>")
        assert tree.item(tree.focus(), "text") == first_new and root.focus_get() is tree
        assert window.store is None
    assert child_names(tree, top) == expected
    key(root, "<Return>")
    assert window.page_name == "checks" and window.store == last


# Finding 2: folders are checked again where each read takes place.


def metadata_probes(spy, path):
    key = FollowSpy.key(path)
    return [entry for entry in spy.log if entry == ("meta", key)]


def test_a_later_chooser_page_rechecks_its_folder_and_rows_before_marking(root, folder, guards, monkeypatch,
                                                                          tmp_path):
    paged = tmp_path / "paged"
    paged.mkdir()
    for number in range(500):
        (paged / f"a-{number:03d}").mkdir()
    hidden = new_store(paged / "p2-hidden-review")
    plain_review = new_store(paged / "p2-plain-review")
    plain = paged / "p2-plain"
    plain.mkdir()
    refused = {}
    for name in ("p2-link", "p2-unknown", "p2-unreadable"):
        refused[name] = paged / name
        refused[name].mkdir()
        (refused[name] / DATABASE_NAME).write_bytes(b"")
    spy = FollowSpy(monkeypatch)
    spy.hidden.add(spy.key(hidden))
    window = open_guide(root, make_plan(folder, guards, folder_roots=lambda: [paged]))
    tree = window.chooser_tree
    window.choose_button.invoke()
    pump(root)
    top = tree.get_children()[0]
    tree.focus(top)
    tree.item(top, open=True)
    tree.event_generate("<<TreeviewOpen>>")
    pump(root)
    more = tree.get_children(top)[-1]
    assert tree.item(more, "text").startswith("Show more folders")

    # After the first page: three page-two folders change.
    spy.link(refused["p2-link"])
    spy.unknown.add(spy.key(refused["p2-unknown"]))
    spy.unreadable.add(spy.key(refused["p2-unreadable"]))
    spy.watched += list(refused.values())
    mark = len(spy.log)
    tree.focus(more)
    window._chooser_enter()
    pump(root)
    after = spy.log[mark:]
    rows = {tree.item(iid, "text"): iid for iid in tree.get_children(top)}
    notes = {name: " ".join(map(str, tree.item(rows[name], "values"))) for name in rows if name.startswith("p2-")}
    assert notes["p2-link"] == "link: unavailable"
    assert notes["p2-unknown"] == "not a plain local folder: unavailable"
    assert notes["p2-unreadable"] == "cannot be checked: unavailable"
    for path in refused.values():
        assert ("meta", spy.key(path)) in after, "each row's own entry is checked when its page is shown"
        assert not metadata_probes(SimpleNamespace(log=after), path / DATABASE_NAME), "no marker probe on a refused row"
        assert tree.get_children(rows[path.name]) == ()
    assert ("meta", spy.key(paged)) in after, "the parent folder is checked again first"
    assert after.index(("meta", spy.key(paged))) < after.index(("meta", spy.key(refused["p2-link"])))
    assert "review folder" in notes["p2-hidden-review"] and "hidden" in notes["p2-hidden-review"]
    assert "review folder" in notes["p2-plain-review"] and notes["p2-plain"] == ""
    assert spy.violations == [], "no lookup, enumeration, or read reached a refused row"
    for name in refused:
        tree.focus(rows[name])
        window.use_folder_button.invoke()
        pump(root)
        assert window.store is None and window.page_name == "chooser"
    tree.focus(rows["p2-hidden-review"])
    window.use_folder_button.invoke()
    pump(root)
    assert window.page_name == "checks" and window.store == hidden

    # The parent folder itself changes after the first page.
    window.other_folder_button.invoke()
    pump(root)
    top = tree.get_children()[0]
    tree.focus(top)
    tree.item(top, open=True)
    tree.event_generate("<<TreeviewOpen>>")
    pump(root)
    more = tree.get_children(top)[-1]
    spy.link(paged)
    spy.watched.append(paged)
    mark = len(spy.log)
    tree.focus(more)
    window._chooser_enter()
    pump(root)
    assert child_names(tree, top)[-1] == "(this folder can no longer be opened)"
    assert not any(entry[1].endswith(os.path.normcase(DATABASE_NAME)) for entry in spy.log[mark:])
    assert spy.violations == []


def child_config(store, run="any-run", size="larger"):
    return io.BytesIO(json.dumps({"store": str(store), "run": run, "size": size}).encode("utf-8") + b"\n")


@pytest.mark.parametrize("rejection", [None, "folder-link", "ancestor-link", "marker-link", "marker-unknown",
                                       "folder-unreadable"])
def test_the_fresh_viewer_checks_the_store_immediately_before_loading(folder, monkeypatch, rejection):
    store = folder["store"]
    spy = FollowSpy(monkeypatch)
    real_loader = tl.load_snapshot
    launched = []

    def loader(path):
        spy.log.append(("load", FollowSpy.key(path)))
        return real_loader(path)

    monkeypatch.setattr(tl, "load_snapshot", loader)
    monkeypatch.setattr(tkview, "launch", lambda snapshot, navigator, **options: launched.append(options) or 0)
    target = {
        "folder-link": store, "ancestor-link": folder["parent"], "marker-link": store / DATABASE_NAME,
        "marker-unknown": store / DATABASE_NAME, "folder-unreadable": store,
    }.get(rejection)
    if rejection in ("folder-link", "ancestor-link", "marker-link"):
        spy.link(target)
    elif rejection == "marker-unknown":
        spy.unknown.add(spy.key(target))
    elif rejection == "folder-unreadable":
        spy.unreadable.add(spy.key(target))
    if rejection is not None:
        spy.watched.append(store)
    out = io.BytesIO()
    code = guide.fresh_viewer_main(child_config(store, folder["dc02"]["run_id"]), out)
    loads = [entry for entry in spy.log if entry[0] == "load"]
    if rejection is None:
        assert code == 0 and launched == [{"size": "larger", "on_ready": launched[0]["on_ready"]}]
        order = spy.log
        marker = ("meta", spy.key(store / DATABASE_NAME))
        assert marker in order and loads == [("load", spy.key(store))]
        assert order.index(("meta", spy.key(store))) < order.index(marker) < order.index(loads[0]), \
            "the folder, then its marker, are checked immediately before the load"
    else:
        assert code == 1
        reply = out.getvalue().decode("utf-8")
        assert json.loads(reply) == {"ready": False, "error": "store_unreadable"}
        assert str(store) not in reply and "\\" not in reply, "the failure carries no path"
        assert loads == [] and launched == [], "the loader is never called after a refusal"
        assert spy.violations == []


CHILD_REFUSING_ITS_STORE = r"""
import sys
from pathlib import Path
import triage_core.checklist_review_guide_tk as guide
store, flag = Path(sys.argv[1]), Path(sys.argv[2])
probe = getattr(guide, "_entry_metadata", None)
if probe is not None:
    def simulated(path, _probe=probe):
        if Path(path) == store:
            return guide.EntryInfo(0x10 | 0x400, 0xA0000003)
        return _probe(path)
    guide._entry_metadata = simulated
def loader(path):
    flag.write_text("the loader was called", encoding="utf-8")
    raise SystemExit(9)
guide.timeline.load_snapshot = loader
sys.exit(guide.fresh_viewer_main())
"""


def test_a_fresh_viewer_that_refuses_its_store_leaves_the_restart_unverified(root, folder, guards, tmp_path):
    flag = tmp_path / "loader-called.txt"
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    go_to_restart(window, "DC-02")
    attempt = window.active
    window.hooks = dataclasses.replace(window.hooks, viewer_command=[
        sys.executable, "-c", CHILD_REFUSING_ITS_STORE, str(folder["store"]), str(flag)])
    viewer = launch_and_close(window)
    assert viewer is not None and not viewer.accepted
    assert not flag.exists(), "the child stopped before its snapshot loader"
    assert viewer.info == {"ready": False, "error": "store_unreadable"}
    assert not attempt.restart_verified
    assert "did not open (store_unreadable)" in str(window.step_note.cget("text"))
    assert passed_choice_state(window) == ("disabled", "")


def launcher_snapshot(root, log=None):
    """The staged launcher's ``snapshot(root)``, step for step: walk, open each
    file by pathname, and hash it. ``log`` records each open and hash."""
    def raise_error(error):
        raise error

    files = {}
    for folder_name, _, names in os.walk(root, onerror=raise_error, followlinks=False):
        for name in names:
            path = Path(folder_name) / name
            with path.open("rb") as handle:
                if log is not None:
                    log.append(("open", path.relative_to(root).as_posix()))
                before = os.fstat(handle.fileno())
                digest = hashlib.file_digest(handle, "sha256").digest()
                after = os.fstat(handle.fileno())
                if log is not None:
                    log.append(("hash", path.relative_to(root).as_posix()))
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise OSError("changed during the reading")
            files[path.relative_to(root)] = (after.st_size, after.st_mtime_ns, digest)
    return files


def nested_artifact(store):
    files = sorted(path for path in (store / "artifacts").rglob("*") if path.is_file())
    assert files and len(files[0].relative_to(store).parts) >= 4, "the fixture has nested artifact folders"
    return files[0]


# --- Corrective regressions for the grant on 3df1a1c ------------------------------------------


def manifest_by_pathname(root, log=None):
    """Every file opened by pathname and hashed, in the manifest shape the
    guide validates: {relative name: (size, modification time, SHA-256)}."""
    result = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file():
            data = path.read_bytes()
            if log is not None:
                log.append(path.relative_to(root).as_posix())
            info = path.stat()
            result[path.relative_to(root).as_posix()] = (info.st_size, info.st_mtime_ns,
                                                         hashlib.sha256(data).hexdigest())
    return result


class ArtifactPathnameReads:
    """Records reads by pathname (``Path.read_bytes``, ``Path.open``, ``open``)
    of any file below ``folder``. Defined here so it also runs on parents."""

    def __init__(self, monkeypatch, folder):
        import builtins

        self.base = os.path.normcase(os.path.abspath(folder)) + os.sep
        self.reads = []
        for owner, name in ((pathlib.Path, "read_bytes"), (pathlib.Path, "open"), (builtins, "open")):
            original = getattr(owner, name)

            def wrapper(*args, _original=original, **kwargs):
                if args and not isinstance(args[0], int):
                    try:
                        target = os.path.normcase(os.path.abspath(os.fspath(args[0])))
                    except TypeError:
                        target = ""
                    if target.startswith(self.base):
                        self.reads.append(target)
                return _original(*args, **kwargs)

            monkeypatch.setattr(owner, name, wrapper)


def relative_names(paths, store):
    return {Path(os.path.relpath(path, store)).as_posix() for path in paths}


# Finding 1: integrity checks follow the object actually read.


def test_both_readings_use_the_verified_reader_with_the_launcher_hook_shape(root, folder, guards, monkeypatch):
    store = folder["store"]
    staged_calls = []

    def staged(root_path):  # the staged launcher's callback, read_integrity=snapshot
        staged_calls.append(root_path)
        return launcher_snapshot(root_path)

    expected = manifest_by_pathname(store)
    assert len(expected) > 10 and any(name.count("/") >= 3 for name in expected), "nested folders and files"
    double = IODouble(monkeypatch) if IODouble else None
    window = open_guide(root, launcher_shaped_plan(folder, guards, staged))
    choose(window, folder)
    start(window, "DC-02")
    assert staged_calls == [], "the launcher's pathname reader does not perform the before reading"
    assert window.active.before == expected, "size, modification time, and SHA-256 for every file"
    if double is not None:
        assert relative_names(double.read, store) == set(expected), "every file read through a verified handle"
        double.read.clear()
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert staged_calls == [], "nor the after reading"
    assert window.attempts[-1].integrity == "no differences"
    if double is not None:
        assert relative_names(double.read, store) == set(expected)


def swap_file(path, data):
    def action():
        fresh = path.with_name(path.name + ".swap")
        fresh.write_bytes(data)
        os.replace(fresh, path)
    return action


def swap_folder(path):
    """Replace a folder with a new folder object holding copies of its files."""
    def action():
        aside = path.with_name(path.name + ".aside")
        os.replace(path, aside)
        path.mkdir()
        for item in aside.iterdir():
            (path / item.name).write_bytes(item.read_bytes())
    return action


def install_change(monkeypatch, condition, target, reading):
    """Arrange ``condition`` for ``target`` between being checked and being
    read: through the verified reader's I/O doubles where they exist, and
    otherwise at the parent's own check, which runs while its reader opens files."""
    other_bytes = b"bytes of a different object\n"
    actions = {
        "swapped-file": lambda: swap_file(target, other_bytes),
        "swapped-folder": lambda: swap_folder(target.parent),
        "changed-before-open": lambda: (lambda: target.open("ab").write(b"!")),
    }
    if IODouble is not None:
        double = IODouble(monkeypatch)
        if condition == "swapped-file":
            double.swap_before_open(target, actions[condition]())
        elif condition == "swapped-folder":
            double.swap_before_open(target.parent, actions[condition]())
        elif condition == "changed-before-open":
            double.during_read[os.path.normcase(os.path.abspath(target))] = actions[condition]()
        elif condition == "reparse-entry":
            double.mark(target, REPARSE)
        elif condition == "unknown-attribute":
            double.mark(target, UNKNOWN)
        elif condition == "identity-unavailable":
            double.unavailable(target)
        return double
    real = guide._entry_metadata
    watched = os.path.normcase(os.path.abspath(target.parent if condition == "swapped-folder" else target))
    pending = {"action": actions.get(condition, lambda: None)()}

    def at_the_parents_check(path):
        if reading["active"] and os.path.normcase(os.path.abspath(path)) == watched and pending["action"]:
            action, pending["action"] = pending["action"], None
            action()
        return real(path)

    monkeypatch.setattr(guide, "_entry_metadata", at_the_parents_check)
    return None


@pytest.mark.parametrize("condition", ["swapped-file", "swapped-folder", "changed-before-open", "reparse-entry",
                                       "unknown-attribute", "identity-unavailable"])
def test_a_before_reading_that_meets_a_changed_or_unverifiable_object_blocks_the_check(root, folder, guards,
                                                                                      monkeypatch, condition):
    store = folder["store"]
    target = nested_artifact(store)
    reading = {"active": False}

    def staged(root_path):
        reading["active"] = True
        try:
            return launcher_snapshot(root_path)
        finally:
            reading["active"] = False

    window = open_guide(root, launcher_shaped_plan(folder, guards, staged))
    choose(window, folder)
    double = install_change(monkeypatch, condition, target, reading)
    window.case_buttons["DC-02"].invoke()
    wait_until(root, lambda: window.page_name in ("blocked", "step"))
    assert window.page_name == "blocked", f"the before reading accepted the {condition} object"
    # Through the I/O doubles, "changed-before-open" changes the file while it is
    # read, so its final consistency check fails after the read took place.
    changed_while_read = condition == "changed-before-open" and double is not None
    assert str(window.blocked_reason.cget("text")) == (INTEGRITY_CHANGED if changed_while_read else INTEGRITY_REFUSED)
    assert window.attempts == [] and window.active is None
    if double is not None:
        if condition == "swapped-folder":
            assert not double.was_listed(target.parent) and not double.read_below(target.parent), \
                "the swapped folder is neither listed nor read"
        elif condition != "changed-before-open":
            assert not double.was_read(target), "the refused object's content is never read"


def test_a_changed_object_in_the_after_reading_reports_incomplete_and_keeps_the_results(root, folder, guards,
                                                                                        monkeypatch):
    store = folder["store"]
    target = nested_artifact(store)
    reading = {"active": False}

    def staged(root_path):
        reading["active"] = True
        try:
            return launcher_snapshot(root_path)
        finally:
            reading["active"] = False

    window = open_guide(root, launcher_shaped_plan(folder, guards, staged))
    choose(window, folder)
    start(window, "DC-02")
    record(window, guide.FAILED)
    recorded = dict(window.active.results)
    double = install_change(monkeypatch, "swapped-file", target, reading)
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    attempt = window.attempts[-1]
    assert attempt.integrity == INCOMPLETE, f"the after reading reported {attempt.integrity!r}"
    assert attempt.results == recorded
    if double is not None:
        assert not double.was_read(target)


# Finding 2: nested timeline evidence is read through the same boundary.


def artifact_file(store, ref):
    return store / "artifacts" / "sha256" / ref.sha256[:2] / ref.sha256


def human_note(folder):
    return artifact_file(folder["store"], folder["humans"][0].artifacts["note"])


@pytest.mark.parametrize("refused", [False, True])
def test_the_guide_reads_nested_evidence_through_verified_objects(root, folder, guards, monkeypatch, refused):
    store = folder["store"]
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    start(window, "DC-02")
    pathname = ArtifactPathnameReads(monkeypatch, store / "artifacts")
    double = IODouble(monkeypatch) if IODouble else None
    note = human_note(folder)
    if refused and double is not None:
        double.mark(note, REPARSE)
    mount(window, window.timeline_button)
    view = window.timeline
    view.open_item_button.invoke()
    pump(root)
    assert pathname.reads == [], "no nested evidence is read by pathname"
    model = folder["model"].event_id
    view.open_details(model)
    pump(root)
    assert SEALED_REASON in view.details_text.get("1.0", "end"), "the model output is displayed"
    view.open_details(folder["humans"][0].event_id)
    pump(root)
    body = view.details_text.get("1.0", "end")
    if refused:
        assert "Note: [evidence_missing]" in body and NOTE_SENTINEL not in body
        assert double is None or not double.was_read(note), "a refused note is never read"
    else:
        assert NOTE_SENTINEL in body
    if double is not None:
        assert double.was_read(artifact_file(store, folder["model"].artifacts["output"]))
        assert double.was_read(artifact_file(store, folder["dc02"]["events"][("attempt", "started")].artifacts["case"]))
        assert len(set(double.read)) >= 10, "case, request, output, and note evidence across the runs"
    assert pathname.reads == []


def test_the_run_list_reads_nested_evidence_through_verified_objects(root, folder, guards, monkeypatch):
    store = folder["store"]
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    start(window, "DC-03")
    while window.active.case.steps[window.active.step].kind != guide.STEP_RUN_LIST:
        window.next_button.invoke()
        pump(root)
    pathname = ArtifactPathnameReads(monkeypatch, store / "artifacts")
    double = IODouble(monkeypatch) if IODouble else None
    if double is not None:
        double.mark(human_note(folder), REPARSE)
    window.run_list_button.invoke()
    wait_until(root, lambda: window.page_name == "timeline")
    assert window.timeline.nav.level == "runs"
    assert pathname.reads == [], "no nested evidence is read by pathname"
    if double is not None:
        assert not double.was_read(human_note(folder))
        assert len(set(double.read)) >= 10


@pytest.mark.parametrize("refused", [False, True])
def test_the_fresh_viewer_reads_nested_evidence_through_verified_objects(folder, monkeypatch, refused):
    store = folder["store"]
    shown = []
    monkeypatch.setattr(tkview, "launch", lambda snapshot, navigator, **options: shown.append(snapshot) or 0)
    pathname = ArtifactPathnameReads(monkeypatch, store / "artifacts")
    double = IODouble(monkeypatch) if IODouble else None
    if refused and double is not None:
        double.mark(human_note(folder), REPARSE)
    out = io.BytesIO()
    assert guide.fresh_viewer_main(child_config(store, folder["dc02"]["run_id"]), out) == 0
    assert pathname.reads == [], "no nested evidence is read by pathname"
    timeline = shown[0].timeline(folder["dc02"]["run_id"])
    details = timeline.details_for(folder["humans"][0].event_id).text()
    assert SEALED_REASON in timeline.details_for(folder["model"].event_id).text()
    if refused:
        assert "Note: [evidence_missing]" in details and NOTE_SENTINEL not in details
        assert double is None or not double.was_read(human_note(folder))
    else:
        assert NOTE_SENTINEL in details


# Finding 3: each reading must return one completed result for every file.


def defective_reader(kind, *, from_call=1):
    """Opens and hashes every file, then returns a defective manifest from
    the ``from_call``-th reading on. Where the verified reader exists, the
    rows start from its result, so the reading keeps the folder identity it
    was bound to and only the row defect differs."""
    state = {"calls": 0}

    def reader(root):
        state["calls"] += 1
        manifest = verified_manifest(root) if readonly is not None else manifest_by_pathname(root)
        if state["calls"] < from_call:
            return manifest
        last = sorted(manifest)[-1]
        if kind == "omitted-row":
            manifest.pop(last)
        elif kind == "wrong-key":
            manifest["artifacts/sha256/zz/not-a-stored-file"] = manifest.pop(last)
        elif kind == "unfinished-digest":
            size, mtime, digest = manifest[last]
            manifest[last] = (size, mtime, digest[:40])
        elif kind == "interrupted":
            raise OSError("simulated: the reading stopped part way")
        return manifest

    reader.state = state
    return reader


@pytest.mark.parametrize("kind", ["omitted-row", "wrong-key", "unfinished-digest", "interrupted"])
def test_a_partial_before_reading_blocks_the_check(root, folder, guards, kind):
    expected = manifest_by_pathname(folder["store"])
    reader = defective_reader(kind)
    window = open_guide(root, plan_with_reader(folder, guards, reader))
    choose(window, folder)
    window.case_buttons["DC-02"].invoke()
    wait_until(root, lambda: window.page_name in ("blocked", "step"))
    if window.page_name == "step":
        window.pause_button.invoke()
        wait_until(root, lambda: window.page_name == "handback")
        pytest.fail(f"a {kind} before reading of {len(expected)} files was accepted, and the check then "
                    f"reported {window.attempts[-1].integrity!r}")
    assert str(window.blocked_reason.cget("text")) == INTEGRITY_PARTIAL
    assert window.attempts == []


@pytest.mark.parametrize("kind", ["omitted-row", "wrong-key", "unfinished-digest", "interrupted"])
def test_a_partial_after_reading_reports_incomplete_and_keeps_the_results(root, folder, guards, kind):
    reader = defective_reader(kind, from_call=2)
    window = open_guide(root, plan_with_reader(folder, guards, reader))
    choose(window, folder)
    start(window, "DC-02")
    record(window, guide.FAILED)
    recorded = dict(window.active.results)
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    attempt = window.attempts[-1]
    assert attempt.integrity == INCOMPLETE, f"a {kind} after reading reported {attempt.integrity!r}"
    assert attempt.results == recorded and reader.state["calls"] == 2


# Finding 4: the fresh child's refusals are fixed, path-free, and leave the restart unverified.


CHILD_WITH_ANOTHER_FOLDER = r"""
import io, json, sys
import triage_core.checklist_review_guide_tk as guide
config = json.loads(sys.stdin.buffer.readline().decode("utf-8"))
config["store"] = sys.argv[1]
sys.exit(guide.fresh_viewer_main(io.BytesIO(json.dumps(config).encode("utf-8") + b"\n"), sys.stdout.buffer))
"""


@pytest.mark.parametrize(("case", "code"), [("ordinary-folder-without-marker", "store_missing"),
                                            ("refused-existing-entry", "store_unreadable")])
def test_fresh_child_refusals_report_a_fixed_code_and_leave_the_restart_unverified(root, folder, guards, monkeypatch,
                                                                                  tmp_path, case, code):
    store = folder["store"]
    loads = []
    real_loader = tl.load_snapshot
    monkeypatch.setattr(tl, "load_snapshot", lambda path: loads.append(path) or real_loader(path))
    ordinary = tmp_path / "an-ordinary-local-folder"
    ordinary.mkdir()
    if case == "ordinary-folder-without-marker":
        target, command = ordinary, [sys.executable, "-c", CHILD_WITH_ANOTHER_FOLDER, str(ordinary)]
    else:
        target = store
        command = [sys.executable, "-c", CHILD_REFUSING_ITS_STORE, str(store), str(tmp_path / "loaded.txt")]
        spy = FollowSpy(monkeypatch)
        spy.link(store)

    out = io.BytesIO()
    assert guide.fresh_viewer_main(child_config(target, folder["dc02"]["run_id"]), out) == 1
    reply = out.getvalue().decode("utf-8")
    assert json.loads(reply) == {"ready": False, "error": code}
    assert str(target) not in reply and "\\" not in reply and loads == []

    if case == "refused-existing-entry":
        monkeypatch.undo()  # the guide itself must still accept the real store
    window = open_guide(root, make_plan(folder, guards))
    choose(window, folder)
    go_to_restart(window, "DC-02")
    window.hooks = dataclasses.replace(window.hooks, viewer_command=command)
    viewer = launch_and_close(window)
    assert viewer is not None and not viewer.accepted
    assert viewer.process.returncode == 1 and viewer.info == {"ready": False, "error": code}
    assert not window.active.restart_verified
    assert f"did not open ({code})" in str(window.step_note.cget("text"))
    assert passed_choice_state(window) == ("disabled", "")


def test_directory_entry_metadata_reports_a_real_junction_without_following_it(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows junctions only")
    target = tmp_path / "junction-target"
    target.mkdir()
    (target / DATABASE_NAME).write_bytes(b"")
    junction = tmp_path / "junction"
    made = subprocess_run_quiet(["cmd", "/c", "mklink", "/J", str(junction), str(target)])
    if made != 0 or not junction.exists():
        pytest.skip("this account could not create a junction")
    info = guide._entry_metadata(junction)
    assert info.attributes & 0x400 and info.reparse_tag == 0xA0000003, "the junction's own entry is reported"
    assert not info.plain and info.is_dir
    with pytest.raises(guide.Blocked):
        guide.check_local_folder(junction, marker=True)
    with pytest.raises(guide.Blocked):
        guide.read_store_integrity(junction, lambda root: pytest.fail("the reader ran on a junction"))
    if readonly is not None:
        # The handle-based reader sees the real junction from the opened object itself.
        with pytest.raises(readonly.ReadRefused):
            readonly.Folder.open_root(junction)
        from triage_core.checklist_review_store import ReviewStore, StoreError

        with pytest.raises(StoreError) as raised:
            ReviewStore.open_readonly(junction)
        assert raised.value.reason_code == "store_unreadable"


def subprocess_run_quiet(command):
    import subprocess

    return subprocess.run(command, capture_output=True, timeout=60).returncode


# --- Corrective regressions for the grant on f0232cd ------------------------------------------
#
# Every check here runs the guide's own reading path with the staged launcher's
# hook shape (``read_integrity=<pathname reader>``, no other integrity seam),
# over the ordinary disposable store in the Windows temporary directory. The
# I/O doubles from ``test_checklist_review_store`` record which folder object
# each pass opened and how many bytes each file delivered, and give the
# deterministic responses named in each case.

INTEGRITY_INTERRUPTED = ("The integrity reading was interrupted part way through reading a file, so the reading is "
                         "incomplete.")
INTEGRITY_CHANGED = ("The integrity reading read a file but could not confirm that it stayed the same while it was "
                     "read, so the reading is incomplete.")
INTEGRITY_UNCONFIRMED = ("The integrity reading read the review folder but could not confirm the result with a "
                         "second listing of the same folder, so the reading is incomplete.")
INTEGRITY_NO_DATABASE = "The integrity reading did not find checklist_review.sqlite3 in the review folder."
RUNBOOK = PROJECT_ROOT / "docs" / "operations" / "checklist-review-timeline.md"


def key_of(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def reads_of(double, path):
    return sum(1 for item in double.read if key_of(item) == key_of(path))


def roots_by_pass(double):
    return [(Path(path).name, identity) for path, identity in double.roots]


def no_staged_reader(calls):
    def staged(root_path):  # the staged launcher's read_integrity callback
        calls.append(root_path)
        return launcher_snapshot(root_path)
    return staged


def start_or_block(window, case_id="DC-02"):
    window.case_buttons[case_id].invoke()
    wait_until(window.root, lambda: window.page_name in ("blocked", "step"))
    return window.page_name


def pause_after_recording(window, install):
    """Start DC-02 with a clean before reading, record an observation, then
    install a condition and pause, so the condition meets the after reading."""
    start(window, "DC-02")
    record(window, guide.FAILED)
    recorded = dict(window.active.results)
    install()
    window.pause_button.invoke()
    wait_until(window.root, lambda: window.page_name == "handback")
    return window.attempts[-1], recorded


def assert_incomplete_with(window, attempt, recorded, detail, context):
    assert attempt.integrity == INCOMPLETE, f"{context}: the after reading reported {attempt.integrity!r}"
    assert attempt.results == recorded, "the recorded observations are kept"
    shown = str(window.handback_integrity.cget("text"))
    assert shown == f"Store integrity for DC-02: {INCOMPLETE}. {detail}", f"{context}: the handback showed {shown!r}"
    assert str(window.handback_integrity.cget("style")) == "Error.TLabel"
    lines = window.handback_text_value().splitlines()
    assert "Step 1 Saved human decision: Failed" in lines
    assert lines.count(f"Store integrity: {INCOMPLETE}") == 1, "one final comparison"


# Finding 1: both passes of each reading cover the complete inventory of one folder.


def test_each_reading_binds_both_passes_to_the_same_ordinary_store(root, folder, guards, monkeypatch):
    store = folder["store"]
    staged = []
    window = open_guide(root, launcher_shaped_plan(folder, guards, no_staged_reader(staged)))
    choose(window, folder)
    double = IODouble(monkeypatch)
    start(window, "DC-02")
    before = window.active.before
    assert before == manifest_by_pathname(store) and DATABASE_NAME in before, "every file, with the database row"
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert window.attempts[0].integrity == "no differences"

    window.handback_back_button.invoke()
    start(window, "DC-03")
    (store / "fixture-benign-change.txt").write_text("a deliberate benign change", encoding="utf-8")
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert window.attempts[1].integrity == "differences found"
    assert staged == [], "the launcher's pathname reader performs no reading"

    # Four readings, two passes each (hashing, then inventory): one root open per pass.
    passes = roots_by_pass(double)
    assert len(passes) == 8 and {key_of(path) for path, _ in double.roots} == {key_of(store)}, passes
    assert len({identity for _, identity in passes}) == 1, f"every pass opened the same folder object: {passes}"
    for attempt in window.attempts:
        bound = getattr(attempt.before, "root", None)
        assert bound is not None and (bound.volume, bound.file_id) == passes[0][1], \
            "each reading records the folder object both of its passes used"


def install_inventory_condition(double, store, condition):
    """A deterministic response for one inventory condition. Pass 1 of a
    reading is the hashing pass and pass 2 the separate inventory."""
    target = nested_artifact(store)

    def repeat_target(on_pass):
        def rewrite(entries, call):
            if call != on_pass:
                return entries
            return entries + [entry for entry in entries if entry.name == target.name]
        return rewrite

    def another_folder(identity, call):
        return dataclasses.replace(identity, file_id=identity.file_id ^ 1) if call == 2 else identity

    def unverifiable(identity, call):
        if call == 2:
            raise OSError("simulated: the folder identity is not available")
        return identity

    if condition == "database-missing-from-both-passes":
        double.rewrite_listing(store, lambda entries, call: [entry for entry in entries
                                                             if entry.name != DATABASE_NAME])
    elif condition == "repeated-name-in-hashing-pass":
        double.rewrite_listing(target.parent, repeat_target(1))
    elif condition == "repeated-name-in-inventory-pass":
        double.rewrite_listing(target.parent, repeat_target(2))
    elif condition == "inventory-of-another-folder":
        double.rewrite_root_identity(store, another_folder)
    elif condition == "inventory-folder-unverifiable":
        double.rewrite_root_identity(store, unverifiable)
    return target


INVENTORY_CONDITIONS = {
    "database-missing-from-both-passes": INTEGRITY_NO_DATABASE,
    "repeated-name-in-hashing-pass": INTEGRITY_REFUSED,
    "repeated-name-in-inventory-pass": INTEGRITY_UNCONFIRMED,
    "inventory-of-another-folder": INTEGRITY_UNCONFIRMED,
    "inventory-folder-unverifiable": INTEGRITY_UNCONFIRMED,
}


@pytest.mark.parametrize("condition", list(INVENTORY_CONDITIONS))
def test_an_inventory_defect_in_the_before_reading_blocks_the_check(root, folder, guards, monkeypatch, condition):
    store = folder["store"]
    staged = []
    window = open_guide(root, launcher_shaped_plan(folder, guards, no_staged_reader(staged)))
    choose(window, folder)
    double = IODouble(monkeypatch)
    target = install_inventory_condition(double, store, condition)
    if start_or_block(window) == "step":
        before = window.active.before
        pytest.fail(f"{condition}: the before reading was accepted with {len(before)} rows, database row "
                    f"{'present' if DATABASE_NAME in before else 'absent'}, the repeated file read "
                    f"{reads_of(double, target)} time(s), roots by pass {roots_by_pass(double)}")
    shown = str(window.blocked_reason.cget("text"))
    assert shown == INVENTORY_CONDITIONS[condition], f"{condition}: the guide said {shown!r}"
    assert window.attempts == [] and window.active is None and staged == []
    assert len(double.roots) <= 2, "one reading, at most one root open per pass"
    if condition == "repeated-name-in-hashing-pass":
        assert reads_of(double, target) == 0, "the repeated listing is refused before the file is read at all"


@pytest.mark.parametrize("condition", list(INVENTORY_CONDITIONS))
def test_an_inventory_defect_in_the_after_reading_reports_incomplete(root, folder, guards, monkeypatch, condition):
    store = folder["store"]
    staged = []
    window = open_guide(root, launcher_shaped_plan(folder, guards, no_staged_reader(staged)))
    choose(window, folder)
    double = IODouble(monkeypatch)
    attempt, recorded = pause_after_recording(window, lambda: install_inventory_condition(double, store, condition))
    context = f"{condition} (roots by pass {roots_by_pass(double)})"
    assert_incomplete_with(window, attempt, recorded, INVENTORY_CONDITIONS[condition], context)
    assert staged == []


@pytest.mark.parametrize("phase", ["before", "after"])
def test_a_reading_that_reports_no_folder_identity_is_not_accepted(root, folder, guards, phase):
    calls = {"count": 0}

    def unbound(path):
        """Every name, size, time, and digest, but no record of the folder read."""
        calls["count"] += 1
        manifest = verified_manifest(path)
        return dict(manifest) if phase == "before" or calls["count"] > 1 else manifest

    window = open_guide(root, plan_with_reader(folder, guards, unbound))
    choose(window, folder)
    if phase == "before":
        if start_or_block(window) == "step":
            pytest.fail("a reading with no folder identity was accepted as the before reading")
        assert str(window.blocked_reason.cget("text")) == INTEGRITY_UNCONFIRMED
        assert window.attempts == []
    else:
        attempt, recorded = pause_after_recording(window, lambda: None)
        assert_incomplete_with(window, attempt, recorded, INTEGRITY_UNCONFIRMED, "unbound after reading")


# Finding 3: the guide says how far a failed reading got.


READ_PHASES = {
    "refused-before-content": INTEGRITY_REFUSED,
    "interrupted-after-two-bytes": INTEGRITY_INTERRUPTED,
    "changed-while-read": INTEGRITY_CHANGED,
}


def install_read_phase(double, target, phase):
    if phase == "refused-before-content":
        double.unavailable(target)  # opened, but its identity cannot be checked: no content is read
    elif phase == "interrupted-after-two-bytes":
        double.fail_read(target, 2)
    else:
        double.during_read[key_of(target)] = lambda: target.open("ab").write(b"!")


def assert_bytes_for(double, target, phase):
    delivered = double.bytes_delivered(target)
    if phase == "refused-before-content":
        assert delivered == 0 and reads_of(double, target) == 0
    elif phase == "interrupted-after-two-bytes":
        assert delivered == 2 == double.failed_after_bytes(target)
    else:
        assert delivered > target.stat().st_size - 2, "the whole file was read before the final check"


@pytest.mark.parametrize("phase", list(READ_PHASES))
def test_a_failed_before_reading_says_how_far_it_got(root, folder, guards, monkeypatch, phase):
    store = folder["store"]
    target = nested_artifact(store)
    staged = []
    window = open_guide(root, launcher_shaped_plan(folder, guards, no_staged_reader(staged)))
    choose(window, folder)
    double = IODouble(monkeypatch)
    install_read_phase(double, target, phase)
    assert start_or_block(window) == "blocked", f"{phase}: the before reading was accepted"
    shown = str(window.blocked_reason.cget("text"))
    delivered = double.bytes_delivered(target)
    assert shown == READ_PHASES[phase], f"{phase} after {delivered} byte(s): the guide said {shown!r}"
    assert str(store) not in shown and "\\" not in shown, "fixed, path-free text"
    assert_bytes_for(double, target, phase)
    assert window.attempts == [] and staged == []


@pytest.mark.parametrize("phase", list(READ_PHASES))
def test_a_failed_after_reading_says_how_far_it_got_and_keeps_the_results(root, folder, guards, monkeypatch, phase):
    store = folder["store"]
    target = nested_artifact(store)
    staged = []
    window = open_guide(root, launcher_shaped_plan(folder, guards, no_staged_reader(staged)))
    choose(window, folder)
    doubles = []

    def install():  # observe the after reading only
        doubles.append(IODouble(monkeypatch))
        install_read_phase(doubles[0], target, phase)

    attempt, recorded = pause_after_recording(window, install)
    double = doubles[0]
    context = f"{phase} after {double.bytes_delivered(target)} byte(s)"
    assert_incomplete_with(window, attempt, recorded, READ_PHASES[phase], context)
    assert_bytes_for(double, target, phase)
    assert staged == []


def test_the_runbook_quotes_each_integrity_message():
    text = " ".join(RUNBOOK.read_text(encoding="utf-8").split())
    for message in (INTEGRITY_REFUSED, INTEGRITY_INTERRUPTED, INTEGRITY_CHANGED, INTEGRITY_UNCONFIRMED,
                    INTEGRITY_NO_DATABASE, INTEGRITY_PARTIAL, INCOMPLETE):
        assert f"`{message}`" in text, f"the runbook does not quote: {message}"
    for name in ("INTEGRITY_REFUSED", "INTEGRITY_INTERRUPTED", "INTEGRITY_CHANGED", "INTEGRITY_UNCONFIRMED",
                 "INTEGRITY_NO_DATABASE", "INTEGRITY_PARTIAL", "INTEGRITY_INCOMPLETE"):
        assert getattr(guide, name, None) == globals().get(name, INCOMPLETE), f"guide.{name} matches the runbook"


# --- Corrective regressions for the grant on 82a4972: Windows filenames -------------------------
#
# Each check runs the guide's ordinary integrity path with the staged
# launcher's hook shape over the disposable store in the Windows temporary
# directory. Windows (NTFS) keeps ``Maße.txt`` and ``Masse.txt`` as two files,
# although ``str.casefold`` maps both to ``masse.txt``, and its
# case-insensitive lookup resolves ``checklist_review.sqlite3`` to a database
# stored as ``CHECKLIST_REVIEW.SQLITE3``. ``PassRecorder`` keeps what each pass
# of each reading returned, so each pass is checked on its own.

SHARP_S = "Maße.txt"
DOUBLE_S = "Masse.txt"
STORED_SPELLING = "CHECKLIST_REVIEW.SQLITE3"


def write_folding_pair(store):
    """Write ``Maße.txt`` and ``Masse.txt`` with different bytes and confirm
    that the file system keeps two files. Returns their SHA-256s."""
    contents = {SHARP_S: b"fixture: sharp s\n", DOUBLE_S: b"fixture: double s\n"}
    for name, data in contents.items():
        (store / name).write_bytes(data)
    listed = sorted(name for name in os.listdir(store) if name in contents)
    assert SHARP_S.casefold() == DOUBLE_S.casefold(), "the pair is equal under casefold"
    assert listed == sorted(contents), f"the file system lists both native names: {listed!r}"
    assert os.stat(store / SHARP_S).st_ino != os.stat(store / DOUBLE_S).st_ino, "two file identities"
    return {name: hashlib.sha256((store / name).read_bytes()).hexdigest() for name in contents}


def database_under_stored_spelling(store):
    """Give the closed fixture store's database the on-disk spelling
    ``CHECKLIST_REVIEW.SQLITE3`` and confirm that the canonical name resolves
    to that same file."""
    os.rename(store / DATABASE_NAME, store / STORED_SPELLING)
    listed = [name for name in os.listdir(store) if name.lower() == DATABASE_NAME]
    assert listed == [STORED_SPELLING], f"stored spelling {listed!r}"
    if not (store / DATABASE_NAME).exists():
        pytest.skip("case-sensitive fixture folder: checklist_review.sqlite3 does not name CHECKLIST_REVIEW.SQLITE3")
    assert os.path.samefile(store / DATABASE_NAME, store / STORED_SPELLING)


class PassRecorder:
    """Keeps what each pass of each integrity reading returned, in order:
    ``hashing`` (the verified reader's manifest) and ``inventory``."""

    def __init__(self, monkeypatch):
        self.passes = []
        for name, kind in (("read_manifest", "hashing"), ("read_inventory", "inventory")):
            original = getattr(readonly, name)

            def wrapper(*args, _original=original, _kind=kind, **kwargs):
                result = _original(*args, **kwargs)
                self.passes.append((_kind, result))
                return result

            monkeypatch.setattr(readonly, name, wrapper)

    def names(self, index):
        kind, result = self.passes[index]
        return set(result) if kind == "hashing" else set(result.names)

    def last_manifest(self):
        return next(result for kind, result in reversed(self.passes) if kind == "hashing")


def blocked_text(window):
    return str(window.blocked_reason.cget("text"))


def after_reading_with(window, install, context):
    """``pause_after_recording``, failing at once if the before reading is refused."""
    if start_or_block(window) != "step":
        pytest.fail(f"{context}: the before reading was refused: {blocked_text(window)!r}")
    record(window, guide.FAILED)
    recorded = dict(window.active.results)
    install()
    window.pause_button.invoke()
    wait_until(window.root, lambda: window.page_name == "handback")
    return window.attempts[-1], recorded


# Finding 1: distinct native names stay distinct.


def test_two_files_that_only_casefold_would_merge_stay_two_rows_in_both_passes(root, folder, guards, monkeypatch):
    store = folder["store"]
    digests = write_folding_pair(store)
    staged = []
    window = open_guide(root, launcher_shaped_plan(folder, guards, no_staged_reader(staged)))
    choose(window, folder)
    passes = PassRecorder(monkeypatch)
    if start_or_block(window) != "step":
        pytest.fail(f"the before reading of a store holding {SHARP_S!r} and {DOUBLE_S!r} was refused: "
                    f"{blocked_text(window)!r}")
    before = window.active.before
    assert [kind for kind, _ in passes.passes] == ["hashing", "inventory"]
    for index, (kind, _) in enumerate(passes.passes):
        assert {SHARP_S, DOUBLE_S} <= passes.names(index), f"the {kind} pass kept both native names"
    assert set(before) == passes.names(1), "one manifest row for each inventoried file"
    for name in (SHARP_S, DOUBLE_S):
        assert before[name][2] == digests[name], f"{name}: the SHA-256 of its own bytes"
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert window.attempts[0].integrity == "no differences"

    window.handback_back_button.invoke()
    start(window, "DC-03")
    edited = b"fixture: double s, benign edit\n"
    (store / DOUBLE_S).write_bytes(edited)
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert window.attempts[1].integrity == "differences found"
    after = passes.last_manifest()
    assert after[DOUBLE_S][2] == hashlib.sha256(edited).hexdigest(), "the edited file's new digest"
    assert after[SHARP_S][2] == digests[SHARP_S], "the other file of the pair is unchanged"
    assert len(passes.passes) == 8 and staged == [], "four readings of two passes, none by the launcher"
    assert len(tl.load_snapshot(store).runs) == 3, "the read-only store opens the same folder"


@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize(("on_pass", "expected"), [("hashing", INTEGRITY_REFUSED),
                                                   ("inventory", INTEGRITY_UNCONFIRMED)])
def test_a_genuinely_repeated_entry_beside_the_pair_still_fails_its_pass(root, folder, guards, monkeypatch,
                                                                       on_pass, expected, phase):
    store = folder["store"]
    write_folding_pair(store)
    staged = []
    window = open_guide(root, launcher_shaped_plan(folder, guards, no_staged_reader(staged)))
    choose(window, folder)
    double = IODouble(monkeypatch)
    listing = 1 if on_pass == "hashing" else 2

    def repeat_sharp_s(entries, call):
        return entries + [entry for entry in entries if entry.name == SHARP_S] if call == listing else entries

    def install():
        double.read.clear()
        double.rewrite_listing(store, repeat_sharp_s)

    context = f"{SHARP_S} listed twice in the {on_pass} pass, {phase} reading"
    if phase == "before":
        install()
        if start_or_block(window) == "step":
            pytest.fail(f"{context}: accepted with {len(window.active.before)} rows")
        assert blocked_text(window) == expected, f"{context}: the guide said {blocked_text(window)!r}"
        assert window.attempts == [] and window.active is None
    else:
        attempt, recorded = after_reading_with(window, install, context)
        assert_incomplete_with(window, attempt, recorded, expected, context)
    assert staged == []
    assert reads_of(double, store / SHARP_S) == (0 if on_pass == "hashing" else 1), \
        "a repeat in the hashing pass is refused before the file is read; the inventory reads nothing"


# Finding 2: the database file the store opens, under its stored spelling.


def test_the_guide_reads_the_database_the_store_opens_under_its_stored_spelling(root, folder, guards, monkeypatch):
    store = folder["store"]
    database_under_stored_spelling(store)
    with readonly.Folder.open_root(store) as opened:
        assert opened.find(DATABASE_NAME).name == STORED_SPELLING, "the entry the read-only store recognizes"
    assert len(tl.load_snapshot(store).runs) == 3, "the read-only store opens it"
    staged = []
    window = open_guide(root, launcher_shaped_plan(folder, guards, no_staged_reader(staged)))
    choose(window, folder)
    passes = PassRecorder(monkeypatch)
    if start_or_block(window) != "step":
        pytest.fail(f"the before reading of a store whose database is stored as {STORED_SPELLING} was refused: "
                    f"{blocked_text(window)!r}")
    before = window.active.before
    assert STORED_SPELLING in before and DATABASE_NAME not in before, "the row keeps the stored spelling"
    assert before == manifest_by_pathname(store), "exact stored names, sizes, times, and digests"
    assert [kind for kind, _ in passes.passes] == ["hashing", "inventory"]
    for index, (kind, result) in enumerate(passes.passes):
        assert getattr(result, "marker", None) == STORED_SPELLING, f"the {kind} pass found the stored spelling"
        names = passes.names(index)
        assert STORED_SPELLING in names and DATABASE_NAME not in names, f"the {kind} pass lists the stored name"
    window.pause_button.invoke()
    wait_until(root, lambda: window.page_name == "handback")
    assert window.attempts[0].integrity == "no differences" and staged == []


MARKER_CONDITIONS = {
    "missing-from-hashing-pass": INTEGRITY_NO_DATABASE,
    "missing-from-inventory-pass": INTEGRITY_NO_DATABASE,
    "missing-from-both-passes": INTEGRITY_NO_DATABASE,
    "unverifiable-in-hashing-pass": INTEGRITY_REFUSED,
    "unverifiable-in-inventory-pass": INTEGRITY_UNCONFIRMED,
    "lookup-fails-in-hashing-pass": INTEGRITY_REFUSED,
    "lookup-fails-in-inventory-pass": INTEGRITY_UNCONFIRMED,
    "roots-disagree": INTEGRITY_UNCONFIRMED,
}
# The canonical spelling is listed exactly and needs no file-system lookup.
MARKER_CASES = [(spelling, condition) for spelling in ("canonical", "stored") for condition in MARKER_CONDITIONS
                if spelling == "stored" or not condition.startswith("lookup-")]


def install_marker_condition(double, store, condition, name):
    """One deterministic database condition. Pass 1 of a reading is the
    hashing pass and pass 2 the inventory."""
    def on(passes, change):
        return lambda entries, call: change(entries) if call in passes else entries

    def drop(entries):
        return [entry for entry in entries if entry.name != name]

    def unverifiable(entries):
        return [dataclasses.replace(entry, attributes=entry.attributes | REPARSE) if entry.name == name else entry
                for entry in entries]

    def lookup_fails(number):
        def rewrite(result, call):
            if call == number:
                raise OSError("simulated: the lookup cannot be completed")
            return result
        return rewrite

    def another_root(identity, call):
        return dataclasses.replace(identity, file_id=identity.file_id ^ 1) if call == 2 else identity

    {
        "missing-from-hashing-pass": lambda: double.rewrite_listing(store, on({1}, drop)),
        "missing-from-inventory-pass": lambda: double.rewrite_listing(store, on({2}, drop)),
        "missing-from-both-passes": lambda: double.rewrite_listing(store, on({1, 2}, drop)),
        "unverifiable-in-hashing-pass": lambda: double.rewrite_listing(store, on({1}, unverifiable)),
        "unverifiable-in-inventory-pass": lambda: double.rewrite_listing(store, on({2}, unverifiable)),
        "lookup-fails-in-hashing-pass": lambda: double.rewrite_lookup(store / DATABASE_NAME, lookup_fails(1)),
        "lookup-fails-in-inventory-pass": lambda: double.rewrite_lookup(store / DATABASE_NAME, lookup_fails(2)),
        "roots-disagree": lambda: double.rewrite_root_identity(store, another_root),
    }[condition]()


@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize(("spelling", "condition"), MARKER_CASES)
def test_database_refusal_controls_hold_for_either_stored_spelling(root, folder, guards, monkeypatch, spelling,
                                                                   condition, phase):
    store = folder["store"]
    name = DATABASE_NAME
    if spelling == "stored":
        database_under_stored_spelling(store)
        name = STORED_SPELLING
    staged = []
    window = open_guide(root, launcher_shaped_plan(folder, guards, no_staged_reader(staged)))
    choose(window, folder)
    double = IODouble(monkeypatch)
    expected = MARKER_CONDITIONS[condition]
    context = f"{condition} with the database stored as {name}, {phase} reading"

    def install():
        install_marker_condition(double, store, condition, name)

    if phase == "before":
        install()
        if start_or_block(window) == "step":
            pytest.fail(f"{context}: accepted with {len(window.active.before)} rows")
        assert blocked_text(window) == expected, f"{context}: the guide said {blocked_text(window)!r}"
        assert window.attempts == [] and window.active is None
    else:
        attempt, recorded = after_reading_with(window, install, context)
        assert_incomplete_with(window, attempt, recorded, expected, context)
    assert staged == []
    if condition.startswith("lookup-"):
        assert any(os.path.basename(path) == DATABASE_NAME for path in double.looked_up), "the lookup was exercised"
