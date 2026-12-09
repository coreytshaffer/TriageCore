"""Native ``tkinter`` window for the checklist-review action timeline (CR-139).

The window only binds input and renders what the Tk-free view model in
``checklist_review_timeline`` provides. It has three views: the run list, a
run view with the saved decision and items, and an item's timeline with a
preview strip and a docked, non-modal details pane.

It runs standalone, opened by ``tc checklist-review timeline`` through
``launch(snapshot, navigator)``, or mounted in the operator guide's window
(``checklist_review_guide_tk``), which then shares its one Tk root, event loop,
and text size. Both start at **Larger** and offer **Large**, **Larger**, and
**Largest** (``checklist_review_ui_scale``). Changing the size keeps the focused
row, the preview, and any pinned details. Lists, rows, and buttons scale with
the display's DPI, and the page scrolls so every control stays reachable.

Hover and keyboard focus change only the preview strip. A pointer that has not
moved does not take the preview from the keyboard, even when scrolling, a
resize, or a size change moves another row under it. Click, tap, or Enter
opens a row's details, which stay open while other rows are previewed. Close
or Escape returns focus and scroll to the row where the details opened. Back
(or Alt+Left) returns to the same item and then the same run.

The window renders saved evidence and delegates explicitly approved actions
to separate workers. Private evidence stays in the details pane, whose copy
gestures are disabled. The title shows the run ID only.
"""

from __future__ import annotations

import sys
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Optional

from triage_core.checklist_review import ChecklistReviewError
from triage_core.checklist_review_timeline import ERROR_CODES, CheckpointRef, Link, Navigator, RunTimeline, StoreSnapshot
from triage_core.checklist_review_ui_scale import (
    BACKGROUND,
    DEFAULT_SIZE,
    FOCUS,
    PAPER,
    FlowRow,
    ScrollPage,
    TargetButton,
    UiScale,
    WrapLabel,
    bind_ring,
    enable_dpi_awareness,
    install_page_behaviour,
)

TITLE = "Checklist review timeline"
UNEXPECTED_CALLBACK_CODE = "timeline_display_unavailable"
FOCUS_RING = FOCUS
# Column name, heading, and the widest content shown before the list scrolls
# sideways, in widths of the digit zero.
TIMELINE_COLUMNS = (
    ("seq", "Seq", 6),
    ("time", "Time (UTC)", 21),
    ("scope", "Scope", 6),
    ("category", "Category", 28),
    ("stage", "Stage", 24),
    ("actor", "Actor", 26),
    ("outcome", "Outcome", 64),
    ("event", "Event ID", 38),
)
RUN_COLUMNS = (
    ("run", "Run ID", 38),
    ("created", "Created (UTC)", 34),
    ("origin", "Origin", 56),
    ("case", "Case", 8),
    ("attempt", "Attempt / reason / stage", 44),
    ("decision", "Saved decision", 34),
)
ITEM_COLUMNS = (("item", "Item", 24), ("events", "Saved events", 40))
BLOCKED_COPY_SEQUENCES = (
    "<<Copy>>",
    "<<Cut>>",
    "<Control-c>",
    "<Control-C>",
    "<Control-x>",
    "<Control-X>",
    "<Control-Insert>",
    "<Shift-Delete>",
)
# Logical window size of a standalone session, before the screen limits it.
STANDALONE_WINDOW = (1440, 820)


def _create_root() -> tk.Tk:
    return tk.Tk()


def launch(
    snapshot: StoreSnapshot,
    navigator: Navigator,
    *,
    size: str = DEFAULT_SIZE,
    on_ready: Optional[Callable[["TimelineWindow"], None]] = None,
    checkpoint_loader: Optional[Callable[[CheckpointRef], RunTimeline]] = None,
    resume_launcher: Optional[Callable[[CheckpointRef], Callable[[], Optional[int]]]] = None,
    rollback_preview: Optional[Callable[[CheckpointRef], tuple[str, Optional[str]]]] = None,
    rollback_launcher: Optional[Callable[[CheckpointRef, str], Callable[[], Optional[int]]]] = None,
) -> int:
    """Open the window on the navigator's entry point and run until closed.

    An independent launch starts at Larger. ``size`` carries a size chosen
    elsewhere, as the operator guide does for its fresh-process restart check.
    ``on_ready`` runs once the window is shown."""
    enable_dpi_awareness()
    try:
        root = _create_root()
    except tk.TclError:
        raise ChecklistReviewError("timeline_display_unavailable") from None
    try:
        try:
            window = TimelineWindow(
                root, snapshot, navigator, scale=UiScale(root, size),
                checkpoint_loader=checkpoint_loader, resume_launcher=resume_launcher,
                rollback_preview=rollback_preview, rollback_launcher=rollback_launcher,
            )
        except tk.TclError:
            raise ChecklistReviewError("timeline_display_unavailable") from None
        if on_ready is not None:
            root.update()
            on_ready(window)
        window.run()
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass
    return 0


def _break(_event: Any = None) -> str:
    return "break"


def callback_code(exc: BaseException) -> str:
    """The one approved reason code reported for a failed callback."""
    if isinstance(exc, ChecklistReviewError) and exc.reason_code in ERROR_CODES:
        return exc.reason_code
    return UNEXPECTED_CALLBACK_CODE


def _report_callback_error(_kind: Any, exc: BaseException, _traceback: Any) -> None:
    """Report a failed callback as one line with one approved reason code.

    A recognized error keeps its code. Anything else, including a closed code
    outside the approved set, reads ``timeline_display_unavailable``. The
    exception's class, message, any path, and the traceback are never printed.
    A process without a console, such as one started by ``pythonw``, has no
    stderr, and the line is skipped."""
    stream = sys.stderr
    if stream is None:
        return
    stream.write(f"tc: error: checklist-review timeline: {callback_code(exc)}\n")
    stream.flush()


