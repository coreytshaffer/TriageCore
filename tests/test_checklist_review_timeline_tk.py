"""CR-139 window checks for the checklist-review action timeline.

These drive the real ``tkinter.ttk`` window with generated pointer and key
events on disposable offline fixture stores. They skip with a recorded reason
when ``tkinter`` cannot be imported, when Tk cannot open a display, or (for
the keyboard checks only) when the test window cannot take keyboard focus.
The clipboard check replaces Tk's ``clipboard`` command inside the test's own
Tk interpreter with a test-owned store, so it never reads or writes the
system clipboard.
"""

import contextlib
import gc
import sys
from pathlib import Path

import pytest

tk = pytest.importorskip("tkinter", reason="timeline_display_unavailable: tkinter is not importable")

sys.path.insert(0, str(Path(__file__).parent))
from test_checklist_review_timeline import (  # noqa: E402
    NOTE_SENTINEL,
    SEALED_REASON,
    artifact_path,
    build_interrupted_run,
    build_malformed_store,
    build_tl02,
    build_tl03,
    connection_attempts,  # noqa: F401 - shared fixture
    no_store_writes,  # noqa: F401 - shared fixture
    store_snapshot,
    tc,
)

from triage_core import checklist_review as cr  # noqa: E402
from triage_core import checklist_review_timeline as tl  # noqa: E402
from triage_core import checklist_review_timeline_tk as tkview  # noqa: E402
from triage_core import checklist_review_ui_scale as ui  # noqa: E402

# Match the windows' own start-up: system DPI awareness before any Tk window.
DPI_MODE = ui.enable_dpi_awareness()

CLIPBOARD_FIXTURE = "FIXTURE-CLIPBOARD-BEFORE-139"


@pytest.fixture(scope="module", autouse=True)
def tcl_standard_channels(request):
    """Bind Tcl's standard channels to the real process handles, once.

    pytest's default fd-level capture swaps the process standard handles at
    every test boundary. Tcl creates its per-thread standard channels from the
    handles current when they are first needed and closes them when its last
    interpreter goes away, so channels bound to short-lived capture handles
    later close handle values that belong to other files (seen as intermittent
    "couldn't read file .../auto.tcl" while Tk starts). One interpreter made
    with capture suspended, kept for the module, binds the channels to stable
    handles and keeps them open. The viewer itself creates one Tk per process.
    """
    capture = request.config.pluginmanager.getplugin("capturemanager")
    suspended = capture.global_and_fixture_disabled() if capture is not None else contextlib.nullcontext()
    with suspended:
        try:
            anchor = tk.Tcl()
        except tk.TclError:
            anchor = None
        if anchor is not None:
            for name in ("stdin", "stdout", "stderr"):
                try:
                    anchor.eval(f"fconfigure {name}")
                except tk.TclError:
                    pass
    yield anchor


@pytest.fixture
def root():
    gc.collect()
    try:
        window_root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"timeline_display_unavailable: Tk could not open a display ({type(exc).__name__}: {exc})")
    yield window_root
    try:
        window_root.destroy()
    except tk.TclError:
        pass


@pytest.fixture
def tl02(tmp_path):
    return build_tl02(tmp_path)


@pytest.fixture
def tl02s(tmp_path):
    return build_tl02(tmp_path, superseding=12)


@pytest.fixture
def tl03(tmp_path):
    return build_tl03(tmp_path)


INSTALL_TEST_CLIPBOARD = r"""
namespace eval ::cr139_test_clipboard {
    variable data {}
    variable calls {}
}
rename ::clipboard ::cr139_test_clipboard::system_clipboard
proc ::clipboard {subcommand args} {
    lappend ::cr139_test_clipboard::calls $subcommand
    switch -- $subcommand {
        clear { set ::cr139_test_clipboard::data {} }
        append { append ::cr139_test_clipboard::data [lindex $args end] }
        get { return $::cr139_test_clipboard::data }
        default { error "test clipboard: unsupported subcommand" }
    }
    return
}
"""
REMOVE_TEST_CLIPBOARD = r"""
rename ::clipboard {}
rename ::cr139_test_clipboard::system_clipboard ::clipboard
namespace delete ::cr139_test_clipboard
"""


class IsolatedClipboard:
    """The test-owned clipboard of one Tk interpreter. Setup and assertions
    touch only Tcl variables, never the ``clipboard`` command or the system."""

    def __init__(self, root):
        self.root = root

    def put(self, text):
        self.root.tk.call("set", "::cr139_test_clipboard::data", text)

    def text(self):
        return str(self.root.tk.call("set", "::cr139_test_clipboard::data"))

    def calls(self):
        return [str(call) for call in self.root.tk.splitlist(self.root.tk.call("set", "::cr139_test_clipboard::calls"))]


@pytest.fixture
def isolated_clipboard(root):
    """Replace Tk's ``clipboard`` command in this test's interpreter with a
    test-owned store, so Tk's copy and cut bindings write there instead of to
    the system clipboard. Restored before the interpreter is destroyed."""
    root.tk.eval(INSTALL_TEST_CLIPBOARD)
    yield IsolatedClipboard(root)
    try:
        root.tk.eval(REMOVE_TEST_CLIPBOARD)
    except tk.TclError:
        pass


def pump(root):
    root.update_idletasks()
    root.update()


