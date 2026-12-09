"""Native Windows controls for the checklist review item timeline.

Tk owns layout and the navigator. A native report list projects its events,
and a read-only edit control projects the opened evidence. Window procedures
queue work for Tk so synchronous accessibility calls cannot re-enter Tcl.
"""

import ctypes as ct
from ctypes import wintypes as wt

from .checklist_review_timeline import Row
from .checklist_review_ui_scale import BACKGROUND, FOCUS, UiScale


def _declare(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = result
    return function


_user = ct.WinDLL("user32", use_last_error=True)
_common = ct.WinDLL("comctl32", use_last_error=True)
_gdi = ct.WinDLL("gdi32", use_last_error=True)
_subclass = ct.WINFUNCTYPE(wt.LPARAM, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, ct.c_size_t, ct.c_size_t)
_create = _declare(_user, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                   ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, ct.c_void_p)
_destroy = _declare(_user, "DestroyWindow", wt.BOOL, wt.HWND)
_move = _declare(_user, "MoveWindow", wt.BOOL, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.BOOL)
_send = _declare(_user, "SendMessageW", wt.LPARAM, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_cursor = _declare(_user, "GetCursorPos", wt.BOOL, ct.POINTER(wt.POINT))
_set_focus = _declare(_user, "SetFocus", wt.HWND, wt.HWND)
_get_focus = _declare(_user, "GetFocus", wt.HWND)
_set_text = _declare(_user, "SetWindowTextW", wt.BOOL, wt.HWND, wt.LPCWSTR)
_key_state = _declare(_user, "GetKeyState", ct.c_short, ct.c_int)
_install = _declare(_common, "SetWindowSubclass", wt.BOOL, wt.HWND, _subclass, ct.c_size_t, ct.c_size_t)
_remove = _declare(_common, "RemoveWindowSubclass", wt.BOOL, wt.HWND, _subclass, ct.c_size_t)
_default = _declare(_common, "DefSubclassProc", wt.LPARAM, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_create_font = _declare(_gdi, "CreateFontW", wt.HANDLE, *([ct.c_int] * 5), *([wt.DWORD] * 8), wt.LPCWSTR)
_delete_font = _declare(_gdi, "DeleteObject", wt.BOOL, wt.HANDLE)

_WM_SETFOCUS = 0x0007
_WM_KILLFOCUS = 0x0008
_WM_SETFONT = 0x0030
_WM_NOTIFY = 0x004E
_WM_CONTEXTMENU = 0x007B
_WM_NCDESTROY = 0x0082
_WM_KEYDOWN = 0x0100
_WM_CHAR = 0x0102
_WM_SYSKEYDOWN = 0x0104
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONUP = 0x0202
_WM_MOUSELEAVE = 0x02A3
_CLIPBOARD_MESSAGES = (0x0300, 0x0301, 0x0302, 0x0303)  # Cut, copy, paste, clear.

_LVM_GETNEXTITEM = 0x100C
_LVM_GETITEMRECT = 0x100E
_LVM_ENSUREVISIBLE = 0x1013
_LVM_SCROLL = 0x1014
_LVM_DELETEALLITEMS = 0x1009
_LVM_SETCOLUMNWIDTH = 0x101E
_LVM_GETTOPINDEX = 0x1027
_LVM_SETITEMSTATE = 0x102B
_LVM_SETEXTENDEDLISTVIEWSTYLE = 0x1036
_LVM_SUBITEMHITTEST = 0x1039
_LVM_INSERTITEMW = 0x104D
_LVM_INSERTCOLUMNW = 0x1061
_LVM_SETITEMTEXTW = 0x1074
_LVIS_FOCUSED = 0x01
_LVIS_SELECTED = 0x02


class _CommonControls(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("classes", wt.DWORD)]


class _Column(ct.Structure):
    _fields_ = [("mask", wt.UINT), ("fmt", ct.c_int), ("width", ct.c_int), ("text", wt.LPWSTR),
                ("max_chars", ct.c_int), ("subitem", ct.c_int), ("image", ct.c_int),
                ("order", ct.c_int), ("min_width", ct.c_int), ("default_width", ct.c_int),
                ("ideal_width", ct.c_int)]


class _Item(ct.Structure):
    _fields_ = [("mask", wt.UINT), ("item", ct.c_int), ("subitem", ct.c_int), ("state", wt.UINT),
                ("state_mask", wt.UINT), ("text", wt.LPWSTR), ("max_chars", ct.c_int),
                ("image", ct.c_int), ("param", wt.LPARAM), ("indent", ct.c_int), ("group", ct.c_int),
                ("columns", wt.UINT), ("column_ptr", ct.c_void_p), ("format_ptr", ct.c_void_p),
                ("group_index", ct.c_int)]


class _Notification(ct.Structure):
    _fields_ = [("source", wt.HWND), ("id", ct.c_size_t), ("code", ct.c_int)]


class _ListNotification(ct.Structure):
    _fields_ = [("header", _Notification), ("item", ct.c_int), ("subitem", ct.c_int),
                ("new_state", wt.UINT), ("old_state", wt.UINT), ("changed", wt.UINT),
                ("position", wt.POINT), ("param", wt.LPARAM)]


class _HitTest(ct.Structure):
    _fields_ = [("point", wt.POINT), ("flags", wt.UINT), ("item", ct.c_int),
                ("subitem", ct.c_int), ("group", ct.c_int)]


class _TrackMouse(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("flags", wt.DWORD), ("hwnd", wt.HWND), ("hover_time", wt.DWORD)]


_init_lists = _declare(_common, "InitCommonControlsEx", wt.BOOL, ct.POINTER(_CommonControls))
_track_mouse = _declare(_user, "TrackMouseEvent", wt.BOOL, ct.POINTER(_TrackMouse))


class _NativeControl:
    def __init__(self, widget, scale: UiScale, kind: str, style: int, ring, *, escape, back) -> None:
        self.widget = widget
        self.scale = scale
        self.ring = ring
        self._commands = {"escape": escape, "back": back}
        self._pending: list[tuple[str, str | None]] = []
        self._timer = None
        self._font = None
        self._font_size = None

        # Host notifications on a Windows-owned window, as for the native buttons.
        self.container = _create(0, "STATIC", None, 0x52000000, 0, 0, 1, 1, widget.winfo_id(), None, None, None)
        if not self.container:
            raise ct.WinError(ct.get_last_error())
        self.hwnd = _create(0, kind, "", style, 0, 0, 1, 1, self.container, None, None, None)
        if not self.hwnd:
            _destroy(self.container)
            raise ct.WinError(ct.get_last_error())

        @_subclass
        def procedure(hwnd, message, wparam, lparam, subclass_id, _data):
            if message == _WM_NCDESTROY:
                _remove(hwnd, self._procedure, subclass_id)
                if hwnd == self.hwnd:
                    self.hwnd = None
                    if self._font:
                        _delete_font(self._font)
                        self._font = None
            elif hwnd == self.hwnd:
                if message in (_WM_SETFOCUS, _WM_KILLFOCUS):
                    self._pending.append(("focus", None))
                if self._key(message, wparam, lparam) or self._control_message(message, wparam, lparam):
                    return 0
            elif message == _WM_NOTIFY:
                self._notify(lparam)
            return _default(hwnd, message, wparam, lparam)

        self._procedure = procedure
        for hwnd in (self.container, self.hwnd):
            if not _install(hwnd, procedure, 1, 0):
                _destroy(self.container)
                raise RuntimeError("Could not connect a native timeline control")
        widget.bind("<FocusIn>", self._focus_native, add="+")
        widget.bind("<Configure>", self.layout, add="+")
        widget.bind("<Map>", self._schedule, add="+")
        widget.bind("<Unmap>", self._stop, add="+")
        widget.bind("<Destroy>", self._stop, add="+")
        self.layout()

    def _key(self, message: int, key: int, flags: int) -> bool:
        if message == _WM_CHAR:
            return key in (9, 27) or (key == 13 and self._opens_event)
        if message == _WM_SYSKEYDOWN and key == 0x25 and flags & (1 << 29):
            action = "back"
        elif message == _WM_KEYDOWN and key == 9:
            action = "previous" if _key_state(0x10) < 0 else "next"
        elif message == _WM_KEYDOWN and key == 27:
            action = "escape"
        elif message == _WM_KEYDOWN and key == 13 and self._opens_event:
            action = "enter"
        else:
            return False
        if not flags & (1 << 30):
            self._pending.append((action, None))
        return True

    _opens_event = False

    def _control_message(self, message: int, wparam: int, lparam: int) -> bool:
        return False

    def _notify(self, lparam: int) -> None:
        pass

    def focus(self) -> None:
        self.widget.focus_set()
        self._focus_native()

    def _focus_native(self, _event=None) -> None:
        if self.hwnd and _get_focus() != self.hwnd:
            _set_focus(self.hwnd)

    def _schedule(self, _event=None) -> None:
        if self._timer is None and self.hwnd and self.widget.winfo_viewable():
            self._timer = self.widget.after(15, self._drain)

    def _stop(self, _event=None) -> None:
        if self._timer is not None:
            self.widget.after_cancel(self._timer)
            self._timer = None
        self._pending.clear()

    def _drain(self) -> None:
        self._timer = None
        actions, self._pending = self._pending, []
        target = self.widget
        for action, value in actions:
            if not self.hwnd or not self.widget.winfo_viewable():
                break
            if action == "focus":
                focused = _get_focus() == self.hwnd
                self.ring.configure(highlightbackground=FOCUS if focused else BACKGROUND)
            elif action == "previous":
                target = target.tk_focusPrev()
                target.focus_force()
            elif action == "next":
                target = self._focus_next(target)
            elif action == "enter":
                if target is self.widget:
                    self._activate()
                else:
                    target.event_generate("<Return>")
            elif action in self._commands:
                self._commands[action]()
            else:
                self._dispatch(action, value)
        self._schedule()

    def _focus_next(self, target):
        target = target.tk_focusNext()
        target.focus_force()
        return target

    def _activate(self) -> None:
        pass

    def _dispatch(self, action: str, value: str | None) -> None:
        pass

    def layout(self, _event=None) -> None:
        if not self.hwnd:
            return
        font_size = self.scale.body_px
        if font_size != self._font_size:
            font = _create_font(-font_size, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, self.scale.family)
            if font:
                _send(self.hwnd, _WM_SETFONT, font, 1)
                if self._font:
                    _delete_font(self._font)
                self._font, self._font_size = font, font_size
        inset = self._inset
        width = max(1, self.widget.winfo_width() - 2 * inset)
        height = max(1, self.widget.winfo_height() - 2 * inset)
        _move(self.container, inset, inset, width, height, True)
        _move(self.hwnd, 0, 0, width, height, True)

    @property
    def _inset(self) -> int:
        return 0


class WindowsEventList(_NativeControl):
    """Report-view event rows projected from the existing timeline."""

    _opens_event = True
    _columns = (("Event", 345), ("Time (UTC)", 190), ("Scope", 85),
                ("Category", 180), ("Outcome", 330), ("Event ID", 280))

    def __init__(self, widget, scale, ring, *, evidence, select, open_event, preview, escape, back) -> None:
        self._evidence = evidence
        self._ids: list[str] = []
        self._indices: dict[str, int] = {}
        self._callbacks = {"select": select, "open": open_event, "preview": preview}
        self._syncing = False
        self._tracking = False
        point = wt.POINT()
        _cursor(ct.byref(point))
        self._last_pointer = (point.x, point.y)
        cc = _CommonControls(ct.sizeof(_CommonControls), 1)
        if not _init_lists(ct.byref(cc)):
            raise ct.WinError(ct.get_last_error())
        # WS_CHILD | WS_VISIBLE | WS_TABSTOP | LVS_REPORT | LVS_SINGLESEL | LVS_SHOWSELALWAYS
        super().__init__(widget, scale, "SysListView32", 0x5001000D, ring, escape=escape, back=back)
        _send(self.hwnd, _LVM_SETEXTENDEDLISTVIEWSTYLE, 0x20, 0x20)  # LVS_EX_FULLROWSELECT
        for index, (label, width) in enumerate(self._columns):
            column = _Column(mask=0x0E, width=scale.px(width), text=label, subitem=index)
            _send(self.hwnd, _LVM_INSERTCOLUMNW, index, ct.addressof(column))

    def _focus_next(self, target):
        if target is self.widget:
            # Tk traversal can skip the evidence host while the details layout settles.
            self._evidence.focus()
            return self._evidence.widget
        return super()._focus_next(target)

    def resize(self) -> None:
        self.layout()
        for index, (_, width) in enumerate(self._columns):
            _send(self.hwnd, _LVM_SETCOLUMNWIDTH, index, self.scale.px(width))
        self._fit_event_column()

    def set_rows(self, rows: tuple[Row, ...]) -> None:
        self._syncing = True
        try:
            _send(self.hwnd, _LVM_DELETEALLITEMS, 0, 0)
            self._ids = [row.event_id for row in rows]
            self._indices = {event_id: index for index, event_id in enumerate(self._ids)}
            for index, row in enumerate(rows):
                # NVDA may omit a subitem depending on column visibility.
                label = f"Event {row.seq}. {row.stage}. {row.actor}."
                item = _Item(mask=1, item=index, text=label)
                _send(self.hwnd, _LVM_INSERTITEMW, 0, ct.addressof(item))
                values = (row.time_text, row.scope, row.category, row.outcome, row.event_id)
                for subitem, value in enumerate(values, 1):
                    text = _Item(subitem=subitem, text=value.replace("\0", "\u2400"))
                    _send(self.hwnd, _LVM_SETITEMTEXTW, index, ct.addressof(text))
        finally:
            self._syncing = False
        self._fit_event_column()

    def _fit_event_column(self) -> None:
        if self._ids:
            _send(self.hwnd, _LVM_SETCOLUMNWIDTH, 0, -1)  # LVSCW_AUTOSIZE

    def select(self, event_id: str) -> None:
        index = self._indices.get(event_id)
        if index is None:
            return
        if _send(self.hwnd, _LVM_GETNEXTITEM, -1, _LVIS_SELECTED) != index:
            state = _LVIS_FOCUSED | _LVIS_SELECTED
            item = _Item(state=state, state_mask=state)
            self._syncing = True
            try:
                _send(self.hwnd, _LVM_SETITEMSTATE, index, ct.addressof(item))
            finally:
                self._syncing = False
        _send(self.hwnd, _LVM_ENSUREVISIBLE, index, 0)

    def scroll_anchor(self) -> int:
        return _send(self.hwnd, _LVM_GETTOPINDEX, 0, 0)

    def restore_scroll(self, index: int) -> None:
        row = wt.RECT()
        if _send(self.hwnd, _LVM_GETITEMRECT, 0, ct.addressof(row)):
            delta = (index - self.scroll_anchor()) * (row.bottom - row.top)
            _send(self.hwnd, _LVM_SCROLL, 0, delta)

    def _event_id(self, index: int) -> str | None:
        if 0 <= index < len(self._ids):
            return self._ids[index]
        return None

    def _selected_event(self) -> str | None:
        return self._event_id(_send(self.hwnd, _LVM_GETNEXTITEM, -1, _LVIS_SELECTED))

    def _activate(self) -> None:
        if event_id := self._selected_event():
            self._callbacks["open"](event_id)

    def _notify(self, lparam: int) -> None:
        if not lparam:
            return
        header = _Notification.from_address(lparam)
        if header.source != self.hwnd or header.code != -101 or self._syncing:  # LVN_ITEMCHANGED
            return
        event = _ListNotification.from_address(lparam)
        if (event.new_state & _LVIS_SELECTED) and not (event.old_state & _LVIS_SELECTED):
            self._pending.append(("select", self._event_id(event.item)))

    def _control_message(self, message: int, _wparam: int, lparam: int) -> bool:
        if message in (_WM_MOUSEMOVE, _WM_LBUTTONUP):
            x, y = ct.c_short(lparam & 0xFFFF).value, ct.c_short((lparam >> 16) & 0xFFFF).value
            hit = _HitTest(point=wt.POINT(x, y))
            event_id = self._event_id(_send(self.hwnd, _LVM_SUBITEMHITTEST, 0, ct.addressof(hit)))
            if message == _WM_LBUTTONUP:
                if event_id:
                    self._pending.append(("open", event_id))
            else:
                if not self._tracking:
                    track = _TrackMouse(ct.sizeof(_TrackMouse), 2, self.hwnd, 0)  # TME_LEAVE
                    self._tracking = bool(_track_mouse(ct.byref(track)))
                screen = wt.POINT()
                if _cursor(ct.byref(screen)) and (screen.x, screen.y) != self._last_pointer:
                    self._last_pointer = (screen.x, screen.y)
                    self._pending.append(("preview", event_id))
        elif message == _WM_MOUSELEAVE:
            self._tracking = False
            self._pending.append(("preview", None))
        return False

    def _dispatch(self, action: str, value: str | None) -> None:
        # Rapid native navigation can queue multiple selection notifications.
        if action == "select" and value != self._selected_event():
            return
        if value in self._indices or action == "preview" and value is None:
            self._callbacks[action](value)


class WindowsEvidence(_NativeControl):
    """Evidence for the opened event, readable through the native edit control."""

    def __init__(self, widget, scale, *, ensure_visible, escape, back) -> None:
        self._ensure_visible = ensure_visible
        # WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_VSCROLL |
        # ES_MULTILINE | ES_AUTOVSCROLL | ES_READONLY
        super().__init__(widget, scale, "EDIT", 0x50210844, widget, escape=escape, back=back)
        _send(self.hwnd, 0x00C5, 0x7FFFFFFE, 0)  # EM_SETLIMITTEXT
        self._text = ""

    @property
    def _inset(self) -> int:
        return self.scale.ring_px

    def set_text(self, text: str) -> None:
        text = text.replace("\0", "\u2400").replace("\n", "\r\n")
        if text != self._text:
            _set_text(self.hwnd, text)
            self._text = text

    def _dispatch(self, action: str, value: str | None) -> None:
        if action == "reveal" and self._ensure_visible is not None and _get_focus() == self.hwnd:
            self._ensure_visible(self.widget)

    def _control_message(self, message: int, wparam: int, _lparam: int) -> bool:
        if message == _WM_SETFOCUS:
            # Native edit focus can arrive without the Tk event the page follows.
            self._pending.append(("reveal", None))
        # Read-only edit controls still support copying unless it is blocked.
        if message in (*_CLIPBOARD_MESSAGES, _WM_CONTEXTMENU):
            return True
        if message == _WM_CHAR and wparam in (3, 22, 24):  # Ctrl+C, Ctrl+V, Ctrl+X
            return True
        if message == _WM_KEYDOWN:
            return (wparam == 0x2D and (_key_state(0x11) < 0 or _key_state(0x10) < 0)
                    or wparam == 0x2E and _key_state(0x10) < 0)
        return False
