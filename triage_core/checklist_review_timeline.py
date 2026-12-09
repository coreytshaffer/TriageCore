"""Read-only action timeline for saved checklist-review runs (CR-139).

This is the Tk-free view model behind ``tc checklist-review timeline``. It
opens one review store with ``ReviewStore.open_readonly()``, reads every run
once, and closes the store before anything is displayed, so the viewer shows
the store as it was when opened. It builds run summaries, every saved event of
a run as an ordered row, per-event details with evidence resolved against the
recorded case, links between events, and the navigation state for focus,
preview, details, scroll restoration, and Back.

Nothing here writes to the store, constructs a model client, or opens a
network connection. Rows, summaries, and ``render_list`` carry metadata only.
Case text, model text, and notes appear only in ``Details`` sections marked
private, which the window shows in its details pane.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

from triage_core import checklist_review as cr
from triage_core.checklist_review import ChecklistReviewError
from triage_core.checklist_review_cli import (
    COMMAND,
    STORE_PLACEHOLDER,
    _artifact_status,
    _load_case,
    _overall_text,
)
from triage_core.checklist_review_store import (
    CheckpointRef, Event, ReviewStore, RunInfo, RunView, StoreError, is_checkpoint,
)

ERROR_CODES = (
    "store_missing",
    "store_unreadable",
    "store_schema_unsupported",
    "run_unknown",
    "item_unknown",
    "timeline_event_unknown",
    "checkpoint_unknown",
    "checkpoint_ineligible",
    "timeline_display_unavailable",
)
PIPELINE = (
    ("attempt", "Attempt start"),
    ("rule", "Rule result"),
    ("preflight", "Model preflight"),
    ("request", "Model request"),
    ("model", "Model result"),
    ("policy", "Policy result"),
)
NONE_OBSERVED = "none observed"
RUN_SCOPE = "Run"
ITEM_SCOPE = "Item"
RUNNER = "TriageCore runner"
HUMAN_ACTOR = "Human reviewer"


# --- Value formatting ---------------------------------------------------------


def _text(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return f"{value:g}"
    if isinstance(value, (list, tuple)):
        return " ".join(_text(entry) for entry in value) if value else "none"
    if isinstance(value, Mapping):
        return ", ".join(f"{key} {_text(entry)}" for key, entry in value.items()) if value else "none"
    return str(value)


def _field(record: Mapping[str, Any], key: str) -> str:
    """A record value as text; a missing key reads ``unknown``."""
    if not isinstance(record, Mapping) or key not in record:
        return "unknown"
    return _text(record[key])


def _nested(record: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = record.get(key) if isinstance(record, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _origin_base(origin: Any) -> str:
    if origin == "recorded":
        return "recorded (replayed)"
    return _text(origin) if origin is not None else "unknown"


def _origin_text(record: Mapping[str, Any]) -> str:
    text = _origin_base(record.get("origin"))
    if record.get("origin_label"):
        text += f": {record['origin_label']}"
    if record.get("refers_to"):
        text += f" (refers to {record['refers_to']})"
    return text


def checkpoint_command(source: CheckpointRef) -> str:
    return f"{open_command(source.run_id)} --checkpoint {source.event_id}"


def open_command(run_id: str, item_id: Optional[str] = None, event_id: Optional[str] = None) -> str:
    command = f"{COMMAND} --store {STORE_PLACEHOLDER} timeline --run {run_id}"
    if item_id is not None:
        command += f" --item {item_id}"
        if event_id is not None:
            command += f" --event {event_id}"
    return command


# --- Data shapes ----------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    label: str
    event_id: str
    in_run: bool


@dataclass(frozen=True)
class Row:
    """One saved event as a timeline row. Metadata only."""

    seq: int
    event_id: str
    recorded_at: str
    item_id: Optional[str]
    step: str
    kind: str
    status: str
    reason_code: Optional[str]
    target_event_id: Optional[str]
    supersedes_event_id: Optional[str]
    scope: str
    category: str
    stage: str
    actor: str
    outcome: str
    advisory: bool
    links: tuple[Link, ...]

    @property
    def short_id(self) -> str:
        return self.event_id[:8]

    @property
    def time_text(self) -> str:
        return self.recorded_at[:19].replace("T", " ") + "Z" if len(self.recorded_at) >= 19 else self.recorded_at

    @property
    def preview(self) -> str:
        return f"{self.stage} · {self.actor} · {self.outcome} · {self.short_id}"

    def key(self) -> tuple:
        return (
            self.seq,
            self.event_id,
            self.step,
            self.kind,
            self.status,
            self.target_event_id,
            self.supersedes_event_id,
        )


@dataclass(frozen=True)
class Section:
    heading: str
    lines: tuple[str, ...]
    private: bool = False


@dataclass(frozen=True)
class Details:
    """What the details pane shows for one event."""

    row: Row
    run_id: str
    command: str
    header: tuple[str, ...]
    sections: tuple[Section, ...]
    links: tuple[Link, ...]
    gaps: Mapping[str, str]

    def text(self) -> str:
        parts = list(self.header)
        parts.append(f"Open this row: {self.command}")
        for section in self.sections:
            parts.append(section.heading)
            parts.extend(f"  {line}" for line in section.lines)
        if self.links:
            parts.append("Links")
            parts.extend(
                f"  {link.label}: {link.event_id}" + ("" if link.in_run else " (not in this run)")
                for link in self.links
            )
        return "\n".join(parts)


@dataclass(frozen=True)
class Decision:
    """The saved decision from ``project_run().overall``."""

    source: str
    text: str
    finding: Optional[str]
    event_id: Optional[str]
    item_id: Optional[str]
    based_on: Optional[str]


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    created_at: str
    origin_text: str
    case_id: str
    case_status: str
    attempt_status: str
    attempt_reason: Optional[str]
    stage: Optional[str]
    decision_brief: str
    error: Optional[str] = None

    def line(self) -> str:
        if self.error is not None:
            return f"Run {self.run_id}  created {self.created_at}  unreadable ({self.error})"
        return (
            f"Run {self.run_id}  created {self.created_at}  origin {self.origin_text}  case {self.case_id}"
            f"  attempt {self.attempt_status}  reason {self.attempt_reason or 'none'}  stage {self.stage or 'none'}"
            f"  decision {self.decision_brief}"
        )


class RunTimeline:
    """One run as it was when the store was opened."""

    def __init__(
        self,
        summary: RunSummary,
        decision: Decision,
        items: tuple[str, ...],
        rows: tuple[Row, ...],
        details: Mapping[str, Details],
        facts: tuple[str, ...],
        *,
        checkpoint: Optional[CheckpointRef] = None,
        resume_from: Optional[CheckpointRef] = None,
        resume_details: tuple[str, ...] = (),
        managed_active: Optional[CheckpointRef] = None,
        managed_pending: Optional[CheckpointRef] = None,
        managed_checkpoints: tuple[CheckpointRef, ...] = (),
    ) -> None:
        self.run_id = summary.run_id
        self.summary = summary
        self.decision = decision
        self.items = items
        self.rows = rows
        self.facts = facts
        self.checkpoint = checkpoint
        self.resume_from = resume_from
        self.resume_details = resume_details
        self.managed_active = managed_active
        self.managed_pending = managed_pending
        self.managed_checkpoints = managed_checkpoints
        self._details = dict(details)
        self._index = {row.event_id: position for position, row in enumerate(rows)}

    def row(self, event_id: Optional[str]) -> Row:
        if event_id not in self._index:
            raise ChecklistReviewError("timeline_event_unknown")
        return self.rows[self._index[event_id]]

    def index(self, event_id: str) -> int:
        self.row(event_id)
        return self._index[event_id]

    def details_for(self, event_id: str) -> Details:
        self.row(event_id)
        return self._details[event_id]

    def checkpoint_for(self, event_id: Optional[str]) -> Optional[CheckpointRef]:
        if event_id in self._index:
            row = self.row(event_id)
            if is_checkpoint(row.step, row.kind):
                return CheckpointRef(self.run_id, row.event_id)
        return None

    def default_focus(self, item_id: Optional[str]) -> Optional[str]:
        """The effective human event, else the policy result, else the last
        event before the attempt ended."""
        humans = [row for row in self.rows if (row.step, row.kind) == ("human", "assessment") and row.item_id == item_id]
        superseded = {row.supersedes_event_id for row in humans if row.supersedes_event_id}
        effective = next((row for row in reversed(humans) if row.event_id not in superseded), None)
        if effective is not None:
            return effective.event_id
        policies = [row for row in self.rows if (row.step, row.kind) == ("policy", "result") and row.item_id == item_id]
        if policies:
            return policies[-1].event_id
        finished = [position for position, row in enumerate(self.rows) if (row.step, row.kind) == ("attempt", "finished")]
        if finished and finished[-1] > 0:
            return self.rows[finished[-1] - 1].event_id
        return self.rows[-1].event_id if self.rows else None


class StoreSnapshot:
    """Every run of one store, read once."""

    def __init__(self, runs: Sequence[RunSummary], timelines: Mapping[str, RunTimeline]) -> None:
        self.runs = tuple(runs)
        self._timelines = dict(timelines)
        self._errors = {summary.run_id: summary.error for summary in self.runs if summary.error is not None}

    def timeline(self, run_id: Optional[str]) -> RunTimeline:
        if run_id in self._timelines:
            return self._timelines[run_id]
        if run_id in self._errors:
            raise ChecklistReviewError(self._errors[run_id])
        raise ChecklistReviewError("run_unknown")

    def resume_source(self, run_id: str) -> Optional[CheckpointRef]:
        child = self.timeline(run_id)
        source = child.resume_from
        if source is None or source.run_id == run_id:
            return None
        parent = self._timelines.get(source.run_id)
        return source if parent is not None and parent.checkpoint_for(source.event_id) == source else None

    def resumed_attempts(self, source: CheckpointRef) -> tuple[str, ...]:
        return tuple(run_id for run_id in self._timelines if self.resume_source(run_id) == source)


# --- Loading ------------------------------------------------------------------------


def load_snapshot(root: Any) -> StoreSnapshot:
    """Open the store read-only, read every run, and close it again."""
    with ReviewStore.open_readonly(root) as store:
        try:
            runs = store.list_runs()
        except sqlite3.Error:
            raise ChecklistReviewError("store_unreadable") from None
        summaries = []
        timelines = {}
        for info in runs:
            try:
                timeline = _build_timeline(store, info)
            except ChecklistReviewError as exc:
                summaries.append(_unreadable(info, _approved_code(exc.reason_code)))
                continue
            except (sqlite3.Error, KeyError, TypeError, ValueError, AttributeError):
                summaries.append(_unreadable(info, "store_unreadable"))
                continue
            summaries.append(timeline.summary)
            timelines[info.run_id] = timeline
    return StoreSnapshot(summaries, timelines)


def load_checkpoint(root: Any, source: CheckpointRef) -> RunTimeline:
    with ReviewStore.open_readonly(root) as store:
        try:
            return _build_timeline(store, store.get_run(source.run_id), checkpoint_id=source.event_id)
        except (sqlite3.Error, KeyError, TypeError, ValueError, AttributeError):
            raise ChecklistReviewError("store_unreadable") from None


def _approved_code(code: str) -> str:
    """Report an internal store code, such as ``run_incomplete`` for a run
    whose first event is not its attempt start, as ``store_unreadable``."""
    return code if code in ERROR_CODES else "store_unreadable"


def _unreadable(info: RunInfo, code: str) -> RunSummary:
    return RunSummary(
        run_id=info.run_id,
        created_at=info.created_at,
        origin_text=_origin_base(info.origin),
        case_id="unknown",
        case_status="unknown",
        attempt_status="unknown",
        attempt_reason=None,
        stage=None,
        decision_brief="unknown",
        error=code,
    )


@dataclass(frozen=True)
class _Context:
    store: ReviewStore
    view: RunView
    case: Optional[cr.ReviewCase]
    resume_from: Optional[CheckpointRef]
    case_status: str
    outline: Optional[cr.EvidenceOutline]
    model_tag: str
    primary_item: str
    event_ids: frozenset
    superseded: frozenset
    superseded_by: Mapping[str, tuple[str, ...]]


def _tolerant_projection(store: ReviewStore, run_id: str, checkpoint_id: Optional[str] = None) -> RunView:
    """``ReviewStore.project_run()`` with absent or malformed record keys read
    as ``unknown`` instead of raising, so an incomplete saved record still
    opens. On intact records it returns the same ``RunView``."""
    run = store.get_run(run_id)
    events = tuple(store.list_events(run_id, checkpoint_id=checkpoint_id))
    if not events or (events[0].step, events[0].kind) != ("attempt", "started"):
        raise StoreError("run_incomplete")

    def last(step: str, kind: str) -> Optional[Event]:
        matches = [event for event in events if (event.step, event.kind) == (step, kind)]
        return matches[-1] if matches else None

    def value(event: Event, key: str) -> Any:
        return event.record.get(key, "unknown") if isinstance(event.record, Mapping) else "unknown"

    finished = last("attempt", "finished")
    human = tuple(event for event in events if event.step == "human")
    superseded = {event.supersedes_event_id for event in human if event.supersedes_event_id}
    effective = next((event for event in reversed(human) if event.event_id not in superseded), None)
    policy = last("policy", "result")
    finished_record = finished.record if finished is not None and isinstance(finished.record, Mapping) else {}
    status = finished.status if finished else "incomplete"
    reason = finished.reason_code if finished else None
    stage = finished_record.get("stage") if finished else None
    history = finished_record.get("stages_reached", ())
    stages = (tuple(history) if isinstance(history, (list, tuple)) else ()) if finished else ("attempt",)

    if effective is not None:
        overall: dict[str, Any] = {
            "source": "human",
            "finding": value(effective, "finding"),
            "event_id": effective.event_id,
            "disposition": value(effective, "disposition"),
            "revision_of": value(effective, "revision_of"),
            "label_assessment": value(effective, "label_assessment"),
            "evidence_assessment": value(effective, "evidence_assessment"),
        }
    elif policy is not None:
        overall = {
            "source": "policy",
            "finding": value(policy, "finding"),
            "event_id": policy.event_id,
            "agreement": value(policy, "agreement"),
            "evidence_status": value(policy, "evidence_status"),
            "review_available": True,
        }
    else:
        overall = {"source": "attempt", "finding": None, "status": status, "reason_code": reason, "stage": stage}
    return RunView(
        run=run,
        events=events,
        started=events[0],
        finished=finished,
        attempt_status=status,
        attempt_reason=reason,
        stage=stage,
        stages=stages,
        rule=last("rule", "result"),
        preflight=last("model", "preflight"),
        request=last("model", "request"),
        model=last("model", "result"),
        policy=policy,
        human=human,
        effective_human=effective,
        overall=overall,
    )


def _stage_history(view: RunView) -> Optional[list]:
    """The saved ``stages_reached`` list, or ``None`` when no attempt end was
    saved (an interrupted run) or the attempt end has no stage history."""
    if view.finished is None:
        return None
    history = view.finished.record.get("stages_reached") if isinstance(view.finished.record, Mapping) else None
    return history if isinstance(history, list) else None


_MANAGED_STAGES = {
    "managed_registered": "Workspace registration",
    "managed_intent": "File operation intent",
    "managed_retry": "File recovery confirmed",
    "managed_reconciled": "Interrupted file state reconciled",
    "managed_slot_intent": "File effect started",
    "managed_slot_created": "File identity recorded",
    "managed_slot_done": "File state observed",
    "managed_result": "File operation result",
    "managed_conflict": "File operation refused",
}


def _managed_state(view: RunView) -> tuple:
    active = None
    checkpoints = []
    pending = {}
    for event in view.events:
        if event.step != "attempt" or event.record.get("version") != 1:
            continue
        operation = event.record.get("operation")
        target = event.target_event_id
        if not isinstance(operation, str) or not isinstance(target, str):
            continue
        checkpoint = CheckpointRef(view.run.run_id, target)
        if event.kind == "managed_intent":
            pending[operation] = checkpoint
        elif event.kind == "managed_result" and event.status == "completed" and operation in pending:
            pending.pop(operation)
            active = checkpoint
            if event.record.get("action") == "output" and checkpoint not in checkpoints:
                checkpoints.append(checkpoint)
    return active, next(iter(pending.values()), None), tuple(checkpoints)


def _build_timeline(store: ReviewStore, info: RunInfo, *, checkpoint_id: Optional[str] = None) -> RunTimeline:
    try:
        view = store.project_run(info.run_id, checkpoint_id=checkpoint_id)
    except (KeyError, TypeError):
        view = _tolerant_projection(store, info.run_id, checkpoint_id)
    definition = None
    try:
        definition = store.load_definition(view.run.definition_ref)
    except StoreError:
        definition = None
    profile = _nested(definition.record, "model_profile") if definition is not None else {}
    model_tag = profile.get("tag")
    if not model_tag and view.preflight is not None:
        model_tag = view.preflight.record.get("expected_tag")
    case, case_status = _load_case(store, view)
    outline = cr.evidence_outline(case) if case is not None else None

    items: list[str] = []
    definition_item = definition.record.get("item_id") if definition is not None else None
    for item in [definition_item, *(event.item_id for event in view.events)]:
        if isinstance(item, str) and item not in items:
            items.append(item)

    humans = [event for event in view.events if event.step == "human"]
    superseded_by: dict[str, list[str]] = {}
    for event in humans:
        if event.supersedes_event_id:
            superseded_by.setdefault(event.supersedes_event_id, []).append(event.event_id)
    started = view.started.record
    source = CheckpointRef.from_record(started.get("resume_from"))
    context = _Context(
        store=store,
        view=view,
        case=case,
        resume_from=source,
        case_status=case_status,
        outline=outline,
        model_tag=str(model_tag) if model_tag else "unknown",
        primary_item=items[0] if items else cr.ITEM_ID,
        event_ids=frozenset(event.event_id for event in view.events),
        superseded=frozenset(superseded_by),
        superseded_by={key: tuple(value) for key, value in superseded_by.items()},
    )

    rows = []
    details = {}
    for event in view.events:
        row = _row(event, context)
        rows.append(row)
        details[event.event_id] = _details(event, row, context)

    decision = _decision(view)
    case_id = (view.rule.record.get("case_id") if view.rule else None) or (case.case_id if case else None) or "unknown"
    summary = RunSummary(
        run_id=view.run.run_id,
        created_at=view.run.created_at,
        origin_text=_origin_text(view.started.record),
        case_id=str(case_id),
        case_status=case_status,
        attempt_status=view.attempt_status,
        attempt_reason=view.attempt_reason,
        stage=view.stage,
        decision_brief=f"{decision.source} {decision.finding}" if decision.finding else "none",
    )
    history = _stage_history(view)
    facts = (
        f"Created: {view.run.created_at}",
        f"Origin: {summary.origin_text}",
        f"Definition: {view.run.definition_ref}  digest {view.run.definition_digest}",
        f"Model: {context.model_tag}  expected digest {_text(profile.get('expected_digest')) if profile else 'unknown'}",
        f"Runtime confirmation: {_field(started, 'runtime_confirmation')}",
        f"Case: {summary.case_id}  sha256 {_field(_nested(started, 'case'), 'sha256')}  [{case_status}]",
        (
            "Attempt: no completion recorded through this checkpoint"
            if checkpoint_id is not None and view.finished is None
            else f"Attempt: {view.attempt_status}  reason {view.attempt_reason or 'none'}  stage {view.stage or 'none'}"
        ),
        f"Stages reached: {_text(history) if history is not None else 'unknown'}",
    )
    if "resume_from" in started:
        if source is None:
            facts += ("Resumed from checkpoint: unavailable",)
        else:
            facts += (f"Fresh attempt from checkpoint {source.event_id} of run {source.run_id}",)
    resume_details = ()
    if case_status == "verified" and definition is not None and model_tag:
        settings = _nested(profile, "request_settings")
        resume_details = (
            f"Workflow {definition.ref} ({definition.digest})",
            f"Case {summary.case_id} ({_field(_nested(started, 'case'), 'sha256')})",
            f"Local model {model_tag} ({_field(profile, 'expected_digest')})",
            f"Settings {_text(settings)}",
        )
    active, pending, managed_checkpoints = _managed_state(view)
    if active is not None:
        facts += (f"Working review checkpoint: {active.event_id}",)
    if pending is not None:
        facts += (f"Managed files need reconciliation at checkpoint {pending.event_id}.",)
    checkpoint = CheckpointRef(info.run_id, checkpoint_id) if checkpoint_id is not None else None
    return RunTimeline(
        summary, decision, tuple(items), tuple(rows), details, facts,
        checkpoint=checkpoint, resume_from=source, resume_details=resume_details,
        managed_active=active, managed_pending=pending, managed_checkpoints=managed_checkpoints,
    )


def _decision(view: RunView) -> Decision:
    overall = view.overall
    text = _overall_text(view)
    source = overall.get("source", "attempt")
    if source == "human":
        target = view.effective_human.target_event_id if view.effective_human else None
        item = view.effective_human.item_id if view.effective_human else None
        return Decision("human", text, overall.get("finding"), overall.get("event_id"), item, target)
    if source == "policy":
        item = view.policy.item_id if view.policy else None
        return Decision("policy", text + "; review available", overall.get("finding"), overall.get("event_id"), item, None)
    # Same wording as ``_overall_text``, but an interrupted run has no saved
    # reason or stage, which reads ``none`` rather than Python's ``None``.
    text = (
        f"none (attempt {overall.get('status') or 'unknown'}, reason {overall.get('reason_code') or 'none'},"
        f" stage {overall.get('stage') or 'none'})"
    )
    return Decision("attempt", text, None, None, None, None)


# --- Rows -----------------------------------------------------------------------------


def _links(event: Event, context: _Context) -> tuple[Link, ...]:
    pairs: list[tuple[str, str]] = []
    if event.step == "human":
        if event.target_event_id:
            pairs.append(("Based on", event.target_event_id))
        if event.supersedes_event_id:
            pairs.append(("Supersedes", event.supersedes_event_id))
        pairs.extend(("Superseded by", later) for later in context.superseded_by.get(event.event_id, ()))
    elif (event.step, event.kind) == ("policy", "result"):
        for label, key in (("Rule result", "rule_event_id"), ("Model result", "model_event_id")):
            value = event.record.get(key)
            if isinstance(value, str):
                pairs.append((label, value))
    elif event.step == "attempt" and event.kind in _MANAGED_STAGES and event.target_event_id:
        pairs.append(("Source checkpoint", event.target_event_id))
    return tuple(Link(label, event_id, event_id in context.event_ids) for label, event_id in pairs)


def _row(event: Event, context: _Context) -> Row:
    record = event.record
    scope = ITEM_SCOPE if event.item_id is not None else RUN_SCOPE
    advisory = False
    pair = (event.step, event.kind)
    if pair == ("attempt", "started"):
        category, stage, actor = "Run step", "Attempt start", RUNNER
        outcome = (
            f"{event.status}; origin {_origin_base(record.get('origin'))};"
            f" runtime confirmation {_field(record, 'runtime_confirmation')}"
        )
    elif pair == ("rule", "result"):
        category, stage, actor, advisory = "Component result (advisory)", "Rule result", f"Rule {record.get('rule_id') or cr.RULE_ID}", True
        outcome = f"{_field(record, 'finding')}; {_field(record, 'reason_code')}; cites {_field(record, 'cited_labels')}"
    elif pair == ("model", "preflight"):
        category, stage = "Run step", "Model preflight"
        actor = f"Model runtime ({_field(record, 'identity_source')})"
        outcome = event.status if not event.reason_code else f"{event.status}; reason {event.reason_code}"
    elif pair == ("model", "request"):
        category, stage, actor = "Run step", "Model request prepared", RUNNER
        outcome = f"{event.status}; request artifact {_artifact_status(context.store, event, 'request')}"
    elif pair == ("model", "result"):
        category, stage, actor, advisory = "Component result (advisory)", "Model result", f"Model {context.model_tag}", True
        finding = record.get("finding") if "finding" in record else "unknown"
        resolution = record.get("citation_resolution") if "citation_resolution" in record else "unknown"
        outcome = (
            f"{event.status}; {finding or 'no finding'}; parse {event.reason_code or 'ok'};"
            f" citations {resolution or 'n/a'}"
        )
        if context.resume_from is not None:
            outcome = f"fresh generation; {outcome}"
    elif pair == ("policy", "result"):
        category, stage, actor, advisory = "Policy result (advisory)", "Policy result", f"Policy {record.get('policy_id') or cr.POLICY_ID}", True
        outcome = f"{_field(record, 'finding')}; {_field(record, 'agreement')}; evidence {_field(record, 'evidence_status')}"
    elif pair == ("attempt", "finished"):
        category, stage, actor = "Run step", "Attempt end", RUNNER
        outcome = f"{event.status}; reason {event.reason_code or 'none'}; stage {_field(record, 'stage')}"
    elif pair == ("human", "assessment"):
        category, stage, actor = "Human decision", "Human assessment", HUMAN_ACTOR
        outcome = (
            f"{_field(record, 'finding')}; {_disposition(record)}; label {_field(record, 'label_assessment')};"
            f" evidence {_field(record, 'evidence_assessment')};"
            f" {'superseded' if event.event_id in context.superseded else 'current'}; {_field(record, 'record_kind')}"
        )
    elif event.step == "attempt" and event.kind in _MANAGED_STAGES:
        category, stage, actor = "Managed files", _MANAGED_STAGES[event.kind], "Operator"
        action = _field(record, "action")
        outcome = f"{event.status}; {action}" if action != "unknown" else event.status
        if record.get("reason"):
            outcome += f"; {_field(record, 'reason')}"
    else:
        category, stage, actor = "Unrecognized event", f"{event.step}/{event.kind}", "unknown"
        outcome = f"{event.status}; reason {event.reason_code or 'none'}"
    return Row(
        seq=event.seq,
        event_id=event.event_id,
        recorded_at=event.recorded_at,
        item_id=event.item_id,
        step=event.step,
        kind=event.kind,
        status=event.status,
        reason_code=event.reason_code,
        target_event_id=event.target_event_id,
        supersedes_event_id=event.supersedes_event_id,
        scope=scope,
        category=category,
        stage=stage,
        actor=actor,
        outcome=outcome,
        advisory=advisory,
        links=_links(event, context),
    )


def _disposition(record: Mapping[str, Any]) -> str:
    disposition = _field(record, "disposition")
    revision = record.get("revision_of")
    if revision not in (None, "none"):
        disposition += f" ({revision})"
    return disposition


# --- Details --------------------------------------------------------------------------


def _context_lines(case: cr.ReviewCase, labels: Iterable[str], cited: Sequence[str]) -> list[str]:
    lines = []
    for label in labels:
        line = case.line(label)
        if line is None:
            continue
        marker = "[cited]" if label in cited else "       "
        lines.append(f"{marker} {label}  {line.text}")
    return lines


def _source_context(context: _Context, cited: Sequence[str], *, uncited_rows: bool = False) -> list[Section]:
    """Work-product header and the whole controlling register from the
    verified case, independent of any component's citations."""
    case, outline = context.case, context.outline
    if case is None or outline is None:
        return [Section("Recorded case", (f"Case lines unavailable: {context.case_status}",))]
    sections = [
        Section(
            f"Work-product header (recorded case {case.case_id})",
            tuple(_context_lines(case, outline.target_lines, cited) or ["(no Document ID or Revision header line)"]),
            private=True,
        )
    ]
    if outline.controlling_file:
        lines = _context_lines(case, outline.register_lines, cited)
        if outline.document_id is not None:
            lines.append(f"Rows whose Document ID is {outline.document_id}: {_text(list(outline.matching_rows))}")
        if uncited_rows:
            uncited = [label for label in outline.register_rows if label not in cited]
            lines.append(f"Controlling-register rows not cited by the model: {_text(uncited)}")
        heading = f"Controlling register {outline.controlling_prefix} ({outline.controlling_file}), whole, in source order"
        sections.append(Section(heading, tuple(lines), private=True))
    else:
        sections.append(Section("Controlling register", ("Controlling register: not supplied",)))
    shown = set(outline.target_lines) | set(outline.register_lines)
    others = [label for label in cited if label not in shown]
    if others:
        sections.append(Section("Other cited lines", tuple(_resolved(case, others)), private=True))
    return sections