def open_window(root, store, **entry):
    snapshot = tl.load_snapshot(store)
    window = tkview.TimelineWindow(root, snapshot, tl.Navigator.enter(snapshot, **entry))
    pump(root)
    return window


def fully_visible(tree, iid):
    """Whether the whole row is inside the list. ``bbox`` alone is also true
    for a row with a single pixel showing at the bottom edge."""
    box = tree.bbox(iid)
    return bool(box) and box[1] >= 0 and box[1] + box[3] <= tree.winfo_height()


def row_point(tree, iid):
    assert fully_visible(tree, iid), f"row {iid} is not fully visible"
    x, y, _, height = tree.bbox(iid)
    return x + 12, y + height // 2


def pointer_at(widget, x, y, sequence="<Motion>"):
    """A pointer event at widget coordinates, with the matching screen coordinates."""
    widget.event_generate(sequence, x=x, y=y, rootx=widget.winfo_rootx() + x, rooty=widget.winfo_rooty() + y)


def hover(window, iid):
    x, y = row_point(window.tree, iid)
    pointer_at(window.tree, x, y)
    pump(window.root)


def click(window, iid):
    x, y = row_point(window.tree, iid)
    pointer_at(window.tree, x, y, "<ButtonPress-1>")
    pointer_at(window.tree, x, y, "<ButtonRelease-1>")
    pump(window.root)


def link_button(window, label):
    for link, button in window.link_buttons:
        if link.label == label:
            return link, button
    raise AssertionError(f"no {label} link in the details pane")


def require_keyboard_focus(root, widget):
    root.deiconify()
    root.lift()
    widget.focus_force()
    pump(root)
    if focused_widget(root) is not widget:
        pytest.skip("keyboard focus unavailable: the test window could not take focus from the desktop")


def _windows_focus():
    import ctypes
    from ctypes import wintypes as wt

    user = ctypes.WinDLL("user32")
    user.GetFocus.restype = wt.HWND
    user.GetParent.argtypes = (wt.HWND,)
    user.GetParent.restype = wt.HWND
    user.SendMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    user.SendMessageW.restype = wt.LPARAM
    return user, user.GetFocus()


def focused_widget(root):
    logical = root.focus_get()
    if sys.platform == "win32":
        user, hwnd = _windows_focus()
        while hwnd:
            try:
                widget = root.nametowidget(root.winfo_pathname(hwnd))
                return logical if widget is root and logical is not None else widget
            except (KeyError, tk.TclError):
                hwnd = user.GetParent(hwnd)
    return logical


def press(widget, sequence):
    top = widget.winfo_toplevel()  # a link button may be replaced by its own action
    keys = {"<Tab>": 9, "<Return>": 13, "<Escape>": 27, "<Key-space>": 32,
            "<Prior>": 33, "<Next>": 34, "<End>": 35, "<Home>": 36,
            "<Alt-Left>": 37, "<Up>": 38, "<Down>": 40}
    if sys.platform == "win32" and sequence in keys and focused_widget(top) is widget:
        user, hwnd = _windows_focus()
        parent = hwnd and user.GetParent(hwnd)
        if parent and user.GetParent(parent) == widget.winfo_id():
            system = sequence == "<Alt-Left>"
            user.SendMessageW(hwnd, 0x0104 if system else 0x0100, keys[sequence], (1 << 29) | 1 if system else 1)
            user.SendMessageW(hwnd, 0x0105 if system else 0x0101, keys[sequence], 0xC0000001)
            top.after(70, top.quit)
            top.mainloop()
            return
    widget.event_generate(sequence)
    pump(top)


def focused_windows_button(root, widget, caption):
    """Find the test window's standard child by caption and verify actual keyboard focus."""
    import ctypes
    from ctypes import wintypes as wt

    user = ctypes.WinDLL("user32")
    user.FindWindowExW.argtypes = (wt.HWND, wt.HWND, wt.LPCWSTR, wt.LPCWSTR)
    user.FindWindowExW.restype = user.GetFocus.restype = wt.HWND
    container = user.FindWindowExW(widget.winfo_id(), None, "Static", None)
    hwnd = container and user.FindWindowExW(container, None, "Button", caption)
    assert hwnd, f"Missing native Windows button with caption {caption!r}"
    widget.focus_force()
    pump(root)
    assert user.GetFocus() == hwnd
    user.SendMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    user.SendMessageW.restype = wt.LPARAM
    return hwnd, user.SendMessageW


@pytest.mark.skipif(sys.platform != "win32", reason="Windows push-button contract")
@pytest.mark.parametrize("gesture", ["press", "alt-left"])
def test_item_back_native_action_restores_origin_once(root, tl02, monkeypatch, gesture):
    calls = []
    go_back = tkview.TimelineWindow.go_back

    def counted(window):
        calls.append(window.nav.level)
        go_back(window)

    monkeypatch.setattr(tkview.TimelineWindow, "go_back", counted)
    window = open_window(root, tl02["store"], run_id=tl02["run_id"], item_id=cr.ITEM_ID)
    require_keyboard_focus(root, window.tree)
    hwnd, send = focused_windows_button(root, window.back_button, "← Back to run (Alt+Left)")
    if gesture == "press":
        send(hwnd, 0x00F5, 0, 0)  # BM_CLICK
    else:
        send(hwnd, 0x0104, 0x25, 0x21000001)  # WM_SYSKEYDOWN, extended Alt+Left
        send(hwnd, 0x0105, 0x25, 0xE1000001)
    root.after(75, root.quit)
    root.mainloop()
    assert calls == ["timeline"] and window.nav.level == "run"
    assert focused_widget(root) is window.items_tree
    assert window.items_tree.focus() == cr.ITEM_ID


