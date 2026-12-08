"""Shared text sizes, DPI-aware targets, and focus styling for the CR-139 windows.

The operator guide and the action timeline each use one ``UiScale`` per Tk
root. It offers three text sizes, **Large**, **Larger**, and **Largest**, whose
body text is 22, 26, and 30 logical pixels at 100% display scale. Every
independent session starts at Larger. Changing the size reconfigures fonts,
styles, and control padding in place, so widgets keep their contents, focus,
and selection. The size is held in memory only.

Actionable list rows, primary buttons, and choices are at least
``max(56, 2.7 x body)`` logical pixels high. ``enable_dpi_awareness`` makes the
process system-DPI-aware on Windows before Tk opens a window, so logical pixels
are converted with the display's real DPI and text stays sharp at 125% or 150%.

Keyboard focus is a 4-logical-pixel ring in a high-contrast blue around
buttons, choices, lists, the size selector, and text panes. ``ScrollPage`` and
``FlowRow`` keep every control reachable at Largest in the 900 x 560 minimum
window by scrolling the page and wrapping rows of buttons.

Nothing here reads or writes the clipboard, a settings file, or the network.
"""

from __future__ import annotations

import math
import sys
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk
from typing import Any, Callable, Optional

SIZES = (("large", "Large", 22), ("larger", "Larger", 26), ("largest", "Largest", 30))
SIZE_NAMES = tuple(name for name, _, _ in SIZES)
SIZE_LABELS = {name: label for name, label, _ in SIZES}
BODY_LOGICAL = {name: body for name, _, body in SIZES}
DEFAULT_SIZE = "larger"
MIN_WINDOW = (900, 560)
MIN_TARGET = 56
TARGET_RATIO = 2.7
RING = 4
BORDER = 2

INK = "#17362f"
TEXT = "#20352e"
MUTED = "#415b51"
LINE = "#a2b3a6"
PAPER = "#fffef9"
BACKGROUND = "#f3f2e9"
GREEN = "#185742"
DARK = "#113e32"
SOFT = "#e5efe6"
FOCUS = "#174fc1"
ERROR = "#872d17"
DISABLED = "#7d8c84"

SELECTED_MARK = "●"  # filled circle
UNSELECTED_MARK = "○"  # open circle


def target_logical(body: float) -> float:
    """Minimum height of an actionable row or primary button, in logical pixels."""
    return max(float(MIN_TARGET), TARGET_RATIO * body)


def size_name(value: str) -> str:
    """A size name from a name or a visible label, such as ``Largest``."""
    lowered = str(value).strip().lower()
    if lowered in SIZE_NAMES:
        return lowered
    raise ValueError("unknown text size")


def enable_dpi_awareness() -> str:
    """Make this process system-DPI-aware on Windows. Call before Tk opens a
    window; later calls leave the established mode unchanged. Returns the
    process's DPI awareness mode as text."""
    if sys.platform != "win32":
        return "not windows"
    import ctypes

    try:
        shcore = ctypes.windll.shcore
    except OSError:
        shcore = None
    if shcore is not None:
        shcore.SetProcessDpiAwareness(1)
        mode = ctypes.c_int(-1)
        if shcore.GetProcessDpiAwareness(None, ctypes.byref(mode)) == 0:
            return {0: "unaware", 1: "system", 2: "per-monitor"}.get(mode.value, "unknown")
        return "unknown"
    try:
        return "system" if ctypes.windll.user32.SetProcessDPIAware() else "unknown"
    except (AttributeError, OSError):
        return "unaware"


def activate_on_keys(widget: tk.Widget) -> None:
    """Enter, keypad Enter, and Space each invoke a button or choice once,
    immediately. Tk's own Space binding for classic buttons invokes 100 ms
    later; this binding replaces it, so every key behaves the same way."""

    def invoke(_event: Any = None) -> str:
        if str(widget.cget("state")) != "disabled":
            widget.invoke()
        return "break"

    for sequence in ("<Return>", "<KP_Enter>", "<Key-space>"):
        widget.bind(sequence, invoke)