def _resolved(case: cr.ReviewCase, labels: Iterable[str]) -> list[str]:
    lines = []
    for label in labels:
        line = case.line(label)
        lines.append(f"{label}  {line.text}" if line is not None else f"{label}  (not in the recorded case)")
    return lines


def _labels(record: Mapping[str, Any]) -> list[str]:
    value = record.get("cited_labels")
    return [label for label in value if isinstance(label, str)] if isinstance(value, list) else []


def _details(event: Event, row: Row, context: _Context) -> Details:
    record = event.record
    pair = (event.step, event.kind)
    sections: list[Section] = []
    gaps: dict[str, str] = {}

    if pair == ("attempt", "started"):
        case = _nested(record, "case")
        gaps["case"] = context.case_status
        sections.append(
            Section(
                "Attempt start",
                (
                    f"Origin: {_origin_base(record.get('origin'))}",
                    f"Origin label: {_field(record, 'origin_label')}",
                    f"Refers to: {_field(record, 'refers_to')}",
                    f"Definition: {_field(record, 'definition_ref')}",
                    f"Definition digest: {_field(record, 'definition_digest')}",
                    f"Runtime confirmation: {_field(record, 'runtime_confirmation')}",
                    f"Case sha256: {_field(case, 'sha256')}",
                    f"Case size bytes: {_field(case, 'size_bytes')}",
                    f"Case stored: {_field(case, 'stored')}",
                    f"Case status: [{context.case_status}]",
                ),
            )
        )
    elif pair == ("rule", "result"):
        cited = _labels(record)
        gaps["case"] = context.case_status
        sections.append(
            Section(
                f"{row.actor} result (advisory)",
                (
                    f"Finding: {_field(record, 'finding')}",
                    f"Reason code: {_field(record, 'reason_code')}",
                    f"Deciding step: {_field(record, 'deciding_step')}",
                    f"Cited: {_text(cited)}",
                    f"Target lines: {_field(record, 'target_lines')}",
                    f"Kept rows: {_field(record, 'kept_rows')}",
                    f"Gaps: {_field(record, 'gaps')}",
                ),
            )
        )
        sections += _source_context(context, cited)
        sections.append(Section("Evidence status", (f"Case: [{context.case_status}]",)))
    elif pair == ("model", "preflight"):
        observed_tag = record.get("observed_tag") or NONE_OBSERVED
        observed_digest = record.get("observed_digest") or NONE_OBSERVED
        sections += [
            Section(
                "Model preflight",
                (
                    f"Status: {event.status}",
                    f"Saved reason: {event.reason_code or 'none'}",
                    f"Identity source: {_field(record, 'identity_source')}",
                    f"Request: {_field(record, 'request')}",
                ),
            ),
            Section(
                "Expected model (saved definition)",
                (f"Expected tag: {_field(record, 'expected_tag')}", f"Expected digest: {_field(record, 'expected_digest')}"),
            ),
            Section("Observed model", (f"Observed tag: {observed_tag}", f"Observed digest: {observed_digest}")),
        ]
    elif pair == ("model", "request"):
        settings = _nested(record, "settings_sent")
        status = _artifact_status(context.store, event, "request")
        gaps["request"] = status
        sections += [
            Section(
                "Model request prepared",
                (
                    f"Request: {_field(record, 'request')}",
                    f"Model: {_field(settings, 'model')}",
                    f"Options: {_field(settings, 'options')}",
                    f"Think: {_field(settings, 'think')}  Stream: {_field(settings, 'stream')}",
                    f"Message count: {_field(record, 'message_count')}",
                    f"Request sha256: {_field(record, 'request_sha256')}",
                    f"Request bytes: {_field(record, 'request_bytes')}",
                    f"Case sha256: {_field(record, 'case_sha256')}",
                    f"System text sha256: {_field(record, 'system_text_sha256')}",
                    f"User template sha256: {_field(record, 'user_template_sha256')}",
                ),
            ),
            Section("Evidence status", (f"Request artifact: [{status}]",)),
        ]
    elif pair == ("model", "result"):
        cited = _labels(record)
        output_status = _artifact_status(context.store, event, "output")
        gaps["case"] = context.case_status
        gaps["output"] = output_status
        measurements = _nested(record, "measurements")
        generation = " (fresh generation)" if context.resume_from is not None else ""
        sections.append(
            Section(
                f"{row.actor} result (advisory){generation}",
                (
                    f"Status: {event.status}",
                    f"Finding: {_field(record, 'finding')}",
                    f"Parse: {event.reason_code or 'ok'}",
                    f"Cited: {_text(cited)}",
                    f"Citation resolution: {_field(record, 'citation_resolution')}",
                    f"Unresolved citation count: {_field(record, 'unresolved_citation_count')}",
                    f"Model generation s: {_field(measurements, 'model_generation_s')}",
                ),
            )
        )
        sections += _source_context(context, cited, uncited_rows=record.get("finding") is not None)
        parsed = None
        if output_status == "verified" and context.case is not None:
            output = context.store.read_artifact(event.artifacts["output"])
            if output.status == "verified":
                parsed = cr.parse_model_result(context.case, output.data.decode("utf-8", "replace"))
        if parsed is not None and parsed.reason_text is not None:
            lines = [f"Reason (model text, not verified by the rule): {parsed.reason_text}"]
            if parsed.unresolved_citations:
                lines.append(f"Unresolved citations: {' | '.join(parsed.unresolved_citations)}")
            sections.append(Section("Model text", tuple(lines), private=True))
        else:
            sections.append(
                Section("Model text", (f"Reason: unavailable (output [{output_status}], case [{context.case_status}])",))
            )
        sections.append(Section("Evidence status", (f"Case: [{context.case_status}]", f"Output: [{output_status}]")))
    elif pair == ("policy", "result"):
        sections.append(
            Section(
                f"{row.actor} result (advisory)",
                (
                    f"Finding: {_field(record, 'finding')}",
                    f"Agreement: {_field(record, 'agreement')}",
                    f"Evidence status: {_field(record, 'evidence_status')}",
                    f"Review needed: {_field(record, 'review_needed')}",
                    f"Reason code: {_field(record, 'reason_code')}",
                    f"Rule finding: {_field(record, 'rule_finding')}",
                    f"Model finding: {_field(record, 'model_finding')}",
                    f"Rule event: {_field(record, 'rule_event_id')}",
                    f"Model event: {_field(record, 'model_event_id')}",
                ),
            )
        )
    elif pair == ("attempt", "finished"):
        reached = record.get("stages_reached")
        if isinstance(reached, list):
            reached_text = _text(reached)
            stage_lines = [f"{label}: {'reached' if step in reached else 'not reached'}" for step, label in PIPELINE]
        else:
            # No saved stage history: say so rather than infer reached or unreached stages.
            reached_text = "unknown"
            stage_lines = [f"{label}: unknown" for _, label in PIPELINE]
        sections += [
            Section(
                "Attempt end",
                (
                    f"Status: {event.status}",
                    f"Reason: {event.reason_code or 'none'}",
                    f"Stage: {_field(record, 'stage')}",
                    f"Stages reached: {reached_text}",
                    f"End to end s: {_field(_nested(record, 'measurements'), 'end_to_end_s')}",
                ),
            ),
            Section("Stages", tuple(stage_lines)),
        ]
    elif pair == ("human", "assessment"):
        cited = _labels(record)
        note_status = _artifact_status(context.store, event, "note")
        gaps["case"] = context.case_status
        gaps["note"] = note_status
        measurements = _nested(record, "measurements")
        later = context.superseded_by.get(event.event_id, ())
        sections.append(
            Section(
                "Human reviewer decision",
                (
                    f"Finding: {_field(record, 'finding')}",
                    f"Disposition: {_disposition(record)}",
                    f"Label assessment: {_field(record, 'label_assessment')}",
                    f"Evidence assessment: {_field(record, 'evidence_assessment')}",
                    f"Reason code: {_field(record, 'reason_code')}",
                    f"Record kind: {_field(record, 'record_kind')}",
                    f"Status: {'superseded' if event.event_id in context.superseded else 'current'}",
                    f"Target: {event.target_event_id or 'none'} ({_field(record, 'target_step')} result,"
                    f" finding {_field(record, 'target_finding')})",
                    f"Supersedes: {event.supersedes_event_id or 'none'}",
                    f"Superseded by: {_text(list(later))}",
                    f"Cited: {_text(cited)}",
                    f"Active operator s: {_field(measurements, 'active_operator_s')}",
                    f"End to end to decision s: {_field(measurements, 'end_to_end_to_decision_s')}",
                ),
            )
        )
        if context.case is not None:
            sections.append(
                Section("Cited lines resolved against the recorded case", tuple(_resolved(context.case, cited)), private=True)
            )
        else:
            sections.append(Section("Cited lines", (f"Case lines unavailable: {context.case_status}",)))
        if note_status == "verified":
            note = context.store.read_artifact(event.artifacts["note"])
            sections.append(Section("Private note", tuple(note.data.decode("utf-8", "replace").splitlines() or [""]), private=True))
        else:
            sections.append(Section("Private note", (f"Note: [{note_status}]",)))
        sections.append(Section("Evidence status", (f"Case: [{context.case_status}]", f"Note: [{note_status}]")))
    elif event.step == "attempt" and event.kind in _MANAGED_STAGES:
        states = _nested(record, "states")
        classifications = _nested(record, "observations")
        conflicts = _nested(record, "conflicts")
        observations = []
        for slot in ("summary", "pending", "decision"):
            if slot in conflicts:
                observations.append(f"{slot}: {_field(conflicts, slot)}")
            elif slot in states or slot in classifications:
                state = states.get(slot)
                value = _field(state, "digest") if isinstance(state, Mapping) else "absent" if slot in states else "unknown"
                classification = _field(classifications, slot)
                suffix = f" ({classification})" if classification != "unknown" else ""
                observations.append(f"{slot}: {value}{suffix}")
        sections.append(Section(
            _MANAGED_STAGES[event.kind],
            (
                f"Action: {_field(record, 'action')}",
                f"Status: {event.status}",
                f"Operation: {_field(record, 'operation')}",
                f"Slot: {_field(record, 'slot')}",
                f"Effect evidence: {_field(record, 'effect')}",
                f"Reason: {_field(record, 'reason')}",
                *observations,
            ),
        ))
    else:
        sections.append(
            Section(
                "Unrecognized event",
                (
                    f"Step/kind: {event.step}/{event.kind}",
                    f"Status: {event.status}",
                    f"Reason code: {event.reason_code or 'none'}",
                    f"Record fields: {_text(sorted(str(key) for key in record))}",
                ),
            )
        )

    header = (
        f"Run: {context.view.run.run_id}",
        f"Event: {event.event_id}",
        f"Sequence: {event.seq}  Time: {event.recorded_at}",
        f"Item: {event.item_id or 'none (run-level event)'}",
        f"{row.scope} · {row.category} · {row.stage}",
        f"Actor: {row.actor}",
        f"Outcome: {row.outcome}",
    )
    return Details(
        row=row,
        run_id=context.view.run.run_id,
        command=open_command(context.view.run.run_id, event.item_id or context.primary_item, event.event_id),
        header=header,
        sections=tuple(sections),
        links=row.links,
        gaps=gaps,
    )