@pytest.mark.skipif(sys.platform != "win32", reason="Windows keyboard shortcuts")
def test_escape_from_native_back_restores_details_anchor(root, tl02s):
    import ctypes
    from ctypes import wintypes

    window = open_window(root, tl02s["store"], run_id=tl02s["run_id"], item_id=cr.ITEM_ID)
    tree = window.tree
    require_keyboard_focus(root, tree)
    tree.yview_moveto(0.25)
    pump(root)
    fraction = tree.yview()[0]
    assert fraction > 0
    row = next(iid for iid in tree.get_children() if fully_visible(tree, iid))
    window.open_details(row)
    assert window.nav.shown_details == row
    hwnd, send = focused_windows_button(root, window.back_button, "← Back to run (Alt+Left)")
    send(hwnd, 0x0100, 27, 1)
    send(hwnd, 0x0101, 27, 0xC0000001)
    root.after(100, root.quit)
    root.mainloop()
    assert window.nav.shown_details is None
    assert focused_widget(root) is tree and tree.focus() == row and tree.selection() == (row,)
    assert tree.yview()[0] == pytest.approx(fraction)
    # With details closed, Escape leaves the current keyboard target alone.
    hwnd, send = focused_windows_button(root, window.back_button, "← Back to run (Alt+Left)")
    send(hwnd, 0x0100, 27, 1)
    send(hwnd, 0x0101, 27, 0xC0000001)
    root.after(100, root.quit)
    root.mainloop()
    get_focus = ctypes.WinDLL("user32").GetFocus
    get_focus.restype = wintypes.HWND
    assert get_focus() == hwnd


@pytest.mark.skipif(sys.platform != "win32", reason="Windows page scrolling")
def test_wheel_over_native_back_scrolls_page_both_ways(root, tl02):
    window = open_window(root, tl02["store"], run_id=tl02["run_id"], item_id=cr.ITEM_ID)
    window.scale.set_size("largest")
    width, height = window.scale.min_window()
    root.geometry(f"{width}x{height}")
    require_keyboard_focus(root, window.tree)
    back = window.back_button
    hwnd, send = focused_windows_button(root, back, "← Back to run (Alt+Left)")
    canvas = window.page.canvas
    canvas.yview_moveto(0)
    pump(root)
    assert canvas.yview()[1] < 1
    x = back.winfo_rootx() + back.winfo_width() // 2
    y = back.winfo_rooty() + back.winfo_height() // 2
    point = (y & 0xFFFF) << 16 | (x & 0xFFFF)
    for delta in (-120, 120):
        previous = canvas.yview()[0]
        send(hwnd, 0x020A, (delta & 0xFFFF) << 16, point)
        root.after(80, root.quit)
        root.mainloop()
        if delta < 0:
            assert canvas.yview()[0] > previous
        else:
            assert canvas.yview()[0] < previous


# --- Pointer: preview, pinned details, Close ----------------------------------------



@pytest.mark.skipif(sys.platform != "win32", reason="Windows timeline controls")
@pytest.mark.parametrize("missing", [False, True], ids=["present", "missing"])
def test_windows_event_and_evidence_are_native_and_follow_the_selected_row(root, tl02s, missing):
    import ctypes as ct
    from ctypes import wintypes as wt

    user = ct.WinDLL("user32")
    find = user.FindWindowExW
    find.argtypes = (wt.HWND, wt.HWND, wt.LPCWSTR, wt.LPCWSTR)
    find.restype = wt.HWND
    user.GetFocus.restype = wt.HWND
    user.GetWindowTextLengthW.argtypes = (wt.HWND,)
    user.GetWindowTextW.argtypes = (wt.HWND, wt.LPWSTR, ct.c_int)
    user.GetWindowLongW.argtypes = (wt.HWND, ct.c_int)
    user.SendMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    user.SendMessageW.restype = wt.LPARAM

    def child(widget, kind):
        host = find(widget.winfo_id(), None, "Static", None)
        hwnd = host and find(host, None, kind, None)
        assert hwnd, f"{kind} is unavailable in the Windows timeline"
        return hwnd

    if missing:
        note = tl02s["humans"][-2].artifacts["note"]
        artifact_path(tl02s["store"], note.sha256).unlink()
    window = open_window(root, tl02s["store"], run_id=tl02s["run_id"], item_id=cr.ITEM_ID)
    list_handle = child(window.tree, "SysListView32")
    edit_handle = child(window.details_text, "Edit")

    def native_key(hwnd, key):
        user.SendMessageW(hwnd, 0x0100, key, 1)
        user.SendMessageW(hwnd, 0x0101, key, 0xC0000001)
        root.after(70, root.quit)
        root.mainloop()

    window.tree.focus_force()
    pump(root)
    assert user.GetFocus() == list_handle
    assert user.GetWindowLongW(edit_handle, -16) & 0x800  # ES_READONLY
    # Keep the native edit's clipboard commands blocked without touching the system clipboard.
    for message in (0x0300, 0x0301, 0x0302, 0x007B):
        assert window._windows_evidence._control_message(message, 0, 0)

    events = window.tree.get_children()
    selected = window.tree.focus()
    selected_index = events.index(selected)
    assert user.SendMessageW(list_handle, 0x100C, -1, 2) == selected_index
    native_key(list_handle, 0x26)
    assert user.SendMessageW(list_handle, 0x100C, -1, 2) == selected_index - 1

    native_key(list_handle, 13)
    native_key(list_handle, 9)
    assert user.GetFocus() == edit_handle
    buffer = ct.create_unicode_buffer(user.GetWindowTextLengthW(edit_handle) + 1)
    user.GetWindowTextW(edit_handle, buffer, len(buffer))
    assert "Human reviewer decision" in buffer.value
    assert "Finding: insufficient evidence" in buffer.value
    assert ("Note: [evidence_missing]" in buffer.value) is missing
    assert window.nav.shown_details == events[selected_index - 1]

    native_key(edit_handle, 27)
    assert user.GetFocus() == list_handle
    assert user.SendMessageW(list_handle, 0x100C, -1, 2) == selected_index - 1



