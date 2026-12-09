"""Append-only managed output and rollback for one Windows checklist review."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path

from triage_core.checklist_review import FINDINGS, ChecklistReviewError
from triage_core.checklist_review_managed_win32 import MAX_BYTES, SLOTS, lock_workspace, open_workspace
from triage_core.checklist_review_store import CheckpointRef, ReviewStore, is_checkpoint

_VERSION = 1
_ACTIONS = ("output", "rollback")
_RECORDS = ("registered", "intent", "retry", "slot_intent", "slot_created", "slot_done", "result", "conflict", "reconciled")


@dataclass(frozen=True)
class FileChange:
    slot: str
    action: str
    expected: str
    observed: str
    desired: str
    reason: str | None = None
    recovery: str | None = None

    @property
    def name(self):
        return SLOTS[self.slot]


@dataclass(frozen=True)
class Plan:
    source: CheckpointRef
    action: str
    files: tuple[FileChange, ...]
    token: str | None
    reason: str | None = None
    retry_of: str | None = None

    @property
    def blocked(self):
        return self.reason is not None or any(change.reason is not None for change in self.files)


@dataclass(frozen=True)
class Status:
    active: CheckpointRef | None
    pending: CheckpointRef | None


@dataclass(frozen=True)
class _Registration:
    path: Path = field(repr=False)
    identity: list[int]
    parent: list[int]
    security: str


def _encode(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(data):
    return sha256(data).hexdigest() if data is not None else None


def _fingerprint(stamp):
    if stamp is None:
        return "absent"
    return f"{stamp['size']} bytes, SHA-256 {stamp['digest']}"


def _describe(data):
    if data is None:
        return "absent"
    return f"{len(data)} bytes, SHA-256 {_digest(data)}"


def _action(observed, desired):
    if observed == _digest(desired):
        return "no change"
    if observed is None:
        return "recreate"
    if desired is None:
        return "remove"
    return "replace"


def _append(store, source, kind, status, fields, *, artifacts=None):
    return store.append_event(
        source.run_id, step="attempt", kind=f"managed_{kind}", status=status,
        target_event_id=source.event_id if source.event_id else None,
        record={"version": _VERSION, **fields}, new_artifacts=artifacts,
    )


def _read(store, event, role):
    ref = event.artifacts.get(role)
    if ref is None or ref.size_bytes > MAX_BYTES:
        raise ChecklistReviewError("managed_capture_unavailable")
    artifact = store.read_artifact(ref)
    if artifact.status != "verified" or artifact.data is None:
        raise ChecklistReviewError("managed_capture_unavailable")
    return artifact.data


class _Journal:
    def __init__(self, store, run_id):
        self.store = store
        self.run_id = run_id
        self.events = [
            event for event in store.list_events(run_id)
            if event.step == "attempt" and event.kind.startswith("managed_")
        ]
        if any(event.kind[8:] not in _RECORDS or event.record.get("version") != _VERSION for event in self.events):
            raise ChecklistReviewError("managed_journal_unsupported")
        self.records = {event.record["operation"]: event for event in self.events if event.kind == "managed_intent"}
        self.completed = [
            event for event in self.events if event.kind == "managed_result" and event.status == "completed"
        ]
        completed_ops = {event.record["operation"] for event in self.completed}
        pending = [event for op, event in self.records.items() if op not in completed_ops]
        if len(pending) > 1:
            raise ChecklistReviewError("managed_journal_unsupported")
        self.pending = pending[0] if pending else None
        self.latest = self.completed[-1] if self.completed else None

    def registration(self):
        registrations = [event for event in self.events if event.kind == "managed_registered"]
        if not registrations:
            return None
        if len(registrations) != 1:
            raise ChecklistReviewError("managed_journal_unsupported")
        try:
            document = json.loads(_read(self.store, registrations[0], "registration"))
            if set(document) != {"path", "identity", "parent", "security"}:
                raise ValueError
            if any(
                not isinstance(document[key], list) or len(document[key]) != 3
                or any(type(value) is not int for value in document[key])
                for key in ("identity", "parent")
            ):
                raise ValueError
            return _Registration(Path(document["path"]), document["identity"], document["parent"], document["security"])
        except (KeyError, TypeError, ValueError):
            raise ChecklistReviewError("managed_journal_unsupported") from None

    @property
    def active(self):
        return self.ref(self.latest) if self.latest else None

    def ref(self, event):
        return CheckpointRef(self.run_id, event.target_event_id)

    def result_for(self, source, action, request):
        for event in reversed(self.events):
            if event.target_event_id != source.event_id or event.record.get("action") != action:
                continue
            if event.kind in ("managed_result", "managed_conflict") and event.record.get("request") == request:
                return event.status
            if event.kind == "managed_result" and event.status == "completed" and event.record["operation"] == request:
                return "completed"
        return None

    def sealed(self, source):
        return next((
            event for event in self.completed
            if event.record["action"] == "output" and event.target_event_id == source.event_id
        ), None)

    def stamp_map(self):
        return self.latest.record["states"] if self.latest else dict.fromkeys(SLOTS)

    def desired(self, intent):
        result = {}
        for slot in SLOTS:
            digest = intent.record["desired"][slot]
            data = _read(self.store, intent, f"after_{slot}") if digest is not None else None
            if _digest(data) != digest:
                raise ChecklistReviewError("managed_capture_unavailable")
            result[slot] = data
        return result

    def slot_evidence(self, operation):
        evidence = {}
        for event in self.events:
            if event.record.get("operation") == operation and event.kind in (
                "managed_slot_intent", "managed_slot_created", "managed_slot_done"
            ):
                evidence.setdefault(event.record["slot"], {})[event.kind] = event.record
        return evidence


def _source_view(store, source):
    view = store.project_run(source.run_id, checkpoint_id=source.event_id)
    if view.run.definition_ref != "docrev-v1" or view.overall["source"] not in ("policy", "human"):
        raise ChecklistReviewError("managed_review_unsupported")
    return view


def _output(store, source):
    view = _source_view(store, source)
    last = next(event for event in reversed(store.list_events(source.run_id)) if is_checkpoint(event.step, event.kind))
    if last.event_id != source.event_id:
        raise ChecklistReviewError("managed_checkpoint_not_current")
    finding = view.overall["finding"]
    if finding not in FINDINGS:
        raise ChecklistReviewError("managed_review_unsupported")
    decision = f"Finding: {finding}\nReview checkpoint: {source.event_id}\n"
    reviewed = view.overall["source"] == "human"
    return {
        "summary": f"Checklist review\n{decision}".encode("utf-8"),
        "pending": None if reviewed else b"Human review pending.\n",
        "decision": decision.encode("utf-8") if reviewed else None,
    }


def register(store_path, run_id, workspace_path):
    with open_workspace(workspace_path, store_path) as workspace, workspace.locked():
        with ReviewStore.open_readonly(store_path) as reader:
            if _Journal(reader, run_id).registration():
                raise ChecklistReviewError("managed_workspace_already_registered")
            # A root already registered to a different review stays bound to it.
            for run in reader.list_runs():
                if run.run_id != run_id:
                    registration = _Journal(reader, run.run_id).registration()
                    if registration and registration.identity == workspace.identity:
                        raise ChecklistReviewError("managed_workspace_already_registered")
            run = reader.get_run(run_id)
            if run.definition_ref != "docrev-v1":
                raise ChecklistReviewError("managed_review_unsupported")
        if any(workspace.inspect(slot).data is not None for slot in SLOTS):
            raise ChecklistReviewError("managed_outputs_must_start_absent")
        profile = _encode({"path": str(workspace.path), "identity": workspace.identity, "parent": workspace.parent,
                           "security": workspace.security})
        with ReviewStore.open(store_path) as writer:
            _append(writer, CheckpointRef(run_id, ""), "registered", "registered", {"states": dict.fromkeys(SLOTS)},
                    artifacts={"registration": (profile, "managed_workspace")})


def _identifies(candidate, stamp):
    return (
        candidate is not None and stamp is not None
        and all(candidate[key] == stamp[key] for key in ("identity", "created", "acl"))
    )


def _reconcile(observed, before, desired, evidence):
    if "managed_slot_done" in evidence:
        if observed.stamp == evidence["managed_slot_done"]["state"]:
            return "verified" if observed.data == desired else "conflict"
        # A previously verified result must stay at its exact recorded state.
        return "conflict"
    if observed.stamp == before:
        return "unchanged"
    if "managed_slot_intent" not in evidence or observed.data != desired:
        return "conflict"
    if desired is None:
        return "observed"
    reference = before if before is not None else evidence.get("managed_slot_created", {}).get("state")
    return "observed" if _identifies(observed.stamp, reference) else "conflict"


def _blocked(source, action, reason):
    return Plan(source, action, (), None, reason)


def _workspace_registration(store_path, source):
    with ReviewStore.open_readonly(store_path) as reader:
        registration = _Journal(reader, source.run_id).registration()
    if registration is None:
        raise ChecklistReviewError("managed_workspace_unregistered")
    return registration


def _check_workspace(workspace, registration):
    if (
        workspace.identity != registration.identity or workspace.parent != registration.parent
        or workspace.security != registration.security
    ):
        raise ChecklistReviewError("managed_workspace_changed")


def _prepare(journal, source, action, workspace):
    if action not in _ACTIONS:
        raise ChecklistReviewError("managed_action_unknown")
    _source_view(journal.store, source)
    retry = journal.pending
    if retry is not None:
        if retry.target_event_id != source.event_id or retry.record["action"] != action:
            raise ChecklistReviewError("managed_recovery_required")
        before = retry.record["before"]
        for slot, stamp in before.items():
            if stamp is not None and _digest(_read(journal.store, retry, f"before_{slot}")) != stamp["digest"]:
                raise ChecklistReviewError("managed_capture_unavailable")
        desired = journal.desired(retry)
        prior = retry.record["operation"]
        evidence = journal.slot_evidence(prior)
    else:
        before = journal.stamp_map()
        sealed = journal.sealed(source)
        if action == "output" and journal.active == source and sealed is not None:
            desired = journal.desired(journal.records[sealed.record["operation"]])
        elif action == "output":
            desired = _output(journal.store, source)
        elif sealed:
            desired = journal.desired(journal.records[sealed.record["operation"]])
        else:
            raise ChecklistReviewError("managed_checkpoint_uncaptured")
        prior, evidence = None, {}

    changes, observations = [], {}
    for data in desired.values():
        if data is not None:
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise ChecklistReviewError("managed_capture_unavailable") from None
    for slot in SLOTS:
        try:
            observed = workspace.inspect(slot)
            state = observed.stamp
            operation = _action(_digest(observed.data), desired[slot])
            relation = (_reconcile(observed, before[slot], desired[slot], evidence.get(slot, {}))
                        if retry else "unchanged" if state == before[slot] else "conflict")
            if relation == "conflict":
                reason = "managed_file_changed"
            else:
                reason = None
                if operation in ("remove", "replace") and workspace.inspect(slot, action=operation).stamp != state:
                    reason = "managed_file_changed"
            observations[slot] = observed
            changes.append(FileChange(slot, operation, _fingerprint(before[slot]), _fingerprint(state),
                                      _describe(desired[slot]), reason, relation if retry else None))
        except ChecklistReviewError as exc:
            changes.append(FileChange(slot, "unavailable", _fingerprint(before[slot]), "unavailable",
                                      _describe(desired[slot]), exc.reason_code))
    token = None
    if not any(change.reason for change in changes):
        token = _digest(_encode({
            "operation": action, "workspace": workspace.identity, "parent": workspace.parent,
            "workspace_acl": workspace.security, "checkpoint": source.to_record(),
            "revision": journal.events[-1].event_id, "retry": prior,
            "observations": {slot: state.stamp for slot, state in observations.items()},
            "desired": {slot: _digest(data) for slot, data in desired.items()},
        }))
    return Plan(source, action, tuple(changes), token, retry_of=prior), observations, desired


def preview(store_path, source, action="rollback"):
    try:
        registration = _workspace_registration(store_path, source)
        with open_workspace(registration.path, store_path) as workspace, ReviewStore.open_readonly(store_path) as reader:
            _check_workspace(workspace, registration)
            plan, _, _ = _prepare(_Journal(reader, source.run_id), source, action, workspace)
            return plan
    except ChecklistReviewError as exc:
        return _blocked(source, action, exc.reason_code)


def status(store_path, run_id):
    with ReviewStore.open_readonly(store_path) as reader:
        journal = _Journal(reader, run_id)
        return Status(journal.active, journal.ref(journal.pending) if journal.pending else None)


def _operation_data(plan, observations, desired):
    artifacts = {}
    for slot, data in desired.items():
        if data is not None:
            artifacts[f"after_{slot}"] = (data, "managed_output")
        if observations[slot].data is not None:
            artifacts[f"before_{slot}"] = (observations[slot].data, "managed_before")
    return {
        "before": {slot: state.stamp for slot, state in observations.items()},
        "desired": {slot: _digest(data) for slot, data in desired.items()},
        "action": plan.action,
    }, artifacts


def working_source(store_path, run_id):
    with ReviewStore.open_readonly(store_path) as reader:
        journal = _Journal(reader, run_id)
        if journal.pending is not None:
            return journal.ref(journal.pending)
        if journal.active is not None:
            return journal.active
        latest = next(
            (event for event in reversed(reader.list_events(run_id)) if is_checkpoint(event.step, event.kind)), None
        )
        if latest is None:
            raise ChecklistReviewError("managed_review_unsupported")
        return CheckpointRef(run_id, latest.event_id)


def _partial_observations(workspace, results, in_flight):
    observations = {}
    states = {}
    for slot in SLOTS:
        try:
            current = workspace.inspect(slot).stamp
            states[slot] = current
            if slot in results:
                observations[slot] = "verified" if current == results[slot] else "conflict"
            elif slot == in_flight:
                observations[slot] = "unverified"
            else:
                observations[slot] = "not_started"
        except ChecklistReviewError:
            observations[slot] = "unavailable"
    return {"states": states, "observations": observations}


def _apply(writer, workspace, plan, observations, desired):
    source = plan.source
    operation = plan.retry_of or plan.token
    fields = {"operation": operation, "request": plan.token, "action": plan.action}
    if plan.retry_of:
        _append(writer, source, "reconciled", "observed", fields | {
            "observations": {change.slot: change.recovery for change in plan.files},
            "states": {slot: value.stamp for slot, value in observations.items()},
        })
        _append(writer, source, "retry", "confirmed", fields)
    else:
        record, artifacts = _operation_data(plan, observations, desired)
        _append(writer, source, "intent", "confirmed", fields | record, artifacts=artifacts)

    results = {}
    in_flight = None
    try:
        for change in plan.files:
            slot = in_flight = change.slot
            initial = observations[slot]
            slot_fields = fields | {"slot": slot}
            if change.action == "no change":
                observed = workspace.inspect(slot)
                if observed.stamp != initial.stamp:
                    raise ChecklistReviewError("managed_file_changed")
            else:
                _append(writer, source, "slot_intent", "started", slot_fields | {"state": initial.stamp})

                def created(state):
                    _append(writer, source, "slot_created", "observed", slot_fields | {"state": state})

                observed = workspace.apply(slot, initial.stamp, desired[slot], created)
            effect = "observed" if change.action == "no change" else "applied"
            _append(writer, source, "slot_done", "observed", slot_fields | {"state": observed.stamp, "effect": effect})
            results[slot] = observed.stamp
            in_flight = None
        if any(workspace.inspect(slot).stamp != recorded for slot, recorded in results.items()):
            raise ChecklistReviewError("managed_file_changed")
    except (ChecklistReviewError, KeyboardInterrupt) as exc:
        outcome = "interrupted" if isinstance(exc, KeyboardInterrupt) else "partial"
        reason = "managed_interrupted" if isinstance(exc, KeyboardInterrupt) else exc.reason_code
        observed = _partial_observations(workspace, results, in_flight)
        _append(writer, source, "result", outcome, fields | observed | {"reason": reason})
        return outcome
    _append(writer, source, "result", "completed", fields | {"states": results})
    return "completed"


def execute(store_path, source, action, token):
    """Apply a previously reviewed plan, or return its durable disposition."""
    if action not in _ACTIONS:
        raise ChecklistReviewError("managed_action_unknown")
    if not isinstance(token, str) or len(token) != 64 or token.strip("0123456789abcdef"):
        raise ChecklistReviewError("managed_confirmation_required")
    with ReviewStore.open_readonly(store_path) as reader:
        _source_view(reader, source)
        journal = _Journal(reader, source.run_id)
        result = journal.result_for(source, action, token)
        if result is not None:
            return result
        registration = journal.registration()
        if registration is None:
            raise ChecklistReviewError("managed_workspace_unregistered")
    with lock_workspace(registration.identity), ExitStack() as resources:
        try:
            workspace = resources.enter_context(open_workspace(registration.path, store_path))
            _check_workspace(workspace, registration)
        except ChecklistReviewError as exc:
            with ReviewStore.open(store_path) as writer:
                _append(writer, source, "conflict", "conflict", {
                    "action": action, "request": token, "reason": exc.reason_code,
                })
            return "conflict"
        with ReviewStore.open_readonly(store_path) as reader:
            _source_view(reader, source)
            journal = _Journal(reader, source.run_id)
            result = journal.result_for(source, action, token)
            if result is not None:
                return result
            try:
                plan, observations, desired = _prepare(journal, source, action, workspace)
            except ChecklistReviewError as exc:
                plan = _blocked(source, action, exc.reason_code)
        with ReviewStore.open(store_path) as writer:
            if plan.blocked or plan.token != token:
                _append(writer, source, "conflict", "conflict", {
                    "action": action, "request": token, "reason": plan.reason or "managed_preview_changed",
                    "conflicts": {change.slot: change.reason for change in plan.files if change.reason},
                })
                return "conflict"
            return _apply(writer, workspace, plan, observations, desired)