# --- Navigation state -----------------------------------------------------------------


class Navigator:
    """Where the viewer is: run list, run view, or an item's timeline; the
    focused, previewed, and opened rows; and the position to restore.

    Hover and keyboard focus change only the preview. Opening details saves
    the row and its scroll fraction; following links extends the details
    chain; closing returns to the saved row and fraction. Back returns from
    the timeline to the same item and then to the same run."""

    def __init__(self, snapshot: StoreSnapshot) -> None:
        self.snapshot = snapshot
        self.level = "runs"
        self.run_focus: Optional[str] = snapshot.runs[0].run_id if snapshot.runs else None
        self.run_id: Optional[str] = None
        self.item_focus: Optional[str] = None
        self.row_focus: Optional[str] = None
        self.preview: Optional[str] = None
        self._details: list[str] = []
        self._replay: Optional[RunTimeline] = None
        self._anchor: Optional[tuple[str, float]] = None

    @classmethod
    def enter(
        cls,
        snapshot: StoreSnapshot,
        run_id: Optional[str] = None,
        item_id: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> "Navigator":
        navigator = cls(snapshot)
        if run_id is None:
            return navigator
        navigator.open_run(run_id)
        if item_id is None:
            return navigator
        navigator.open_item(item_id)
        if event_id is not None:
            navigator.focus_row(event_id)
        return navigator

    @property
    def timeline(self) -> RunTimeline:
        return self._replay if self._replay is not None else self.snapshot.timeline(self.run_id)

    def open_checkpoint(self, view: RunTimeline) -> None:
        source = view.checkpoint
        if source is None:
            raise ChecklistReviewError("checkpoint_unknown")
        self.open_run(source.run_id)
        self._replay = view
        item = view.row(source.event_id).item_id or (view.items[0] if view.items else None)
        if item is None:
            raise ChecklistReviewError("item_unknown")
        self.open_item(item)
        self.focus_row(source.event_id)

    @property
    def shown_details(self) -> Optional[str]:
        return self._details[-1] if self._details else None

    @property
    def details_chain(self) -> tuple[str, ...]:
        return tuple(self._details)

    @property
    def anchor(self) -> Optional[tuple[str, float]]:
        return self._anchor

    def _clear_timeline(self) -> None:
        self.row_focus = None
        self.preview = None
        self._details = []
        self._anchor = None

    def focus_run(self, run_id: str) -> None:
        if run_id not in {summary.run_id for summary in self.snapshot.runs}:
            raise ChecklistReviewError("run_unknown")
        self.run_focus = run_id

    def open_run(self, run_id: str) -> None:
        timeline = self.snapshot.timeline(run_id)
        self._replay = None
        if self.run_id != run_id or self.item_focus not in timeline.items:
            self.item_focus = timeline.items[0] if timeline.items else None
        self.level = "run"
        self.run_id = run_id
        self.run_focus = run_id
        self._clear_timeline()

    def focus_item(self, item_id: str) -> None:
        if item_id not in self.timeline.items:
            raise ChecklistReviewError("item_unknown")
        self.item_focus = item_id

    def open_item(self, item_id: str) -> None:
        timeline = self.timeline
        if item_id not in timeline.items:
            raise ChecklistReviewError("item_unknown")
        self.level = "timeline"
        self.item_focus = item_id
        self._clear_timeline()
        self.row_focus = timeline.default_focus(item_id)
        self.preview = self.row_focus

    def open_target(self, event_id: str) -> None:
        """Enter the timeline at a linked event, as Based on does from the run view."""
        timeline = self.timeline
        row = timeline.row(event_id)
        item = row.item_id if row.item_id in timeline.items else (self.item_focus or timeline.items[0])
        self.open_item(item)
        self.focus_row(event_id)

    def back(self) -> None:
        if self._replay is not None:
            self.open_run(self._replay.run_id)
        elif self.level == "timeline":
            self.level = "run"
            self._clear_timeline()
        elif self.level == "run":
            self.level = "runs"
            self.run_focus = self.run_id
            self.run_id = None
            self._clear_timeline()

    def focus_row(self, event_id: str) -> None:
        self.timeline.row(event_id)
        self.row_focus = event_id
        self.preview = event_id

    def hover(self, event_id: str) -> None:
        self.timeline.row(event_id)
        self.preview = event_id

    def leave_list(self) -> None:
        self.preview = self.row_focus

    def open_details(self, event_id: str, scroll: float) -> None:
        self.timeline.row(event_id)
        self._details = [event_id]
        self._anchor = (event_id, float(scroll))
        self.row_focus = event_id
        self.preview = event_id

    def follow(self, event_id: str) -> None:
        self.timeline.row(event_id)
        if not self._details:
            self.open_details(event_id, 0.0)
            return
        self._details.append(event_id)
        self.row_focus = event_id
        self.preview = event_id

    def details_back(self) -> Optional[str]:
        if len(self._details) > 1:
            self._details.pop()
            self.row_focus = self._details[-1]
            self.preview = self.row_focus
        return self.shown_details

    def close_details(self) -> Optional[tuple[str, float]]:
        if not self._details or self._anchor is None:
            return None
        anchor = self._anchor
        self._details = []
        self._anchor = None
        self.row_focus = anchor[0]
        self.preview = anchor[0]
        return anchor


# --- Metadata-only listing ------------------------------------------------------------


def render_list(snapshot: StoreSnapshot, navigator: Navigator) -> list[str]:
    """``--list``: sequence numbers, IDs, scopes, labels, closed codes, cited
    labels, and link IDs. No case text, model text, or notes."""
    lines = ["Checklist review timeline (metadata only)"]
    if navigator.run_id is None:
        lines.append(f"Runs: {len(snapshot.runs)}")
        for summary in snapshot.runs:
            marker = ">" if summary.run_id == navigator.run_focus else " "
            lines.append(f"{marker} {summary.line()}")
        lines.append(f"Open a run: {COMMAND} --store {STORE_PLACEHOLDER} timeline --run <run-id>")
        return lines

    timeline = navigator.timeline
    if timeline.checkpoint is not None:
        checkpoint = timeline.row(timeline.checkpoint.event_id)
        lines.append(f"Replay checkpoint #{checkpoint.seq} {checkpoint.event_id} at {checkpoint.recorded_at}")
        lines.extend(f"  Resumed attempt: {run_id}" for run_id in snapshot.resumed_attempts(timeline.checkpoint))
    decision = timeline.decision
    source = snapshot.resume_source(timeline.run_id)
    if source is not None:
        lines.append(f"From checkpoint: {checkpoint_command(source)}")
    elif timeline.resume_from is not None:
        lines.append("From checkpoint: unavailable")
    lines.append(f"Run {timeline.run_id}")
    lines += [f"  {fact}" for fact in timeline.facts]
    lines.append(f"Saved decision: {decision.text}")
    if decision.based_on:
        lines.append(f"  Based on: {decision.based_on}")
    lines.append(f"Items: {_text(list(timeline.items))}")
    focus = navigator.row_focus if navigator.level == "timeline" else None
    item = navigator.item_focus if navigator.level == "timeline" else None
    heading = f"Timeline: {len(timeline.rows)} saved events in seq order"
    if item is not None:
        heading += f" (item {item}, focus {focus or 'none'})"
    lines.append(heading)
    for row in timeline.rows:
        marker = ">" if row.event_id == focus else " "
        line = (
            f"{marker} #{row.seq} {row.recorded_at}  {row.event_id}  {row.scope}  {row.category}  {row.stage}"
            f"  {row.actor}  {row.outcome}"
        )
        if row.links:
            line += "  links: " + "; ".join(f"{link.label.lower()} {link.event_id}" for link in row.links)
        lines.append(line)
    if timeline.checkpoint is not None:
        lines.append(f"Open: {checkpoint_command(timeline.checkpoint)}")
    elif item is not None:
        lines.append(f"Open: {open_command(timeline.run_id, item, focus)}")
    else:
        lines.append(f"Open: {open_command(timeline.run_id)}")
    return lines