def test_hover_previews_click_pins_details_and_close_restores_row_and_scroll(root, tl02s):
    window = open_window(root, tl02s["store"], run_id=tl02s["run_id"], item_id=cr.ITEM_ID)
    tree = window.tree
    rows = tree.get_children()
    assert len(rows) == 20
    humans = [human.event_id for human in tl02s["humans"]]
    tree.yview_moveto(0.25)
    pump(root)
    assert tree.yview()[0] > 0 and tree.yview()[1] < 1, "TL-02S must be long enough to scroll"

    visible = [row for row in rows if fully_visible(tree, row)]
    # A visible review that supersedes an earlier one, so its links chain back to the model row.
    k = next(human for human in humans[1:] if human in visible)
    item_focus = tree.focus()
    keyboard_target = root.focus_lastfor()
    hover(window, k)
    assert k[:8] in window.preview_text()
    assert tree.focus() == item_focus
    assert root.focus_lastfor() is keyboard_target
    assert window.nav.shown_details is None

    click(window, k)
    assert window.nav.shown_details == k
    assert f"Event: {k}" in window.details_header_text()
    anchor = window.nav.anchor
    assert anchor[0] == k and anchor[1] == pytest.approx(0.25)
    geometry = (tree.winfo_width(), tree.winfo_height(), tree.winfo_x(), tree.winfo_y())

    other = next(row for row in visible if row != k)
    hover(window, other)
    assert other[:8] in window.preview_text()
    assert window.nav.shown_details == k
    assert f"Event: {k}" in window.details_header_text()

    link_button(window, "Supersedes")[1].invoke()
    pump(root)
    link, button = link_button(window, "Based on")
    button.invoke()
    pump(root)
    assert window.nav.shown_details == tl02s["model"].event_id
    assert tree.focus() == tl02s["model"].event_id
    assert (tree.winfo_width(), tree.winfo_height(), tree.winfo_x(), tree.winfo_y()) == geometry

    window.close_button.invoke()
    pump(root)
    assert window.nav.shown_details is None
    assert tree.focus() == k
    assert tree.selection() == (k,)
    assert tree.yview()[0] == pytest.approx(anchor[1])
    if sys.platform == "win32":
        assert focused_widget(root) is tree
    else:
        assert root.focus_lastfor() is tree
    assert "No details open" in window.details_header_text()


def test_window_title_and_preview_carry_no_private_text(root, tl02):
    window = open_window(root, tl02["store"], run_id=tl02["run_id"], item_id=cr.ITEM_ID)
    human = tl02["humans"][0].event_id
    click(window, human)
    hover(window, tl02["model"].event_id)
    assert tl02["run_id"] in root.title()
    for private in (NOTE_SENTINEL, SEALED_REASON, "EQ-INV-07"):
        assert private not in root.title()
        assert private not in window.preview_text()
        assert private not in window.details_header_text()
    assert NOTE_SENTINEL in window.details_text.get("1.0", "end")


# --- Keyboard: Tab, arrows, Enter, links, Escape, Alt+Left ----------------------------


def test_keyboard_preview_enter_links_escape_and_alt_left_back(root, tl02s):
    window = open_window(root, tl02s["store"], run_id=tl02s["run_id"], item_id=cr.ITEM_ID)
    tree = window.tree
    rows = tree.get_children()
    assert window.back_button.tk_focusNext() is tree
    if sys.platform == "win32":
        require_keyboard_focus(root, tree)
        hwnd, send = focused_windows_button(root, window.back_button, "← Back to run (Alt+Left)")
        send(hwnd, 0x0100, 9, 1)
        send(hwnd, 0x0101, 9, 0xC0000001)
        root.after(75, root.quit)
        root.mainloop()
    else:
        require_keyboard_focus(root, window.back_button)
        press(window.back_button, "<Tab>")
    assert focused_widget(root) is tree
    assert tree.focus()[:8] in window.preview_text()

    press(tree, "<Home>")
    assert tree.focus() == rows[0] and window.nav.row_focus == rows[0]
    assert rows[0][:8] in window.preview_text()
    for _ in range(len(rows)):  # the page size depends on the text size and window
        before = rows.index(tree.focus())
        press(tree, "<Next>")
        assert rows.index(tree.focus()) > before, "Page Down must move focus down a page"
        if rows.index(tree.focus()) > 7:
            break
    press(tree, "<Down>")
    press(tree, "<Up>")
    k = tree.focus()
    assert rows.index(k) > 7, "Page Down should move focus into the human rows"
    assert window.nav.row_focus == k and k[:8] in window.preview_text()
    fraction = tree.yview()[0]

    press(tree, "<Return>")
    assert window.nav.shown_details == k
    press(tree, "<Down>")
    assert tree.focus() == rows[rows.index(k) + 1]
    assert tree.focus()[:8] in window.preview_text()
    assert window.nav.shown_details == k

    buttons = [button for _, button in window.link_buttons]
    widget = tree
    for _ in range(8):
        press(widget, "<Tab>")
        widget = focused_widget(root)
        if widget in buttons:
            break
    assert widget in buttons, "Tab must reach the detail links"
    link = next(link for link, button in window.link_buttons if button is widget)
    press(widget, "<Key-space>")
    assert window.nav.shown_details == link.event_id

    press(focused_widget(root), "<Escape>")
    assert window.nav.shown_details is None
    assert focused_widget(root) is tree
    assert tree.focus() == k
    assert tree.yview()[0] == pytest.approx(fraction)

    press(tree, "<Alt-Left>")
    assert window.nav.level == "run"
    assert window.items_tree.focus() == cr.ITEM_ID
    assert focused_widget(root) is window.items_tree
    press(window.items_tree, "<Alt-Left>")
    assert window.nav.level == "runs"
    assert window.runs_tree.focus() == tl02s["run_id"]