class TimelineWindow:
    """The run list, run view, and timeline. Standalone, it owns the window,
    its size control, and its scrolling page. Mounted, it renders into the
    host's ``container`` on the host's ``page`` and shares the host's scale."""

    TREE_ROWS = 3

    def __init__(
        self,
        root: tk.Tk,
        snapshot: StoreSnapshot,
        navigator: Navigator,
        *,
        scale: Optional[UiScale] = None,
        page: Optional[ScrollPage] = None,
        container: Optional[tk.Misc] = None,
        set_title: Optional[Callable[[str], None]] = None,
        checkpoint_loader: Optional[Callable[[CheckpointRef], RunTimeline]] = None,
        resume_launcher: Optional[Callable[[CheckpointRef], Callable[[], Optional[int]]]] = None,
        rollback_preview: Optional[Callable[[CheckpointRef], tuple[str, Optional[str]]]] = None,
        rollback_launcher: Optional[Callable[[CheckpointRef, str], Callable[[], Optional[int]]]] = None,
    ) -> None:
        self.root = root
        self.snapshot = snapshot
        self.nav = navigator
        self.standalone = container is None
        self.scale = scale or UiScale(root)
        self.link_buttons: list[tuple[Link, TargetButton]] = []
        self._filled_timeline: Optional[tuple[str, str, Optional[CheckpointRef]]] = None
        self._opened_marker: Optional[str] = None
        self._pointer: Optional[tuple[int, int]] = None
        self._set_title = set_title or root.title
        self._columns: dict[str, tuple] = {}
        self._fit_pending = False
        self._windows_events = None
        self._windows_evidence = None
        self._windows_anchor = None
        self._checkpoint_loader = checkpoint_loader
        self._resume_launcher = resume_launcher
        self._rollback_preview = rollback_preview
        self._rollback_launcher = rollback_launcher
        self._worker_action = "resume"
        self._replay_return: Optional[tuple[Navigator, float, Optional[int], Optional[int], float]] = None
        self._confirming_resume = False
        self._resume_poll: Optional[Callable[[], Optional[int]]] = None
        self._resume_timer: Optional[str] = None
        self._resumed_links: dict[str, TargetButton] = {}
        self._checkpoint_actions = None
        self.active = True
        self.size_control: Optional[ttk.Frame] = None

        if self.standalone:
            root.report_callback_exception = _report_callback_error
            root.configure(bg=BACKGROUND)
            root.title(TITLE)
            scale_ = self.scale
            screen_w = root.winfo_screenwidth() / scale_.factor
            screen_h = root.winfo_screenheight() / scale_.factor
            width = max(900, min(STANDALONE_WINDOW[0], screen_w - 60))
            height = max(560, min(STANDALONE_WINDOW[1], screen_h - 90))
            root.geometry(f"{scale_.px(width)}x{scale_.px(height)}")
            root.minsize(*scale_.min_window())
            root.columnconfigure(0, weight=1)
            root.rowconfigure(1, weight=1)
            toolbar = ttk.Frame(root, padding=(scale_.px(12), scale_.px(8)))
            toolbar.grid(row=0, column=0, sticky="ew")
            self.size_control = scale_.size_control(toolbar)
            self.size_control.pack(side="left")
            page = ScrollPage(root, scale_)
            page.grid(row=1, column=0, sticky="nsew")
            install_page_behaviour(root, page)
            container = page.inner
        self.page = page
        self.container = container
        container.columnconfigure(0, weight=1)
        container.rowconfigure(0, weight=1)
        root.bind("<Escape>", self._on_escape, add="+")
        root.bind("<Alt-Left>", self._on_back, add="+")
        if resume_launcher is not None:
            root.bind("<Destroy>", self._stop_resume_poll, add="+")
        self._bold = self.scale.bold

        self._build_runs_page()
        self._build_run_page()
        self._build_timeline_page()
        self.scale.subscribe(self._on_scale)
        if page is not None:
            page.canvas.bind("<Configure>", lambda _e: self._schedule_fit(), add="+")
        self.render()

    def run(self) -> None:
        self.root.mainloop()

    def show(self, snapshot: StoreSnapshot, navigator: Navigator) -> None:
        """Show another snapshot or entry point in the same widgets."""
        self.snapshot = snapshot
        self.nav = navigator
        self._filled_timeline = None
        self._opened_marker = None
        self._windows_anchor = None
        self._replay_return = None
        self.active = True
        self.render()

    def hide(self) -> None:
        self.active = False
        for page in (self.runs_page, self.run_page, self.timeline_page):
            page.grid_remove()

    # --- Construction ---------------------------------------------------------

    def _ring(self, parent: tk.Misc) -> tk.Frame:
        """A container whose border shows when the widget inside has focus."""
        return self.scale.ring(parent)

    @staticmethod
    def _bind_ring(frame: tk.Frame, widget: tk.Widget) -> None:
        bind_ring(frame, widget)

    def _tree(self, parent: tk.Misc, columns: tuple, height: int, *, native_scrollbars: bool = False) -> tuple[tk.Frame, ttk.Treeview]:
        frame = self._ring(parent)
        tree = ttk.Treeview(
            frame, columns=[name for name, _, _ in columns], show="headings", height=height, selectmode="browse"
        )
        for name, heading, _ in columns:
            tree.heading(name, text=heading, anchor="w")
            tree.column(name, minwidth=40, stretch=False, anchor="w")
        tree.grid(row=0, column=0, sticky="nsew")
        if not native_scrollbars:
            vertical = ttk.Scrollbar(frame, orient="vertical", command=tree.yview, takefocus=0)
            horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview, takefocus=0)
            tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
            vertical.grid(row=0, column=1, sticky="ns")
            horizontal.grid(row=1, column=0, sticky="ew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self._bind_ring(frame, tree)
        self._columns[str(tree)] = columns
        tree.bind("<Configure>", lambda _e, tree=tree: self._keep_focus_in_view(tree), add="+")
        return frame, tree

    def _keep_focus_in_view(self, tree: ttk.Treeview) -> None:
        """When a list is first shown or changes size, keep its focused row visible."""
        focused = tree.focus()
        if focused and tree.exists(focused):
            tree.see(focused)
            if self._windows_events is not None and tree is self.tree:
                self._windows_events.select(focused)

    def _pad(self) -> int:
        return self.scale.px(12)

    def _build_runs_page(self) -> None:
        scale = self.scale
        page = ttk.Frame(self.container, padding=self._pad())
        page.columnconfigure(0, weight=1)
        ttk.Label(page, text="Saved runs (read-only)", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        frame, self.runs_tree = self._tree(page, RUN_COLUMNS, self.TREE_ROWS)
        frame.grid(row=1, column=0, sticky="new", pady=(scale.px(6), scale.px(6)))
        controls = FlowRow(page, scale)
        controls.grid(row=2, column=0, sticky="ew")
        self.open_run_button = controls.add(scale.button(controls, "Open run", self._open_focused_run, primary=True))
        controls.add(ttk.Label(controls, text="Enter or double-click opens the focused run.", style="Muted.TLabel"))
        self.runs_status = WrapLabel(page, scale, text="", style="Bold.TLabel")
        self.runs_status.grid(row=3, column=0, sticky="ew", pady=(scale.px(6), 0))
        for sequence in ("<Return>", "<KP_Enter>", "<Double-Button-1>"):
            self.runs_tree.bind(sequence, lambda _e: self._open_focused_run() or "break")
        self.runs_tree.bind("<<TreeviewSelect>>", self._on_run_selected)
        self.runs_page = page
        self._runs_frame = frame

    def _build_run_page(self) -> None:
        scale = self.scale
        page = ttk.Frame(self.container, padding=self._pad())
        page.columnconfigure(0, weight=1)
        self.run_back_button = scale.button(page, "← Back to runs (Alt+Left)", self.go_back)
        self.run_back_button.grid(row=0, column=0, sticky="w")
        self.run_heading = WrapLabel(page, scale, text="", style="Heading.TLabel")
        self.run_heading.grid(row=1, column=0, sticky="ew", pady=(scale.px(8), scale.px(2)))
        self.run_facts = WrapLabel(page, scale, text="")
        self.run_facts.grid(row=2, column=0, sticky="ew")
        self.decision_label = WrapLabel(page, scale, text="", style="Bold.TLabel")
        self.decision_label.grid(row=3, column=0, sticky="ew", pady=(scale.px(8), scale.px(4)))
        links = FlowRow(page, scale)
        links.grid(row=4, column=0, sticky="ew")
        self.based_on_button = links.add(scale.button(links, "Based on", self.open_based_on))
        self.policy_button = links.add(scale.button(links, "Policy result", self.open_policy_result))
        if self._checkpoint_loader is not None:
            self._run_links = links
            self.from_checkpoint_button = links.add(
                scale.accessible_button(links, "From checkpoint", self.open_resume_source), visible=False,
            )
            self.working_checkpoint_button = links.add(
                scale.accessible_button(links, "Working review", self.open_working_checkpoint), visible=False,
            )
        ttk.Label(page, text="Checklist items", style="Bold.TLabel").grid(
            row=5, column=0, sticky="w", pady=(scale.px(12), scale.px(2))
        )
        frame, self.items_tree = self._tree(page, ITEM_COLUMNS, 2)
        frame.grid(row=6, column=0, sticky="new")
        self.open_item_button = scale.button(page, "Open item timeline", self._open_focused_item, primary=True)
        self.open_item_button.grid(row=7, column=0, sticky="w", pady=(scale.px(6), 0))
        for sequence in ("<Return>", "<KP_Enter>", "<Double-Button-1>"):
            self.items_tree.bind(sequence, lambda _e: self._open_focused_item() or "break")
        self.items_tree.bind("<<TreeviewSelect>>", self._on_item_selected)
        self.run_page = page

    def _build_timeline_page(self) -> None:
        scale = self.scale
        page = ttk.Frame(self.container, padding=self._pad())
        page.columnconfigure(0, weight=1, uniform="timeline")
        page.columnconfigure(1, weight=1, uniform="timeline")
        page.rowconfigure(1, weight=1)
        top = ttk.Frame(page)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        top.columnconfigure(0, weight=1)
        self.back_button = scale.accessible_button(top, "← Back to run (Alt+Left)", self.go_back,
                                                  forward_alt_left=True)
        self.back_button.grid(row=0, column=0, sticky="w")
        self.timeline_heading = WrapLabel(top, scale, text="", style="Bold.TLabel")
        self.timeline_heading.grid(row=1, column=0, sticky="ew", pady=(scale.px(6), 0))
        if self._checkpoint_loader is not None:
            actions = self._checkpoint_actions = FlowRow(top, scale)
            actions.grid(row=2, column=0, sticky="ew", pady=(scale.px(6), 0))
            self.replay_checkpoint_button = actions.add(
                scale.accessible_button(actions, "Replay checkpoint", self.replay_checkpoint), visible=False,
            )
            self.resume_checkpoint_button = actions.add(
                scale.accessible_button(actions, "Resume…", self.resume_checkpoint), visible=False,
            )
            self.rollback_button = actions.add(
                scale.accessible_button(actions, "Roll back…", self.rollback_checkpoint), visible=False,
            )
            self.resume_status = WrapLabel(top, scale, text="", style="Muted.TLabel")
            self.resume_status.grid(row=3, column=0, sticky="ew")
            self.resume_status.grid_remove()

        left = ttk.Frame(page)
        left.grid(row=1, column=0, sticky="nsew", pady=(scale.px(8), 0))
        left.columnconfigure(0, weight=1)
        windows = sys.platform == "win32"
        frame, self.tree = self._tree(left, TIMELINE_COLUMNS, self.TREE_ROWS, native_scrollbars=windows)
        frame.grid(row=0, column=0, sticky="new")
        self.tree.tag_configure("opened", font=self._bold)
        self.preview_var = tk.StringVar(value="")
        self.preview_label = WrapLabel(left, scale, textvariable=self.preview_var, style="Preview.TLabel")
        self.preview_label.grid(row=1, column=0, sticky="ew", pady=(scale.px(6), 0))
        self.timeline_hint = WrapLabel(
            left,
            scale,
            text="Hover or move focus to preview. Click or Enter opens details. Escape or Close returns to the row.",
            style="Muted.TLabel",
        )
        self.timeline_hint.grid(row=2, column=0, sticky="ew", pady=(scale.px(4), 0))

        pane = ttk.LabelFrame(page, text="Details", padding=scale.px(8))
        pane.grid(row=1, column=1, sticky="nsew", padx=(scale.px(10), 0), pady=(scale.px(8), 0))
        pane.columnconfigure(0, weight=1)
        pane.rowconfigure(1, weight=1)
        self.details_pane = pane
        self.details_header = WrapLabel(pane, scale, text="")
        self.details_header.grid(row=0, column=0, columnspan=2, sticky="new")
        self.details_text = tk.Text(
            pane,
            wrap="word",
            width=16,
            height=5,
            font="TkTextFont",
            exportselection=False,
            takefocus=1,
            highlightthickness=scale.ring_px,
            highlightcolor=FOCUS_RING,
            highlightbackground=BACKGROUND,
            relief="flat",
            bg=PAPER,
            padx=scale.px(6),
            pady=scale.px(4),
        )
        self.details_text.configure(state="disabled")
        self.details_text.grid(row=1, column=0, sticky="nsew", pady=(scale.px(6), 0))
        if windows:
            from .checklist_review_timeline_win32 import (
                WindowsEventList,
                WindowsEvidence,
            )

            self._windows_evidence = WindowsEvidence(
                self.details_text, scale,
                ensure_visible=self.page.ensure_visible if self.page is not None else None,
                escape=self._on_escape, back=self._on_back,
            )
            self._windows_events = WindowsEventList(
                self.tree, scale, frame, evidence=self._windows_evidence,
                select=self._on_native_selection, open_event=self.open_details,
                preview=self._on_native_preview, escape=self._on_escape, back=self._on_back,
            )
        else:
            details_scroll = ttk.Scrollbar(pane, orient="vertical", command=self.details_text.yview, takefocus=0)
            self.details_text.configure(yscrollcommand=details_scroll.set)
            details_scroll.grid(row=1, column=1, sticky="ns", pady=(scale.px(6), 0))
        self.details_text.tag_configure("heading", font=self._bold, spacing1=scale.px(6))
        for sequence in BLOCKED_COPY_SEQUENCES:
            self.details_text.bind(sequence, _break)
        self.command_label = WrapLabel(pane, scale, text="", style="Muted.TLabel")
        self.command_label.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(scale.px(6), 0))
        self.links_frame = FlowRow(pane, scale)
        self.links_frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(scale.px(6), 0))
        buttons = FlowRow(pane, scale)
        buttons.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(scale.px(6), 0))
        self.details_back_button = buttons.add(
            scale.accessible_button(buttons, "Back (previous details)", self.details_back)
        )
        self.close_button = buttons.add(scale.accessible_button(buttons, "Close details (Esc)", self.close_details))

        tree = self.tree
        tree.bind("<Motion>", self._on_motion)
        tree.bind("<Leave>", self._on_leave)
        tree.bind("<ButtonRelease-1>", self._on_release)
        tree.bind("<FocusIn>", self._on_tree_focus, add="+")
        for sequence in ("<Return>", "<KP_Enter>"):
            tree.bind(sequence, self._on_enter)
        for sequence, move in (
            ("<Up>", -1),
            ("<Down>", 1),
            ("<Prior>", "page-up"),
            ("<Next>", "page-down"),
            ("<Home>", "home"),
            ("<End>", "end"),
        ):
            tree.bind(sequence, lambda _e, move=move: self._move_focus(move))
        self.timeline_page = page
        self._timeline_top = top
        self._timeline_left = left

    # --- Size and layout ------------------------------------------------------------

    def _on_scale(self) -> None:
        """Text size changed: refit columns and lists, keep the focused row in
        view, and leave focus, selection, preview, and pinned details as they were."""
        self.details_text.configure(highlightthickness=self.scale.ring_px, padx=self.scale.px(6),
                                    pady=self.scale.px(4))
        self.details_text.tag_configure("heading", spacing1=self.scale.px(6))
        if self._windows_events is not None:
            self._windows_events.resize()
            self._windows_evidence.layout()
        for tree in (self.runs_tree, self.items_tree, self.tree):
            self._fit_columns(tree)
        self._fit_lists()
        if self.active and self.nav.level == "timeline" and self.nav.row_focus in self.tree.get_children():
            self.tree.see(self.nav.row_focus)
        self._render_preview()

    def _fit_columns(self, tree: ttk.Treeview) -> None:
        body, bold = self.scale.body, self.scale.bold
        pad = self.scale.px(28)
        digit = body.measure("0")
        rows = tree.get_children()
        for name, heading, widest in self._columns[str(tree)]:
            width = bold.measure(heading) + pad
            for iid in rows:
                width = max(width, body.measure(str(tree.set(iid, name))) + pad)
            tree.column(name, width=min(width, widest * digit + pad))

    def _schedule_fit(self) -> None:
        if not getattr(self, "_fit_pending", False):
            self._fit_pending = True
            self.root.after_idle(self._fit_lists)

    def _fit_lists(self) -> None:
        """Size the run list and the timeline to the viewport, in whole rows.

        The height depends only on the window and the text size, never on the
        details pane, so the list keeps its geometry while details open, change,
        or close."""
        self._fit_pending = False
        if self.page is None:
            return
        try:
            viewport = self.page.viewport_height()
        except tk.TclError:
            return
        scale = self.scale
        row = max(1, scale.target_px)
        body = scale.body.metrics("linespace")
        bold = scale.bold.metrics("linespace")
        heading = bold + scale.px(16)
        chrome = 2 * self._pad() + scale.px(40)
        # Fixed allowances (back button and a two-line heading; a three-line
        # preview; a two-line hint), so wrapping text never resizes the list.
        timeline_reserve = (scale.target_px + 2 * bold + scale.px(6)) + (3 * body + scale.px(18)) + (
            2 * scale.small.metrics("linespace") + scale.px(4))
        runs_reserve = scale.heading.metrics("linespace") + scale.target_px + 2 * body + scale.px(24)
        for tree, reserve in ((self.tree, timeline_reserve), (self.runs_tree, runs_reserve)):
            rows = max(self.TREE_ROWS, int((viewport - chrome - reserve - heading) // row))
            if int(tree.cget("height")) != rows:
                tree.configure(height=rows)
        self.page.schedule()

    # --- Rendering ----------------------------------------------------------------

    def render(self) -> None:
        for page in (self.runs_page, self.run_page, self.timeline_page):
            page.grid_remove()
        level = self.nav.level
        if level == "runs":
            self._set_title(TITLE)
            self.runs_page.grid(row=0, column=0, sticky="nsew")
            self._render_runs()
        elif level == "run":
            self._set_title(f"{TITLE} - run {self.nav.run_id}")
            self.run_page.grid(row=0, column=0, sticky="nsew")
            self._render_run()
        else:
            self._set_title(f"{TITLE} - run {self.nav.run_id}")
            self.timeline_page.grid(row=0, column=0, sticky="nsew")
            self._render_timeline()
        self._fit_lists()

    def _render_runs(self) -> None:
        tree = self.runs_tree
        tree.delete(*tree.get_children())
        for summary in self.snapshot.runs:
            if summary.error is not None:
                values = (summary.run_id, summary.created_at, summary.origin_text, "", f"unreadable ({summary.error})", "")
            else:
                attempt = f"{summary.attempt_status} / {summary.attempt_reason or 'none'} / {summary.stage or 'none'}"
                values = (summary.run_id, summary.created_at, summary.origin_text, summary.case_id, attempt,
                          summary.decision_brief)
            tree.insert("", "end", iid=summary.run_id, values=values)
        self._fit_columns(tree)
        self.runs_status.configure(text="" if self.snapshot.runs else "This store has no saved runs.")
        if self.nav.run_focus in tree.get_children():
            self._focus_list(tree, self.nav.run_focus)

    def _render_run(self) -> None:
        timeline = self.nav.timeline
        decision = timeline.decision
        self.run_heading.configure(text=f"Run {timeline.run_id}")
        facts = timeline.facts
        if timeline.resume_from is not None and self.snapshot.resume_source(timeline.run_id) is None:
            facts += ("Source checkpoint unavailable.",)
        self.run_facts.configure(text="\n".join(facts))
        text = f"Saved decision: {decision.text}"
        if decision.based_on:
            text += f"\nBased on: {decision.based_on}"
        self.decision_label.configure(text=text)
        human = decision.source == "human" and decision.based_on is not None
        self.based_on_button.configure(state="normal" if human else "disabled")
        self.policy_button.configure(state="normal" if decision.source == "policy" else "disabled")
        if self._checkpoint_loader is not None:
            self._run_links.set_visible(
                self.from_checkpoint_button, self.snapshot.resume_source(timeline.run_id) is not None,
            )
            self._run_links.set_visible(self.working_checkpoint_button, timeline.managed_active is not None)
        tree = self.items_tree
        tree.delete(*tree.get_children())
        for item in timeline.items:
            item_rows = sum(1 for row in timeline.rows if row.item_id == item)
            run_rows = sum(1 for row in timeline.rows if row.item_id is None)
            tree.insert("", "end", iid=item, values=(item, f"{item_rows} item events and {run_rows} run events"))
        self._fit_columns(tree)
        if self.nav.item_focus in tree.get_children():
            self._focus_list(tree, self.nav.item_focus)

    def _render_timeline(self) -> None:
        timeline = self.nav.timeline
        key = (timeline.run_id, self.nav.item_focus, timeline.checkpoint)
        tree = self.tree
        if self._filled_timeline != key:
            tree.delete(*tree.get_children())
            for row in timeline.rows:
                tree.insert(
                    "",
                    "end",
                    iid=row.event_id,
                    values=(row.seq, row.time_text, row.scope, row.category, row.stage, row.actor, row.outcome,
                            row.event_id),
                )
            if self._windows_events is not None:
                self._windows_events.set_rows(timeline.rows)
            self._filled_timeline = key
            self._opened_marker = None
            self._fit_columns(tree)
        heading = f"Run {timeline.run_id} · item {self.nav.item_focus}"
        source = timeline.checkpoint
        if source is not None:
            row = timeline.row(source.event_id)
            heading += f"\nReplay checkpoint {row.seq} · {row.time_text}\nRecorded decision: {timeline.decision.text}"
        self.timeline_heading.configure(text=heading)
        self.back_button.configure(text="Back to full timeline (Alt+Left)" if source else "← Back to run (Alt+Left)")
        self._render_checkpoint_actions()
        if self.nav.row_focus in tree.get_children():
            self._focus_list(tree, self.nav.row_focus)
        self._render_details()
        self._render_preview()

    def _focus_list(self, tree: ttk.Treeview, iid: str) -> None:
        tree.focus(iid)
        tree.selection_set(iid)
        tree.see(iid)
        if tree is self.tree and self._windows_events is not None:
            self._windows_events.select(iid)
            self._windows_events.focus()
        else:
            tree.focus_set()

    def preview_text(self) -> str:
        return self.preview_var.get()

    def details_header_text(self) -> str:
        return str(self.details_header.cget("text"))

    def _render_checkpoint_actions(self) -> None:
        actions = self._checkpoint_actions
        if actions is None:
            return
        timeline = self.nav.timeline
        source = timeline.checkpoint
        actions.set_visible(self.replay_checkpoint_button, source is None)
        actions.set_visible(self.resume_checkpoint_button, source is not None and self._resume_launcher is not None)
        full = self.snapshot.timeline(timeline.run_id)
        rollback_available = (
            source in full.managed_checkpoints and self._rollback_preview is not None and self._rollback_launcher is not None
        )
        actions.set_visible(self.rollback_button, rollback_available)
        self.rollback_button.configure(state="normal" if self._resume_poll is None else "disabled")
        children = self.snapshot.resumed_attempts(source) if source is not None else ()
        if children != tuple(self._resumed_links):
            for button in self._resumed_links.values():
                actions.items.remove(button)
                button.destroy()
            self._resumed_links = {
                run_id: actions.add(self.scale.accessible_button(
                    actions, f"Resumed attempt {run_id}", lambda child=run_id: self.open_resumed_attempt(child),
                ))
                for run_id in children
            }
            actions.refresh()
        self.resume_checkpoint_button.configure(
            state="normal" if source is not None and timeline.resume_details and self._resume_poll is None else "disabled"
        )

    def _render_preview(self) -> None:
        if self._checkpoint_actions is not None and self.nav.level == "timeline":
            eligible = self.nav.timeline.checkpoint_for(self.nav.row_focus) is not None
            self.replay_checkpoint_button.configure(state="normal" if eligible else "disabled")
        if self.nav.level != "timeline" or self.nav.preview is None:
            self.preview_var.set("Preview: none")
            return
        self.preview_var.set(f"Preview: {self.nav.timeline.row(self.nav.preview).preview}")

    def _render_details(self) -> None:
        for _, button in self.link_buttons:
            button.destroy()
        self.link_buttons = []
        self.links_frame.items = [item for item in self.links_frame.items if item.winfo_exists()]
        text = self.details_text
        text.configure(state="normal")
        text.delete("1.0", "end")
        event_id = self.nav.shown_details
        if event_id is None:
            self.details_header.configure(text="No details open. Click a row, or focus it and press Enter.")
            self.command_label.configure(text="")
            self.close_button.configure(state="disabled")
            self.details_back_button.configure(state="disabled")
        else:
            details = self.nav.timeline.details_for(event_id)
            self.details_header.configure(text="\n".join(details.header))
            for section in details.sections:
                heading = section.heading + ("  (private evidence)" if section.private else "")
                text.insert("end", heading + "\n", ("heading",))
                for line in section.lines:
                    text.insert("end", f"  {line}\n")
            self.command_label.configure(text=f"Open this row: {details.command}")
            for link in details.links:
                suffix = "" if link.in_run else " (not in this run)"
                button = self.scale.accessible_button(
                    self.links_frame,
                    f"{link.label}: {link.event_id[:8]}{suffix}",
                    lambda target=link.event_id: self.follow(target),
                )
                button.configure(state="normal" if link.in_run else "disabled")
                self.links_frame.add(button)
                self.link_buttons.append((link, button))
            self.close_button.configure(state="normal")
            self.details_back_button.configure(state="normal" if len(self.nav.details_chain) > 1 else "disabled")
        self.links_frame.refresh()
        text.configure(state="disabled")
        text.yview_moveto(0.0)
        if self._windows_evidence is not None:
            self._windows_evidence.set_text(text.get("1.0", "end-1c"))
        self._mark_opened()
        if self.page is not None:
            self.page.schedule()

    def _mark_opened(self) -> None:
        shown = self.nav.shown_details if self.nav.level == "timeline" else None
        if shown == self._opened_marker:
            return
        timeline = self.nav.timeline
        for event_id in (self._opened_marker, shown):
            if event_id is None or not self.tree.exists(event_id):
                continue
            row = timeline.row(event_id)
            opened = event_id == shown
            self.tree.set(event_id, "seq", f"▶ {row.seq}" if opened else str(row.seq))
            self.tree.item(event_id, tags=("opened",) if opened else ())
        self._opened_marker = shown

    # --- Actions ----------------------------------------------------------------------

    def _report(self, exc: ChecklistReviewError) -> None:
        self.runs_status.configure(text=f"Cannot open: {exc.reason_code}")

    def _on_run_selected(self, _event: Any = None) -> None:
        selected = self.runs_tree.selection()
        if selected:
            self.nav.focus_run(selected[0])

    def _open_focused_run(self) -> None:
        run_id = self.runs_tree.focus()
        if not run_id:
            return
        try:
            self.nav.open_run(run_id)
        except ChecklistReviewError as exc:
            self._report(exc)
            return
        self.render()

    def _on_item_selected(self, _event: Any = None) -> None:
        selected = self.items_tree.selection()
        if selected:
            self.nav.focus_item(selected[0])

    def _open_focused_item(self) -> None:
        item = self.items_tree.focus()
        if item:
            self.nav.open_item(item)
            self.render()

    def open_based_on(self) -> None:
        target = self.nav.timeline.decision.based_on
        if target is not None:
            self._open_from_run(target)

    def open_policy_result(self) -> None:
        decision = self.nav.timeline.decision
        if decision.source == "policy" and decision.event_id:
            self._open_from_run(decision.event_id)

    def _open_from_run(self, event_id: str) -> None:
        self.nav.open_target(event_id)
        self.render()
        self.open_details(event_id)

    def replay_checkpoint(self) -> None:
        source = self.nav.timeline.checkpoint_for(self.nav.row_focus)
        if source is not None:
            self._open_checkpoint(source)

    def open_working_checkpoint(self) -> None:
        source = self.nav.timeline.managed_active
        if source is not None:
            self._open_checkpoint(source)

    def open_resume_source(self) -> None:
        source = self.snapshot.resume_source(self.nav.timeline.run_id)
        if source is not None:
            self._open_checkpoint(source)

    def _open_checkpoint(self, source: CheckpointRef) -> None:
        if self._checkpoint_loader is None:
            return
        try:
            replay = self._checkpoint_loader(source)
            navigator = Navigator(self.snapshot)
            navigator.open_checkpoint(replay)
        except ChecklistReviewError as exc:
            messagebox.showerror("Replay checkpoint", f"Cannot open checkpoint ({callback_code(exc)}).", parent=self.root)
            return

        previous = self.nav
        anchor = None
        if previous.level == "timeline" and previous.run_id == source.run_id and previous.timeline.checkpoint is None:
            native_scroll = self._windows_events.scroll_anchor() if self._windows_events is not None else None
            page_scroll = self.page.canvas.yview()[0] if self.page is not None else 0.0
            anchor = (previous, self.tree.yview()[0], native_scroll, self._windows_anchor, page_scroll)
        self.show(self.snapshot, navigator)
        self._replay_return = anchor

    def open_resumed_attempt(self, run_id: str) -> None:
        self.show(self.snapshot, Navigator.enter(self.snapshot, run_id=run_id))

    def _back_to_full_timeline(self) -> None:
        saved = self._replay_return
        if saved is None:
            navigator = Navigator.enter(
                self.snapshot, run_id=self.nav.run_id, item_id=self.nav.item_focus,
                event_id=self.nav.timeline.checkpoint.event_id,
            )
            self.show(self.snapshot, navigator)
            return
        navigator, scroll, native_scroll, details_anchor, page_scroll = saved
        self.show(self.snapshot, navigator)
        self._windows_anchor = details_anchor

        def restore_position():
            if self.nav is not navigator or not self.active:
                return
            self.tree.yview_moveto(scroll)
            if self._windows_events is not None and native_scroll is not None:
                self._windows_events.restore_scroll(native_scroll)
            if self.page is not None:
                self.page.canvas.yview_moveto(page_scroll)

        self.root.after_idle(restore_position)

    def _show_resume_status(self, message: str) -> None:
        self.resume_status.configure(text=message)
        self.resume_status.grid()

    def resume_checkpoint(self) -> None:
        timeline = self.nav.timeline
        source = timeline.checkpoint
        if self._resume_launcher is None or source is None or not timeline.resume_details:
            return
        if self._confirming_resume or self._resume_poll is not None:
            return
        details = "\n".join(
            (f"Run {source.run_id}", f"Checkpoint {source.event_id}", *timeline.resume_details)
        )
        self._confirming_resume = True
        try:
            confirmed = messagebox.askyesno(
                "Resume from checkpoint",
                "Start a new attempt from the beginning with the saved inputs?\n\n"
                f"{details}\n\n"
                "Confirm that Ollama is local and cloud-disabled and that the pinned model is installed.",
                parent=self.root, default="no",
            )
        finally:
            self._confirming_resume = False
        if not confirmed:
            return
        try:
            self._resume_poll = self._resume_launcher(source)
        except OSError:
            self._show_resume_status("Could not start Resume.")
            return
        self._worker_action = "resume"
        self._show_resume_status("Running the linked attempt.")
        self._render_checkpoint_actions()
        self._resume_timer = self.root.after(150, self._check_resume)

    def rollback_checkpoint(self) -> None:
        source = self.nav.timeline.checkpoint
        if source is None or self._rollback_preview is None or self._rollback_launcher is None:
            return
        if self._confirming_resume or self._resume_poll is not None:
            return
        self._confirming_resume = True
        try:
            details, token = self._rollback_preview(source)
            if token is None:
                messagebox.showwarning("Rollback unavailable", details, parent=self.root)
                return
            confirmed = messagebox.askyesno(
                "Restore checkpoint",
                f"{details}\n\nRestore these files and the working review?",
                parent=self.root, default="no",
            )
            if not confirmed:
                return
            try:
                self._resume_poll = self._rollback_launcher(source, token)
            except OSError:
                self._show_resume_status("Could not start rollback.")
                return
            self._worker_action = "rollback"
            self._show_resume_status("Restoring the managed files.")
            self._render_checkpoint_actions()
            self._resume_timer = self.root.after(150, self._check_resume)
        finally:
            self._confirming_resume = False
            if self._resume_poll is None and self.nav.timeline.checkpoint == source:
                self.rollback_button.focus_force()

    def _check_resume(self) -> None:
        self._resume_timer = None
        if self._resume_poll is None:
            return
        code = self._resume_poll()
        if code is None:
            self._resume_timer = self.root.after(150, self._check_resume)
            return
        self._resume_poll = None
        if self._worker_action == "rollback":
            if code == 0:
                message = "Rollback finished. Reopen the timeline to inspect the working review."
            else:
                message = "Rollback stopped. Reopen the timeline to inspect the file records and recovery preview."
        elif code == 0:
            message = "Linked attempt finished. Reopen the timeline to inspect it."
        elif code == 3:
            message = "Linked attempt stopped or failed. Reopen the timeline for its saved status."
        else:
            message = "Resume could not complete. Reopen the timeline to inspect any saved attempt."
        self._show_resume_status(message)
        if self.nav.level == "timeline":
            self._render_checkpoint_actions()

    def _stop_resume_poll(self, event: Any) -> None:
        if event.widget is self.root and self._resume_timer is not None:
            self.root.after_cancel(self._resume_timer)
            self._resume_timer = None

    def go_back(self) -> None:
        if self.nav.level == "timeline" and self.nav.timeline.checkpoint is not None:
            self._back_to_full_timeline()
            return
        if self.nav.level == "runs":
            return
        if self._windows_events is not None and self.nav.level == "timeline":
            self.root.focus_force()
        self.nav.back()
        self.render()

    def open_details(self, event_id: str) -> None:
        if not event_id:
            return
        if self._windows_events is not None:
            self._windows_anchor = self._windows_events.scroll_anchor()
        fraction = self.tree.yview()[0]
        self._show_row(event_id)
        self.nav.open_details(event_id, fraction)
        self._render_details()
        self._render_preview()

    def follow(self, event_id: str) -> None:
        self.nav.follow(event_id)
        self._show_row(event_id)
        self._render_details()
        self._render_preview()
        if self._windows_evidence is not None:
            self._windows_evidence.focus()
        else:
            self.details_text.focus_set()

    def details_back(self) -> None:
        shown = self.nav.details_back()
        if shown is not None:
            self._show_row(shown)
            self._render_details()
            self._render_preview()
            if self._windows_events is not None:
                self._windows_events.focus()
            else:
                self.details_text.focus_set()

    def close_details(self) -> None:
        anchor = self.nav.close_details()
        if anchor is None:
            return
        event_id, fraction = anchor
        self._render_details()
        self._show_row(event_id)
        if self._windows_events is not None:
            self._windows_events.focus()
        else:
            self.tree.focus_set()
        self.tree.update_idletasks()
        self.tree.yview_moveto(fraction)
        if self._windows_events is not None and self._windows_anchor is not None:
            self._windows_events.restore_scroll(self._windows_anchor)
            self._windows_anchor = None
        self._render_preview()

    def _show_row(self, event_id: str) -> None:
        self.tree.focus(event_id)
        self.tree.selection_set(event_id)
        self.tree.see(event_id)
        if self._windows_events is not None:
            self._windows_events.select(event_id)

    def _on_native_selection(self, event_id: str) -> None:
        self._show_row(event_id)
        self.nav.focus_row(event_id)
        self._render_preview()

    def _on_native_preview(self, event_id: str | None) -> None:
        if event_id is None:
            self.nav.leave_list()
        else:
            self.nav.hover(event_id)
        self._render_preview()

    # --- Input bindings -----------------------------------------------------------------

    def _on_escape(self, _event: Any = None) -> Optional[str]:
        if self.active and self.nav.level == "timeline" and self.nav.shown_details is not None:
            self.close_details()
            return "break"
        return None

    def _on_back(self, _event: Any = None) -> Optional[str]:
        if not self.active:
            return None
        self.go_back()
        return "break"

    def _on_motion(self, event: Any) -> None:
        point = (int(event.x_root), int(event.y_root))
        if point == self._pointer:
            # The pointer did not move. Scrolling, a resize, or a size change
            # moved a row under it; the keyboard keeps the preview.
            return
        self._pointer = point
        row = self.tree.identify_row(event.y)
        if row:
            if row != self.nav.preview:
                self.nav.hover(row)
                self._render_preview()
        elif self.nav.preview != self.nav.row_focus:
            self.nav.leave_list()
            self._render_preview()

    def _on_leave(self, _event: Any = None) -> None:
        self.nav.leave_list()
        self._render_preview()

    def _on_release(self, event: Any) -> Optional[str]:
        if self.tree.identify_region(event.x, event.y) not in ("cell", "tree"):
            return None
        row = self.tree.identify_row(event.y)
        if row:
            self.open_details(row)
        return None

    def _on_tree_focus(self, _event: Any = None) -> None:
        if self.nav.level != "timeline":
            return
        current = self.tree.focus()
        if not current and self.nav.row_focus:
            current = self.nav.row_focus
            self.tree.focus(current)
            self.tree.selection_set(current)
        if current:
            self.nav.focus_row(current)
            self._render_preview()

    def _on_enter(self, _event: Any = None) -> str:
        current = self.tree.focus()
        if current:
            self.open_details(current)
        return "break"

    def _move_focus(self, move: Any) -> str:
        rows = self.tree.get_children()
        if not rows:
            return "break"
        current = self.tree.focus() or self.nav.row_focus
        index = rows.index(current) if current in rows else 0
        first, last = self.tree.yview()
        page = max(1, round((last - first) * len(rows)) - 1)
        if move == "home":
            index = 0
        elif move == "end":
            index = len(rows) - 1
        elif move == "page-up":
            index -= page
        elif move == "page-down":
            index += page
        else:
            index += move
        target = rows[max(0, min(len(rows) - 1, index))]
        self._show_row(target)
        self.nav.focus_row(target)
        self._render_preview()
        return "break"