def bind_ring(frame: tk.Misc, widget: tk.Widget) -> None:
    """Show ``frame``'s ring while ``widget`` has keyboard focus.

    The ring colour is switched on Tk's own focus events. Tk on Windows does
    not paint a classic button's highlight in its focus colour reliably, so
    buttons and choices use this switch on themselves as well."""
    widget.bind("<FocusIn>", lambda _e: frame.configure(highlightbackground=FOCUS), add="+")
    widget.bind("<FocusOut>", lambda _e: frame.configure(highlightbackground=BACKGROUND), add="+")


def _alive(widget: tk.Misc) -> bool:
    try:
        return bool(widget.winfo_exists())
    except tk.TclError:
        return False


class UiScale:
    """Text size, fonts, styles, and target dimensions for one Tk root."""

    def __init__(self, root: tk.Misc, size: str = DEFAULT_SIZE) -> None:
        self.root = root
        self.factor = root.winfo_fpixels("1i") / 96.0
        self.size = size_name(size)
        self.var = tk.StringVar(root, value=SIZE_LABELS[self.size])
        self._listeners: list[Callable[[], None]] = []
        self._buttons: list[tuple[TargetButton, bool]] = []
        self._choices: list[TargetChoice] = []
        self._rings: list[tk.Frame] = []
        self._button_pady = 0
        self._choice_pady = 0
        family = tkfont.nametofont("TkDefaultFont", root=root).actual("family")
        self.family = family
        self.body = tkfont.Font(root=root, family=family)
        self.bold = tkfont.Font(root=root, family=family, weight="bold")
        self.heading = tkfont.Font(root=root, family=family, weight="bold")
        self.small = tkfont.Font(root=root, family=family)
        self.style = ttk.Style(root)
        self.size_box: Optional[ttk.Combobox] = None
        self.apply()

    # --- Dimensions ---------------------------------------------------------------

    def px(self, logical: float) -> int:
        """Logical pixels at 100% display scale as physical pixels."""
        return int(round(logical * self.factor))

    @property
    def body_logical(self) -> int:
        return BODY_LOGICAL[self.size]

    @property
    def body_px(self) -> int:
        return self.px(self.body_logical)

    @property
    def target_px(self) -> int:
        return self.px(target_logical(self.body_logical))

    @property
    def ring_px(self) -> int:
        return max(2, self.px(RING))

    @property
    def border_px(self) -> int:
        return max(1, self.px(BORDER))

    @property
    def gap_px(self) -> int:
        return self.px(10)

    def min_window(self) -> tuple[int, int]:
        return self.px(MIN_WINDOW[0]), self.px(MIN_WINDOW[1])

    # --- Size changes --------------------------------------------------------------

    def subscribe(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def set_size(self, value: str) -> None:
        name = size_name(value)
        self.var.set(SIZE_LABELS[name])
        if name == self.size:
            return
        self.size = name
        self.apply()

    def apply(self) -> None:
        body = self.body_px
        self.body.configure(size=-body)
        self.bold.configure(size=-body)
        self.heading.configure(size=-self.px(self.body_logical * 1.3))
        self.small.configure(size=-self.px(self.body_logical * 0.86))
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkTooltipFont"):
            tkfont.nametofont(name, root=self.root).configure(family=self.family, size=-body)
        tkfont.nametofont("TkHeadingFont", root=self.root).configure(family=self.family, size=-body, weight="bold")
        self._configure_styles()
        self._fit_controls()
        for listener in list(self._listeners):
            listener()

    def _configure_styles(self) -> None:
        style = self.style
        target = self.target_px
        linespace = self.body.metrics("linespace")
        style.configure(".", font=self.body)
        style.configure("TFrame", background=BACKGROUND)
        style.configure("TLabel", background=BACKGROUND, foreground=TEXT, font=self.body)
        style.configure("Bold.TLabel", font=self.bold, foreground=INK)
        style.configure("Heading.TLabel", font=self.heading, foreground=INK)
        style.configure("Muted.TLabel", font=self.small, foreground=MUTED)
        style.configure("Error.TLabel", font=self.bold, foreground=ERROR)
        style.configure("Notice.TLabel", background=SOFT, foreground=DARK, padding=(self.px(10), self.px(6)))
        style.configure("Preview.TLabel", background=PAPER, foreground=TEXT, padding=(self.px(8), self.px(6)),
                        relief="groove")
        style.configure("TLabelframe", background=BACKGROUND)
        style.configure("TLabelframe.Label", background=BACKGROUND, foreground=INK, font=self.bold)
        style.configure("Treeview", rowheight=target, font=self.body, background=PAPER, fieldbackground=PAPER,
                        foreground=TEXT)
        style.configure("Treeview.Heading", font=self.bold, padding=(self.px(6), self.px(6)))
        style.map(
            "Treeview",
            background=[("selected", "focus", GREEN), ("selected", "!focus", SOFT)],
            foreground=[("selected", "focus", "#ffffff"), ("selected", "!focus", DARK)],
        )
        vertical = max(self.px(4), math.ceil((target - linespace - 2 * self.border_px) / 2))
        style.configure("TCombobox", padding=(self.px(8), vertical, self.px(8), vertical))
        style.configure("Vertical.TScrollbar", arrowsize=self.px(16))
        style.configure("Horizontal.TScrollbar", arrowsize=self.px(16))
        self.root.option_add("*TCombobox*Listbox.font", str(self.body))

    def _probe_pady(self, widget: tk.Widget) -> int:
        try:
            base = widget.winfo_reqheight()
        finally:
            widget.destroy()
        return max(self.px(4), math.ceil((self.target_px - base) / 2))

    def _fit_controls(self) -> None:
        common = dict(bd=self.border_px, highlightthickness=self.ring_px, pady=0)
        self._button_pady = self._probe_pady(tk.Label(self.root, text="Ag", font=self.bold, **common))
        self._choice_pady = self._probe_pady(tk.Label(self.root, text="Ag", font=self.body, **common))
        self._buttons = [(button, primary) for button, primary in self._buttons if _alive(button)]
        for button, _ in self._buttons:
            button.configure(pady=self._button_pady, padx=self.px(16), bd=self.border_px,
                             highlightthickness=self.ring_px)
        self._choices = [choice for choice in self._choices if _alive(choice)]
        for choice in self._choices:
            choice.configure(pady=self._choice_pady, padx=self.px(14), bd=self.border_px,
                             highlightthickness=self.ring_px)
        self._rings = [ring for ring in self._rings if _alive(ring)]
        for ring in self._rings:
            ring.configure(highlightthickness=self.ring_px)

    # --- Widgets -----------------------------------------------------------------

    def button(self, parent: tk.Misc, text: str, command: Optional[Callable[[], Any]] = None, *,
               primary: bool = False) -> "TargetButton":
        """A full-word button at least the target height, with a focus ring.
        Enter, keypad Enter, Space, and a click each invoke it once."""
        button = TargetButton(parent, self, text, command, primary=primary)
        self._buttons.append((button, primary))
        return button

    @staticmethod
    def set_primary(button: "TargetButton", primary: bool) -> None:
        button.set_primary(primary)

    def choice(self, parent: tk.Misc, text: str, variable: tk.StringVar, value: str) -> "TargetChoice":
        """One explicit result choice, drawn as a full-width target. Its text
        starts with a filled circle when selected and an open circle otherwise."""
        choice = TargetChoice(parent, self, text, variable, value)
        self._choices.append(choice)
        return choice

    def ring(self, parent: tk.Misc) -> tk.Frame:
        """A container that shows the focus ring around the one widget inside."""
        frame = tk.Frame(parent, highlightthickness=self.ring_px, highlightbackground=BACKGROUND,
                         highlightcolor=FOCUS, bd=0, bg=BACKGROUND)
        self._rings.append(frame)
        return frame

    def size_control(self, parent: tk.Misc) -> ttk.Frame:
        """The always-available **Text size** selector: Large, Larger, Largest."""
        frame = ttk.Frame(parent)
        ttk.Label(frame, text="Text size", style="Bold.TLabel").pack(side="left", padx=(0, self.px(8)))
        ring = self.ring(frame)
        ring.pack(side="left")
        box = ttk.Combobox(ring, state="readonly", values=[label for _, label, _ in SIZES], textvariable=self.var,
                           width=8, font=self.body, takefocus=1)
        box.pack()
        bind_ring(ring, box)
        box.bind("<<ComboboxSelected>>", lambda _e: self.set_size(self.var.get()))
        box.bind("<MouseWheel>", lambda _e: "break")
        self.size_box = box
        return frame


class _Target(tk.Label):
    """Shared behaviour of the large controls.

    They are drawn as labels because Tk 8.6 on Windows does not paint a
    classic button's or radio button's highlight ring, while it does paint a
    label's. Each control takes keyboard focus, shows the blue ring while it
    has focus, and is invoked once by Enter, keypad Enter, Space, or a click
    released over it. A disabled control is skipped by Tab and ignores input."""

    def __init__(self, parent: tk.Misc, scale: UiScale, text: str, font: tkfont.Font, pady: int,
                 **options: Any) -> None:
        super().__init__(
            parent,
            text=text,
            font=font,
            cursor="hand2",
            relief="solid",
            bd=scale.border_px,
            highlightthickness=scale.ring_px,
            highlightcolor=FOCUS,
            highlightbackground=BACKGROUND,
            pady=pady,
            # Tk's own rule: focusable while enabled (it has key bindings),
            # skipped by Tab while disabled.
            takefocus="",
            disabledforeground=DISABLED,
            **options,
        )
        self._hover = False
        self._pressed = False
        activate_on_keys(self)
        bind_ring(self, self)
        self.bind("<Enter>", lambda _e: self._set_hover(True), add="+")
        self.bind("<Leave>", lambda _e: self._set_hover(False), add="+")
        self.bind("<ButtonPress-1>", self._press, add="+")
        self.bind("<ButtonRelease-1>", self._release, add="+")

    def enabled(self) -> bool:
        return str(self.cget("state")) != "disabled"

    def invoke(self) -> Any:  # pragma: no cover - defined by subclasses
        raise NotImplementedError

    def _paint(self) -> None:  # pragma: no cover - defined by subclasses
        raise NotImplementedError

    def _set_hover(self, hover: bool) -> None:
        self._hover = hover
        self._paint()

    def _press(self, _event: Any) -> str:
        if self.enabled():
            self._pressed = True
            self.configure(relief="sunken")
        return "break"

    def _release(self, event: Any) -> str:
        pressed, self._pressed = self._pressed, False
        if not _alive(self):
            return "break"
        self.configure(relief="solid")
        inside = 0 <= int(event.x) < self.winfo_width() and 0 <= int(event.y) < self.winfo_height()
        if pressed and inside and self.enabled():
            self.invoke()
        return "break"


class TargetButton(_Target):
    """A full-word push button."""

    def __init__(self, parent: tk.Misc, scale: UiScale, text: str, command: Optional[Callable[[], Any]], *,
                 primary: bool = False) -> None:
        self.command = command
        self._primary = primary
        super().__init__(parent, scale, text, scale.bold, scale._button_pady, padx=scale.px(16), justify="center",
                         anchor="center")
        self._paint()

    def invoke(self) -> Any:
        if self.enabled() and self.command is not None:
            return self.command()
        return None

    def set_primary(self, primary: bool) -> None:
        self._primary = primary
        self._paint()

    def _paint(self) -> None:
        if self._primary:
            background, foreground = (DARK if self._hover else GREEN), "#ffffff"
        else:
            background, foreground = (SOFT if self._hover else PAPER), DARK
        self.configure(bg=background, fg=foreground, activebackground=background, activeforeground=foreground)


class TargetChoice(_Target):
    """One choice of a group that shares ``variable``. Selected, it reads with
    a filled circle on a tinted background; otherwise with an open circle."""

    def __init__(self, parent: tk.Misc, scale: UiScale, text: str, variable: tk.StringVar, value: str) -> None:
        self.label = text
        self.variable = variable
        self.value = value
        super().__init__(parent, scale, f"{UNSELECTED_MARK} {text}", scale.body, scale._choice_pady,
                         padx=scale.px(14), justify="left", anchor="w")
        variable.trace_add("write", lambda *_a: self._paint())
        self._paint()

    def invoke(self) -> None:
        if self.enabled():
            self.variable.set(self.value)

    def selected(self) -> bool:
        return self.variable.get() == self.value

    def _paint(self) -> None:
        if not _alive(self):
            return
        selected = self.selected()
        background = SOFT if selected or self._hover else PAPER
        self.configure(text=f"{SELECTED_MARK if selected else UNSELECTED_MARK} {self.label}", bg=background,
                       fg=DARK if selected else TEXT, activebackground=background)


class WrapLabel(ttk.Label):
    """A label whose text wraps to the width it is given."""

    def __init__(self, parent: tk.Misc, scale: UiScale, **options: Any) -> None:
        options.setdefault("wraplength", scale.px(560))
        options.setdefault("justify", "left")
        super().__init__(parent, **options)
        self.bind("<Configure>", self._wrap, add="+")

    def _wrap(self, event: Any) -> None:
        width = max(40, int(event.width) - 4)
        if int(str(self.cget("wraplength")) or 0) != width:
            self.configure(wraplength=width)


class FlowRow(ttk.Frame):
    """Controls placed left to right that wrap onto further rows when the
    window is narrow. Keyboard order stays the order of creation."""

    def __init__(self, parent: tk.Misc, scale: UiScale, **options: Any) -> None:
        super().__init__(parent, **options)
        self.scale = scale
        self.items: list[tk.Widget] = []
        self._hidden: set[str] = set()
        self._wrapped: dict[str, int] = {}
        self._key: Any = None
        self.bind("<Configure>", lambda event: self.relayout(int(event.width)), add="+")
        scale.subscribe(self.refresh)

    def add(self, widget: tk.Widget, *, visible: bool = True) -> Any:
        self.items.append(widget)
        if not visible:
            self._hidden.add(str(widget))
        self.refresh()
        return widget

    def set_visible(self, widget: tk.Widget, visible: bool) -> None:
        name = str(widget)
        if visible:
            self._hidden.discard(name)
        else:
            self._hidden.add(name)
        self.refresh()

    def is_visible(self, widget: tk.Widget) -> bool:
        return str(widget) not in self._hidden

    def refresh(self) -> None:
        self._key = None
        if _alive(self):
            self.relayout()

    def relayout(self, width: Optional[int] = None) -> None:
        if not _alive(self):
            return
        width = int(width if width is not None else self.winfo_width())
        gap = self.scale.gap_px
        shown = [widget for widget in self.items if str(widget) not in self._hidden and _alive(widget)]
        for widget in shown:
            if isinstance(widget, _Target) and str(widget) in self._wrapped:
                widget.configure(wraplength=0)
                del self._wrapped[str(widget)]
        if width <= 1:
            width = sum(widget.winfo_reqwidth() + gap for widget in shown) or 1
        placements = []
        x = y = row_height = 0
        for widget in shown:
            if isinstance(widget, _Target) and widget.winfo_reqwidth() > width:
                inset = 2 * (int(widget.cget("padx")) + int(widget.cget("bd")) + int(widget.cget("highlightthickness")))
                widget.configure(wraplength=max(40, width - inset))
                self._wrapped[str(widget)] = width
            req_w, req_h = widget.winfo_reqwidth(), widget.winfo_reqheight()
            if x > 0 and x + req_w > width:
                x, y, row_height = 0, y + row_height + gap, 0
            placements.append((widget, x, y, min(req_w, width)))
            x += req_w + gap
            row_height = max(row_height, req_h)
        total = y + row_height
        key = (width, tuple((str(widget), px, py, pw) for widget, px, py, pw in placements), total)
        if key == self._key:
            return
        self._key = key
        for widget in self.items:
            if _alive(widget) and widget not in [placed for placed, _, _, _ in placements]:
                widget.place_forget()
        for widget, px, py, pw in placements:
            widget.place(x=px, y=py, width=pw)
        widest = max((widget.winfo_reqwidth() for widget, _, _, _ in placements), default=1)
        self.configure(width=min(widest, width), height=max(1, total))


class ScrollPage(ttk.Frame):
    """A vertically scrolling page. Its ``inner`` frame fills the viewport and
    grows past it when its contents need more height, so every control stays
    reachable. Keyboard focus scrolls the focused control into view."""

    def __init__(self, parent: tk.Misc, scale: UiScale) -> None:
        super().__init__(parent)
        self.scale = scale
        # No scroll increment: it would snap scrolling to steps and could
        # leave the bottom edge of a control just out of view.
        self.canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg=BACKGROUND, takefocus=0)
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview, takefocus=0)
        self.inner = ttk.Frame(self.canvas)
        self._item = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.bar.grid(row=0, column=1, sticky="ns")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.inner.columnconfigure(0, weight=1)
        self.inner.rowconfigure(0, weight=1)
        self._size: Optional[tuple[int, int]] = None
        self._pending = False
        self.canvas.bind("<Configure>", lambda _e: self.refresh(), add="+")
        scale.subscribe(self.schedule)
        # Tk sends no event when the contents of a full page ask for more
        # height, so the page also compares its contents' height every 200 ms.
        self.after(self.WATCH_MS, self._watch)

    WATCH_MS = 200

    def _watch(self) -> None:
        if not _alive(self):
            return
        try:
            wanted = (max(1, self.canvas.winfo_width()),
                      max(self.canvas.winfo_height(), self.inner.winfo_reqheight()))
            if wanted != self._size:
                self.refresh()
            self.after(self.WATCH_MS, self._watch)
        except tk.TclError:
            pass

    def schedule(self, _event: Any = None) -> None:
        if not self._pending and _alive(self):
            self._pending = True
            self.after_idle(self.refresh)

    def refresh(self) -> None:
        self._pending = False
        if not _alive(self):
            return
        width = max(1, self.canvas.winfo_width())
        height = max(1, self.canvas.winfo_height())
        inner_height = max(height, self.inner.winfo_reqheight())
        if (width, inner_height) != self._size:
            self._size = (width, inner_height)
            self.canvas.itemconfigure(self._item, width=width, height=inner_height)
            self.canvas.configure(scrollregion=(0, 0, width, inner_height))

    def viewport_height(self) -> int:
        return max(1, self.canvas.winfo_height())

    def contains(self, widget: Any) -> bool:
        if not isinstance(widget, tk.Misc):
            return False
        node: Optional[tk.Misc] = widget
        while node is not None:
            if node is self.inner:
                return True
            node = node.master
        return False

    def to_top(self) -> None:
        self.canvas.yview_moveto(0.0)

    def ensure_visible(self, widget: tk.Misc) -> None:
        """Scroll so ``widget`` is in view, or its top is, if it is taller
        than the viewport."""
        if not self.contains(widget) or not widget.winfo_ismapped():
            return
        self.inner.update_idletasks()
        self.refresh()
        total = self._size[1] if self._size else self.inner.winfo_height()
        view = self.viewport_height()
        if total <= view:
            return
        top = widget.winfo_rooty() - self.inner.winfo_rooty()
        bottom = top + widget.winfo_height()
        first = int(self.canvas.canvasy(0))
        if top < first or bottom - top >= view:
            target = top
        elif bottom > first + view:
            target = bottom - view
        else:
            return
        self.canvas.yview_moveto(max(0.0, min(1.0, target / total)))

    def scroll(self, units: int) -> None:
        self.canvas.yview_scroll(units, "units")


def install_page_behaviour(root: tk.Misc, page: ScrollPage) -> None:
    """Refresh the page when anything in the window resizes, keep the focused
    control in view, and let the mouse wheel scroll the page outside lists and
    text panes, which scroll themselves."""
    root.bind("<Configure>", page.schedule, add="+")

    def follow_focus(event: Any) -> None:
        widget = event.widget
        if isinstance(widget, tk.Misc) and page.contains(widget):
            root.after_idle(lambda: _alive(widget) and page.ensure_visible(widget))

    root.bind("<FocusIn>", follow_focus, add="+")

    def wheel(event: Any) -> None:
        widget = event.widget
        if not isinstance(widget, tk.Misc) or isinstance(widget, (ttk.Treeview, tk.Text, tk.Listbox, ttk.Combobox)):
            return
        if page.contains(widget) or widget is page.canvas:
            page.scroll(-3 if event.delta > 0 else 3)

    root.bind_all("<MouseWheel>", wheel, add="+")