# --- Entry paths: Based on and direct --event ------------------------------------------


def test_based_on_opens_the_target_details_and_back_returns_to_item_then_run(root, tl02s):
    window = open_window(root, tl02s["store"], run_id=tl02s["run_id"])
    model = tl02s["model"].event_id
    assert window.nav.level == "run"
    assert window.items_tree.focus() == cr.ITEM_ID
    assert str(window.based_on_button.cget("state")) != "disabled"

    window.based_on_button.invoke()
    pump(root)
    assert window.nav.level == "timeline"
    assert window.nav.shown_details == model
    assert window.tree.focus() == model
    assert window.tree.bbox(model)
    assert f"Event: {model}" in window.details_header_text()
    assert SEALED_REASON in window.details_text.get("1.0", "end")

    window.close_button.invoke()
    pump(root)
    assert window.tree.focus() == model
    window.back_button.invoke()
    pump(root)
    assert window.nav.level == "run" and window.items_tree.focus() == cr.ITEM_ID
    window.run_back_button.invoke()
    pump(root)
    assert window.nav.level == "runs" and window.runs_tree.focus() == tl02s["run_id"]


def test_direct_event_entry_focuses_and_previews_with_details_closed(root, tl02s):
    model = tl02s["model"].event_id
    window = open_window(root, tl02s["store"], run_id=tl02s["run_id"], item_id=cr.ITEM_ID, event_id=model)
    assert window.tree.focus() == model
    assert window.tree.bbox(model)
    assert model[:8] in window.preview_text()
    assert window.nav.shown_details is None
    window.back_button.invoke()
    pump(root)
    assert window.items_tree.focus() == cr.ITEM_ID
    window.run_back_button.invoke()
    pump(root)
    assert window.runs_tree.focus() == tl02s["run_id"]


# --- Text size, targets, layout, and the stationary pointer (operator guide amendment) ------


def test_standalone_window_starts_at_larger_and_tab_reaches_the_size_selector_first(root, tl02):
    window = open_window(root, tl02["store"], run_id=tl02["run_id"], item_id=cr.ITEM_ID)
    scale = window.scale
    assert scale.size == ui.DEFAULT_SIZE == "larger"
    assert scale.size_box.get() == "Larger" and list(scale.size_box.cget("values")) == ["Large", "Larger", "Largest"]
    assert scale.body_px == round(26 * scale.factor)
    assert int(scale.style.lookup("Treeview", "rowheight")) == scale.target_px
    assert root.minsize() == scale.min_window()
    for button in (window.back_button, window.close_button, window.details_back_button):
        assert button.winfo_height() >= scale.target_px - 1
    order, widget = [], scale.size_box
    for _ in range(6):
        order.append(widget)
        widget = widget.tk_focusNext()
    assert order[:3] == [scale.size_box, window.back_button, window.tree]


def test_the_size_selector_is_keyboard_operable_in_both_directions(root, tl02):
    window = open_window(root, tl02["store"], run_id=tl02["run_id"], item_id=cr.ITEM_ID)
    box = window.scale.size_box
    require_keyboard_focus(root, box)

    def key(sequence):  # the list is a Tcl-created window, so deliver keys where Tk's focus is
        root.tk.eval(f"event generate [focus] {sequence}")
        for _ in range(5):
            pump(root)

    key("<Down>")
    assert str(root.tk.call("focus")).endswith(".popdown.f.l"), "Down opens the size list"
    key("<Down>")
    key("<Return>")
    assert window.scale.size == "largest" and focused_widget(root) is box
    for _ in ("<Down>", "<Up>", "<Up>", "<Return>"):
        key(_)
    assert window.scale.size == "large"
    key("<Down>")
    key("<Escape>")
    assert window.scale.size == "large" and focused_widget(root) is box


def test_size_changes_in_both_directions_keep_the_row_pinned_details_and_keyboard_preview(root, tl02s):
    window = open_window(root, tl02s["store"], run_id=tl02s["run_id"], item_id=cr.ITEM_ID)
    tree = window.tree
    rows = tree.get_children()
    k = tl02s["humans"][2].event_id
    tree.see(k)
    pump(root)
    click(window, k)
    assert window.nav.shown_details == k
    x, y = row_point(tree, k)
    pointer_at(tree, x + 10, y)  # the pointer now rests over row k
    pump(root)
    window._move_focus(1)
    pump(root)
    m = rows[rows.index(k) + 1]
    assert tree.focus() == m and m[:8] in window.preview_text()
    resting = window._pointer

    def still_pointer():
        rx, ry = resting
        tree.event_generate("<Motion>", x=rx - tree.winfo_rootx(), y=ry - tree.winfo_rooty(), rootx=rx, rooty=ry)
        pump(root)

    for size in ("largest", "large", "larger", "large", "largest"):
        window.scale.var.set(ui.SIZE_LABELS[size])
        window.scale.size_box.event_generate("<<ComboboxSelected>>")
        pump(root)
        assert window.scale.size == size
        assert window.scale.body_px == round(ui.BODY_LOGICAL[size] * window.scale.factor)
        assert tree.focus() == m and tree.selection() == (m,) and fully_visible(tree, m)
        assert window.nav.shown_details == k and f"Event: {k}" in window.details_header_text()
        still_pointer()
        assert m[:8] in window.preview_text(), "a size change under a still pointer keeps the keyboard preview"
        tree.yview_scroll(1, "units")
        pump(root)
        still_pointer()
        assert m[:8] in window.preview_text(), "scrolling under a still pointer keeps the keyboard preview"
        tree.see(m)
        pump(root)
    root.geometry(f"{root.winfo_width() - 80}x{root.winfo_height() - 60}")
    pump(root)
    still_pointer()
    assert m[:8] in window.preview_text(), "a resize under a still pointer keeps the keyboard preview"

    window.close_button.invoke()
    pump(root)
    assert tree.focus() == k and window.nav.shown_details is None


def test_largest_at_the_minimum_window_keeps_lists_details_and_close_reachable(root, tl02s):
    window = open_window(root, tl02s["store"], run_id=tl02s["run_id"])
    window.scale.set_size("largest")
    width, height = window.scale.min_window()
    root.geometry(f"{width}x{height}")
    pump(root)
    page = window.page

    def reachable(widget):
        root.update_idletasks()
        page.refresh()
        page.ensure_visible(widget)
        pump(root)
        top, bottom = widget.winfo_rooty(), widget.winfo_rooty() + widget.winfo_height()
        view_top = page.canvas.winfo_rooty()
        view_bottom = view_top + page.canvas.winfo_height()
        assert widget.winfo_ismapped(), widget
        assert top >= view_top - 1 and (bottom <= view_bottom + 1 or widget.winfo_height() > page.canvas.winfo_height())
        assert widget.winfo_rootx() + widget.winfo_width() <= root.winfo_rootx() + root.winfo_width() + 1
        if isinstance(widget, ui.TargetButton):
            assert widget.winfo_height() >= window.scale.target_px - 1

    for widget in (window.run_back_button, window.based_on_button, window.items_tree, window.open_item_button):
        reachable(widget)
    window.based_on_button.invoke()
    pump(root)
    assert window.nav.shown_details == tl02s["model"].event_id
    for widget in (window.back_button, window.tree, window.details_text, window.details_back_button,
                   window.close_button, *[button for _, button in window.link_buttons]):
        reachable(widget)
    assert window.tree.winfo_height() >= 3 * window.scale.target_px
    window.close_button.invoke()
    pump(root)
    window.go_back()
    window.go_back()
    pump(root)
    for widget in (window.runs_tree, window.open_run_button):
        reachable(widget)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native evidence focus")
def test_windows_first_tab_reveals_evidence_and_focus_ring_at_largest(root, tmp_path):
    # Match the CHE-100 fixture reproduced on the published 0e8f56b wheel.
    case = build_tl02(tmp_path, superseding=2)
    selected = case["humans"][-1].event_id
    window = open_window(root, case["store"], run_id=case["run_id"], item_id=cr.ITEM_ID)
    window.scale.set_size("largest")
    width, height = window.scale.min_window()
    root.geometry(f"{width}x{height}")
    pump(root)
    assert (root.winfo_width(), root.winfo_height()) == (width, height)

    require_keyboard_focus(root, window.back_button)
    assert _windows_focus()[1] == window.back_button.hwnd
    press(window.back_button, "<Tab>")
    assert _windows_focus()[1] == window._windows_events.hwnd
    assert window.tree.selection() == (selected,)
    press(window.tree, "<Return>")
    assert window.nav.shown_details == selected

    # A single Tab must bring the evidence and its focus ring into view.
    press(window.tree, "<Tab>")
    pump(root)
    evidence = window.details_text
    assert _windows_focus()[1] == window._windows_evidence.hwnd
    assert evidence.winfo_ismapped()
    assert evidence.cget("highlightbackground") == ui.FOCUS
    ring = int(evidence.cget("highlightthickness"))
    assert ring > 0

    canvas = window.page.canvas
    top = evidence.winfo_rooty() - canvas.winfo_rooty()
    pane_height = evidence.winfo_height()
    viewport_height = canvas.winfo_height()
    required_height = min(pane_height, viewport_height)
    assert -1 <= top and top + required_height <= viewport_height + 1, (
        f"First Tab left the evidence pane and focus ring outside the page viewport: "
        f"pane top={top}px, pane height={pane_height}px, viewport height={viewport_height}px"
    )


def test_checkpoint_controls_prepare_confirm_and_return_to_original_row(root, tl02s, monkeypatch):
    snapshot = tl.load_snapshot(tl02s["store"])
    run_id = tl02s["run_id"]
    selected = tl02s["humans"][0].event_id
    source = tl.CheckpointRef(run_id, selected)
    navigator = tl.Navigator.enter(snapshot, run_id=run_id, item_id=cr.ITEM_ID, event_id=selected)
    launches = []

    def launch_resume(checkpoint):
        launches.append(checkpoint)
        return lambda: None

    window = tkview.TimelineWindow(
        root, snapshot, navigator, checkpoint_loader=lambda ref: tl.load_checkpoint(tl02s["store"], ref),
        resume_launcher=launch_resume,
    )
    pump(root)
    previous_scroll = window.tree.yview()[0]
    window.replay_checkpoint_button.invoke()
    pump(root)
    assert window.nav.timeline.checkpoint == source
    assert window.nav.timeline.decision.event_id == selected
    assert window.nav.timeline.rows[-1].event_id == selected
    assert not launches

    monkeypatch.setattr(tkview.messagebox, "askyesno", lambda *args, **kwargs: False)
    window.resume_checkpoint_button.invoke()
    assert not launches
    def confirm_with_queued_activation(*args, **kwargs):
        assert kwargs["default"] == "no"
        window.resume_checkpoint_button.invoke()
        return True

    monkeypatch.setattr(tkview.messagebox, "askyesno", confirm_with_queued_activation)
    window.resume_checkpoint_button.invoke()
    window.resume_checkpoint_button.invoke()
    assert launches == [source]

    window.go_back()
    pump(root)
    assert window.nav.timeline.checkpoint is None
    assert window.tree.selection() == (selected,) and window.tree.focus() == selected
    assert window.tree.yview()[0] == pytest.approx(previous_scroll)


def test_launch_carries_a_size_and_reports_ready(tl02, monkeypatch):
    seen = []

    def ready(window):
        seen.append((window.scale.size, window.root.title(), window.nav.level))
        window.root.after(50, window.root.destroy)

    snapshot = tl.load_snapshot(tl02["store"])
    try:
        code = tkview.launch(snapshot, tl.Navigator.enter(snapshot, run_id=tl02["run_id"]), size="largest",
                             on_ready=ready)
    except cr.ChecklistReviewError as exc:
        pytest.skip(f"{exc.reason_code}: Tk could not open a display")
    assert code == 0
    assert seen == [("largest", f"{tkview.TITLE} - run {tl02['run_id']}", "run")]


def test_tl03s_window_focuses_the_preflight_stop_and_shows_no_observed_identity(root, tl03):
    fixture = tl03
    preflight = fixture["stop"]["events"][("model", "preflight")].event_id
    window = open_window(root, fixture["store"], run_id=fixture["stop"]["run_id"], item_id=cr.ITEM_ID)
    assert window.tree.get_children() == tuple(fixture["stop"]["ids"])
    assert window.tree.focus() == preflight
    window.tree.see(preflight)
    pump(root)
    click(window, preflight)
    body = window.details_text.get("1.0", "end")
    assert "Saved reason: tags_invalid_response" in body
    assert "Observed tag: none observed" in body
    assert fixture["ok"]["run_id"] not in body


# --- Malformed and interrupted runs ------------------------------------------------------


def test_open_run_on_a_malformed_run_stays_on_the_list_with_an_inline_code(root, tmp_path):
    fixture = build_malformed_store(tmp_path)
    bad, intact = fixture["bad_run"], fixture["intact"]["run_id"]
    window = open_window(root, fixture["store"])
    tree = window.runs_tree
    assert window.nav.level == "runs"
    assert tree.get_children() == (bad, intact)
    assert "unreadable (store_unreadable)" in tree.item(bad, "values")
    assert not any("unreadable" in str(value) for value in tree.item(intact, "values"))

    tree.focus(bad)
    tree.selection_set(bad)
    pump(root)
    window.open_run_button.invoke()
    pump(root)
    assert window.nav.level == "runs"
    assert window.runs_page.winfo_ismapped()
    assert str(window.runs_status.cget("text")) == "Cannot open: store_unreadable"
    assert tree.get_children() == (bad, intact)

    tree.focus(intact)
    tree.selection_set(intact)
    pump(root)
    window.open_run_button.invoke()
    pump(root)
    assert (window.nav.level, window.nav.run_id) == ("run", intact)
    assert window.run_page.winfo_ismapped()


def test_interrupted_run_view_shows_incomplete_and_unknown_stage_history(root, tmp_path, monkeypatch):
    fixture = build_interrupted_run(tmp_path, monkeypatch)
    window = open_window(root, fixture["store"], run_id=fixture["run_id"])
    facts = str(window.run_facts.cget("text"))
    assert "Attempt: incomplete  reason none  stage none" in facts
    assert "Stages reached: unknown" in facts
    assert "attempt incomplete" in str(window.decision_label.cget("text"))
    assert "None" not in facts + str(window.decision_label.cget("text"))

    window.open_item_button.invoke()
    pump(root)
    assert window.tree.get_children() == tuple(fixture["ids"])
    preflight = fixture["events"][("model", "preflight")].event_id
    assert window.tree.focus() == preflight
    click(window, preflight)
    assert f"Event: {preflight}" in window.details_header_text()


# --- Clipboard boundary ---------------------------------------------------------------


def test_copy_and_cut_in_the_details_pane_leave_an_isolated_clipboard_unchanged(root, isolated_clipboard, tl02):
    clipboard = isolated_clipboard
    window = open_window(root, tl02["store"], run_id=tl02["run_id"], item_id=cr.ITEM_ID)
    human = tl02["humans"][0].event_id
    click(window, human)
    text = window.details_text
    assert NOTE_SENTINEL in text.get("1.0", "end")
    assert int(text.cget("exportselection")) == 0

    # Positive control: an ordinary Tk text widget copies into the test clipboard.
    control_window = tk.Toplevel(root)
    control = tk.Text(control_window, height=2, exportselection=False)
    control.insert("1.0", "FIXTURE-CONTROL-TEXT")
    control.configure(state="disabled")
    control.pack()
    pump(root)
    clipboard.put(CLIPBOARD_FIXTURE)
    control.tag_add("sel", "1.0", "end-1c")
    control.event_generate("<<Copy>>")
    pump(root)
    assert clipboard.text() == "FIXTURE-CONTROL-TEXT"
    assert clipboard.calls() == ["clear", "append"]
    control_window.destroy()

    clipboard.put(CLIPBOARD_FIXTURE)
    text.tag_add("sel", "1.0", "end-1c")
    assert NOTE_SENTINEL in text.get("sel.first", "sel.last")
    for sequence in ("<<Copy>>", "<<Cut>>"):
        text.event_generate(sequence)
        pump(root)
        assert clipboard.text() == CLIPBOARD_FIXTURE

    root.deiconify()
    root.lift()
    text.focus_force()
    pump(root)
    if focused_widget(root) is text:
        for sequence in ("<Control-c>", "<Control-Insert>", "<Control-x>", "<Shift-Delete>"):
            text.event_generate(sequence)
            pump(root)
            assert clipboard.text() == CLIPBOARD_FIXTURE
    assert clipboard.calls() == ["clear", "append"], "the viewer's gestures must not reach the clipboard"


# --- Window launch through the CLI: offline and read-only ------------------------------


def test_window_launch_makes_no_connection_attempt_and_leaves_the_store_unchanged(
    root, tl02, tl03, tmp_path, connection_attempts, no_store_writes, monkeypatch, capsys  # noqa: F811
):
    root.destroy()
    shown = []

    def run_briefly(self):
        self.root.update()
        self.open_details(self.tree.focus())
        self.root.update()
        shown.append((self.nav.level, self.nav.shown_details))

    monkeypatch.setattr(tkview.TimelineWindow, "run", run_briefly)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    cases = (
        (tl02["store"], tl02["run_id"], tl02["humans"][0].event_id),
        (tl03["store"], tl03["stop"]["run_id"], tl03["stop"]["events"][("model", "preflight")].event_id),
    )
    for store, run, focused in cases:
        before = store_snapshot(store)
        code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--run", run,
                            "--item", cr.ITEM_ID)
        assert (code, out, err) == (0, "", "")
        assert shown[-1] == ("timeline", focused)
        assert connection_attempts == []
        assert store_snapshot(store) == before
    assert len(shown) == 2
    assert list(workdir.iterdir()) == []


APPROVED_CODES = {
    "checkpoint_ineligible",
    "checkpoint_unknown",
    "store_missing",
    "store_unreadable",
    "store_schema_unsupported",
    "run_unknown",
    "item_unknown",
    "timeline_event_unknown",
    "timeline_display_unavailable",
}


def test_failed_callbacks_report_one_approved_code_and_nothing_else(root, tl02, capsys):
    assert set(tl.ERROR_CODES) == APPROVED_CODES
    open_window(root, tl02["store"], run_id=tl02["run_id"])
    store_path = str(tl02["store"])

    def failing_callback(exc):
        def callback():
            raise exc

        return callback

    for exc in (
        cr.ChecklistReviewError("timeline_event_unknown"),
        cr.ChecklistReviewError("checkpoint_ineligible"),
        cr.ChecklistReviewError("checkpoint_unknown"),
        ValueError(f"{NOTE_SENTINEL} {store_path}"),
        cr.ChecklistReviewError("run_incomplete"),
    ):
        root.after_idle(failing_callback(exc))
        pump(root)
    err = capsys.readouterr().err
    assert err.splitlines() == [
        "tc: error: checklist-review timeline: timeline_event_unknown",
        "tc: error: checklist-review timeline: checkpoint_ineligible",
        "tc: error: checklist-review timeline: checkpoint_unknown",
        "tc: error: checklist-review timeline: timeline_display_unavailable",
        "tc: error: checklist-review timeline: timeline_display_unavailable",
    ]
    for leaked in (NOTE_SENTINEL, store_path, "ValueError", "ChecklistReviewError", "run_incomplete", "Traceback"):
        assert leaked not in err
    assert {line.rsplit(": ", 1)[1] for line in err.splitlines()} <= APPROVED_CODES


def test_display_failure_reports_a_closed_code(tl02, monkeypatch, capsys):
    def no_display():
        raise tk.TclError("no display name and no $DISPLAY environment variable")

    monkeypatch.setattr(tkview, "_create_root", no_display)
    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", tl02["store"], "timeline", "--run",
                        tl02["run_id"])
    assert code == 1
    assert err.strip() == "tc: error: checklist-review timeline: timeline_display_unavailable"
    assert out == ""
