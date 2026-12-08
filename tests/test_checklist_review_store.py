"""CR-138 review store: persistence, chronology, immutability, failure,
privacy, and measurement checks."""

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from triage_core import checklist_review as cr
from triage_core import checklist_review_local as local
from triage_core import checklist_review_store as store_module
from triage_core.checklist_review_store import ReviewStore, StoreError
from triage_core.privacy_invariants import assert_persistent_privacy_safe

FIXTURES = Path(__file__).parent / "fixtures" / "checklist_review"
MODEL_TAG = "qwen3.5:4b"
MODEL_DIGEST = "d8b0f5e9760cd1682034f292d7ef72ec46f432149be0df7574bf2d6e92e38c04"
CASE_SENTINEL = "SENTINEL-CASE-TEXT-5e1d"
MODEL_SENTINEL = "SENTINEL-MODEL-TEXT-9b3a"
NOTE_SENTINEL = "SENTINEL-NOTE-TEXT-2c7f"


def text_fixture(relative: str) -> bytes:
    return (FIXTURES / relative).read_bytes().replace(b"\r\n", b"\n")


class StepClock:
    """Monotonic and wall clock that moves one second per reading."""

    def __init__(self):
        self.value = 0.0

    def monotonic(self):
        self.value += 1.0
        return self.value

    def now(self):
        self.value += 1.0
        return datetime(2026, 11, 20, tzinfo=timezone.utc) + timedelta(seconds=self.value)


class ScriptedModel:
    """Test double with the ReviewModel interface; never touches a socket."""

    origin = "live"
    label = None
    refers_to = None

    def __init__(self, reply_text, runtime=None):
        self.reply_text = reply_text
        self.runtime = runtime if runtime is not None else {"eval_duration_ns": 2_500_000_000}
        self.sent = []

    def preflight(self, tag, expected_digest):
        return local.PreflightResult(
            status="ok", reason_code=None, identity_source="observed", observed_tag=tag, observed_digest=expected_digest
        )

    def chat(self, body):
        self.sent.append(body)
        runtime = dict(local.UNKNOWN_RUNTIME)
        runtime.update(self.runtime)
        return local.ChatResult(status="completed", reason_code=None, reply_text=self.reply_text, runtime=runtime)


def reply(case_id="DC-02", finding="insufficient evidence", cited=("S1.L03",), reason="r"):
    return json.dumps({"case_id": case_id, "finding": finding, "cited_lines": list(cited), "reason": reason})


@pytest.fixture
def clock():
    return StepClock()


@pytest.fixture
def root(tmp_path, clock):
    path = tmp_path / "store"
    with ReviewStore.create(path, now=clock.now) as created:
        created.save_definition("docrev-v1", model_tag=MODEL_TAG, model_digest=MODEL_DIGEST)
    return path


def run_case(root, clock, *, case="DC-02", model=None, case_bytes=None):
    with ReviewStore.open(root, now=clock.now) as store:
        return local.run_review(
            store,
            workflow_ref="docrev-v1",
            case_bytes=case_bytes if case_bytes is not None else text_fixture(f"cases/{case}.txt"),
            model=model or ScriptedModel(reply()),
            confirm_local_runtime=True,
            clock=clock,
        )


def events_of(root, run_id):
    with ReviewStore.open_readonly(root) as store:
        return store.list_events(run_id)


def event_of(events, step, kind="result"):
    return next(e for e in events if (e.step, e.kind) == (step, kind))


def metadata_text(root) -> str:
    """Every text value stored in any SQLite column."""
    connection = sqlite3.connect(root / store_module.DATABASE_NAME)
    try:
        values = []
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            for row in connection.execute(f"SELECT * FROM {table}"):
                values.extend(str(value) for value in row)
        return "\n".join(values)
    finally:
        connection.close()


# --- Definitions ------------------------------------------------------------


def test_definition_templates_are_verified_private_artifacts(root):
    with ReviewStore.open_readonly(root) as store:
        definition = store.load_definition("docrev-v1")
        assert definition.digest == cr.definition_digest(definition.record)
        system = store.read_artifact(definition.artifact("system_text"))
        template = store.read_artifact(definition.artifact("user_template"))
    assert system.status == template.status == "verified"
    assert system.data == cr.SYSTEM_TEXT.encode("utf-8")
    assert template.data == cr.USER_TEMPLATE.encode("utf-8")
    assert hashlib.sha256(template.data).hexdigest() == cr.USER_TEMPLATE_SHA256
    text = metadata_text(root)
    assert cr.USER_TEMPLATE_SHA256 in text
    assert "BEGIN INSTRUCTIONS" not in text
    assert "You are checking documents" not in text


def test_saving_the_same_reference_again_is_idempotent_and_different_content_conflicts(root, clock):
    with ReviewStore.open(root, now=clock.now) as store:
        before = store.load_definition("docrev-v1")
        again = store.save_definition("docrev-v1", model_tag=MODEL_TAG, model_digest=MODEL_DIGEST)
        assert again.created is False
        assert again.digest == before.digest
        with pytest.raises(StoreError) as raised:
            store.save_definition("docrev-v1", model_tag=MODEL_TAG, model_digest="0" * 64)
        assert raised.value.reason_code == "definition_conflict"
        after = store.load_definition("docrev-v1")
    assert after.digest == before.digest
    assert after.record == before.record


def test_create_refuses_a_non_empty_directory_that_is_not_a_store(tmp_path):
    (tmp_path / "busy").mkdir()
    (tmp_path / "busy" / "unrelated.txt").write_text("x", encoding="utf-8")
    with pytest.raises(StoreError) as raised:
        ReviewStore.create(tmp_path / "busy")
    assert raised.value.reason_code == "store_root_not_empty"


def test_open_fails_closed_on_a_missing_store_without_creating_it(tmp_path):
    for opener in (ReviewStore.open, ReviewStore.open_readonly):
        with pytest.raises(StoreError) as raised:
            opener(tmp_path / "absent")
        assert raised.value.reason_code == "store_missing"
    assert not (tmp_path / "absent").exists()


# --- Reopening, chronology, and immutability --------------------------------


def test_new_store_instance_reopens_run_with_original_records_and_later_human_event(root, clock):
    raw = (FIXTURES / "recorded" / "R01_DC-02_slm.txt").read_bytes()
    outcome = run_case(root, clock, model=ScriptedModel(raw.decode("utf-8")))
    with ReviewStore.open_readonly(root) as store:
        definition_before = store.load_definition("docrev-v1")
    first = events_of(root, outcome.run_id)
    model_event = event_of(first, "model")

    with ReviewStore.open(root, now=clock.now) as store:
        human = store.record_human_assessment(
            outcome.run_id,
            item_id=cr.ITEM_ID,
            target_event_id=model_event.event_id,
            finding="insufficient evidence",
            disposition="revised",
            label_assessment="correct",
            evidence_assessment="unsupported",
            cited_labels=["S1.L03", "S1.L04", "S1.L05"],
            reason_code="no_matching_document",
        )

    with ReviewStore.open_readonly(root) as reopened:
        events = reopened.list_events(outcome.run_id)
        assert [e.seq for e in events] == list(range(1, len(events) + 1))
        assert [e.event_id for e in events[: len(first)]] == [e.event_id for e in first]
        assert events[-1].event_id == human.event_id
        assert events[-1].target_event_id == model_event.event_id
        stamps = [e.recorded_at for e in events]
        assert stamps == sorted(stamps)
        output = reopened.read_artifact(event_of(events, "model").artifacts["output"])
        assert output.status == "verified"
        assert output.data == raw
        assert reopened.load_definition("docrev-v1").record == definition_before.record
        view = reopened.project_run(outcome.run_id)
        assert view.effective_human.event_id == human.event_id
        assert view.model.status == "returned_valid"


def test_definitions_runs_and_events_reject_update_and_delete(root, clock):
    outcome = run_case(root, clock)
    connection = sqlite3.connect(root / store_module.DATABASE_NAME)
    try:
        statements = [
            "UPDATE events SET status = 'x'",
            "DELETE FROM events",
            "UPDATE definitions SET digest = 'x'",
            "DELETE FROM definitions",
            "UPDATE runs SET origin = 'x'",
            "DELETE FROM runs",
            "UPDATE artifacts SET sha256 = 'x'",
            "DELETE FROM event_artifacts",
        ]
        for statement in statements:
            with pytest.raises(sqlite3.DatabaseError, match="checklist_review_immutable"):
                connection.execute(statement)
        with pytest.raises(sqlite3.DatabaseError, match="checklist_review_sequence"):
            connection.execute(
                "INSERT INTO events (event_id, run_id, seq, item_id, step, kind, status, recorded_at, record_json)"
                " VALUES ('e-x', ?, 99, NULL, 'attempt', 'finished', 'stopped', '2026-11-20T00:00:00Z', '{}')",
                (outcome.run_id,),
            )
    finally:
        connection.close()
    assert len(events_of(root, outcome.run_id)) == 7


# --- Failure handling -------------------------------------------------------


def _start_run(store, case="DC-02"):
    definition = store.load_definition("docrev-v1")
    return store.begin_run(
        definition,
        origin="live",
        origin_label=None,
        refers_to=None,
        runtime_confirmation="confirmed",
        case_bytes=text_fixture(f"cases/{case}.txt"),
    )


def _artifact_path(root, data):
    digest = hashlib.sha256(data).hexdigest()
    return root / "artifacts" / "sha256" / digest[:2] / digest


def test_interrupted_artifact_publication_leaves_prior_records_intact(root, clock, monkeypatch):
    payload = b"model output that is interrupted mid-write"
    with ReviewStore.open(root, now=clock.now) as store:
        started = _start_run(store)
        original_write = store._write_staged

        def interrupted(handle, data):
            handle.write(data[: len(data) // 2])
            raise OSError("simulated power loss")

        monkeypatch.setattr(store, "_write_staged", interrupted)
        with pytest.raises(StoreError) as raised:
            store.append_event(
                started.run_id,
                step="model",
                kind="result",
                status="returned_valid",
                item_id=cr.ITEM_ID,
                record={"note": "x"},
                new_artifacts={"output": (payload, "model_output")},
            )
        assert raised.value.reason_code == "artifact_write_failed"
        assert not _artifact_path(root, payload).exists()
        monkeypatch.setattr(store, "_write_staged", original_write)
        recovered = store.append_event(
            started.run_id,
            step="model",
            kind="result",
            status="returned_valid",
            item_id=cr.ITEM_ID,
            record={"note": "x"},
            new_artifacts={"output": (payload, "model_output")},
        )
    events = events_of(root, started.run_id)
    assert [e.seq for e in events] == [1, 2]
    assert events[1].event_id == recovered.event_id
    with ReviewStore.open_readonly(root) as store:
        assert store.read_artifact(events[1].artifacts["output"]).data == payload


def test_corrupt_existing_artifact_is_never_linked(root, clock):
    payload = b"complete model output bytes"
    path = _artifact_path(root, payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload[:10])
    with ReviewStore.open(root, now=clock.now) as store:
        started = _start_run(store)
        with pytest.raises(StoreError) as raised:
            store.append_event(
                started.run_id,
                step="model",
                kind="result",
                status="returned_valid",
                item_id=cr.ITEM_ID,
                record={},
                new_artifacts={"output": (payload, "model_output")},
            )
        assert raised.value.reason_code == "artifact_digest_mismatch"
    assert path.read_bytes() == payload[:10]
    assert [e.seq for e in events_of(root, started.run_id)] == [1]


def test_complete_existing_artifact_is_reused_only_after_verification(root, clock):
    payload = b"previously published complete bytes"
    path = _artifact_path(root, payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    stamp = 1_700_000_000
    os.utime(path, (stamp, stamp))
    with ReviewStore.open(root, now=clock.now) as store:
        started = _start_run(store)
        event = store.append_event(
            started.run_id,
            step="model",
            kind="result",
            status="returned_valid",
            item_id=cr.ITEM_ID,
            record={},
            new_artifacts={"output": (payload, "model_output")},
        )
        assert store.read_artifact(event.artifacts["output"]).status == "verified"
    assert os.stat(path).st_mtime == stamp


def test_failed_event_write_rolls_back_and_leaves_an_inert_artifact(root, clock, monkeypatch):
    payload = b"bytes whose event write fails"
    with ReviewStore.open(root, now=clock.now) as store:
        started = _start_run(store)

        def failing(connection, rows):
            connection.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)", rows["artifacts"][0])
            raise sqlite3.OperationalError("simulated disk I/O error")

        monkeypatch.setattr(store, "_insert_event_rows", failing)
        with pytest.raises(StoreError) as raised:
            store.append_event(
                started.run_id,
                step="model",
                kind="result",
                status="returned_valid",
                item_id=cr.ITEM_ID,
                record={},
                new_artifacts={"output": (payload, "model_output")},
            )
        assert raised.value.reason_code == "event_write_failed"
    assert _artifact_path(root, payload).read_bytes() == payload
    events = events_of(root, started.run_id)
    assert [e.seq for e in events] == [1]
    connection = sqlite3.connect(root / store_module.DATABASE_NAME)
    try:
        digests = [row[0] for row in connection.execute("SELECT sha256 FROM artifacts")]
    finally:
        connection.close()
    assert hashlib.sha256(payload).hexdigest() not in digests


# --- Human review links -----------------------------------------------------


def _review(store, run_id, target, **overrides):
    values = dict(
        item_id=cr.ITEM_ID,
        target_event_id=target,
        finding="insufficient evidence",
        disposition="revised",
        label_assessment="correct",
        evidence_assessment="unsupported",
        cited_labels=["S1.L03", "S1.L04", "S1.L05"],
        reason_code="no_matching_document",
    )
    values.update(overrides)
    return store.record_human_assessment(run_id, **values)


def test_review_links_to_other_runs_items_or_non_results_fail_before_append(root, clock):
    first = run_case(root, clock)
    second = run_case(root, clock)
    first_events = events_of(root, first.run_id)
    second_events = events_of(root, second.run_id)
    with ReviewStore.open(root, now=clock.now) as store:
        own_human = _review(store, first.run_id, event_of(first_events, "model").event_id)
        other_human = _review(store, second.run_id, event_of(second_events, "model").event_id)
        cases = [
            ({"target_event_id": event_of(second_events, "model").event_id}, "review_target_invalid"),
            ({"target_event_id": first_events[0].event_id}, "review_target_invalid"),
            ({"target_event_id": "00000000-0000-4000-8000-00000000ffff"}, "review_target_invalid"),
            ({"target_event_id": own_human.event_id}, "review_target_invalid"),
            ({"item_id": "other-item"}, "review_item_unknown"),
            ({"supersedes_event_id": other_human.event_id}, "review_supersedes_invalid"),
            ({"supersedes_event_id": event_of(first_events, "rule").event_id}, "review_supersedes_invalid"),
            ({"cited_labels": ["S1.L03", "S1.L09"]}, "review_citation_unknown"),
            ({"cited_labels": ["S1.L03-S1.L05"]}, "review_citation_unknown"),
            ({"finding": "approved"}, "review_finding_invalid"),
            ({"disposition": "overruled"}, "review_disposition_invalid"),
            ({"label_assessment": "maybe"}, "review_assessment_invalid"),
            ({"evidence_assessment": "partly"}, "review_assessment_invalid"),
            ({"reason_code": "free text reason"}, "review_reason_code_invalid"),
            ({"active_seconds": -1}, "review_active_seconds_invalid"),
            ({"note_bytes": b"\xff\xfe"}, "review_note_invalid"),
        ]
        before = len(store.list_events(first.run_id))
        for overrides, code in cases:
            target = overrides.pop("target_event_id", event_of(first_events, "model").event_id)
            with pytest.raises(StoreError) as raised:
                _review(store, first.run_id, target, **overrides)
            assert raised.value.reason_code == code, overrides
        assert len(store.list_events(first.run_id)) == before


def test_valid_corrections_keep_original_and_later_events_in_order(root, clock):
    outcome = run_case(root, clock)
    events = events_of(root, outcome.run_id)
    with ReviewStore.open(root, now=clock.now) as store:
        first = _review(store, outcome.run_id, event_of(events, "policy").event_id, disposition="accepted",
                        evidence_assessment="unknown", reason_code="other")
        second = _review(store, outcome.run_id, event_of(events, "model").event_id, supersedes_event_id=first.event_id)
        view = store.project_run(outcome.run_id)
    assert [e.event_id for e in view.human] == [first.event_id, second.event_id]
    assert view.effective_human.event_id == second.event_id
    assert view.effective_human.supersedes_event_id == first.event_id
    reopened = events_of(root, outcome.run_id)
    assert [e.event_id for e in reopened[: len(events)]] == [e.event_id for e in events]
    assert reopened[-2].record["disposition"] == "accepted"
    assert reopened[-1].record["revision_of"] == "explanation"


# --- Privacy ----------------------------------------------------------------


def _sentinel_case() -> bytes:
    text = text_fixture("cases/DC-02.txt").decode("utf-8")
    return text.replace("survey vehicle kit inventory", CASE_SENTINEL).encode("utf-8")


def test_sentinel_text_stays_out_of_metadata_summaries_and_errors(root, clock, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    checked = []
    original = store_module.assert_persistent_privacy_safe

    def spy(payload, **kwargs):
        checked.append(payload)
        return original(payload, **kwargs)

    monkeypatch.setattr(store_module, "assert_persistent_privacy_safe", spy)
    model = ScriptedModel(reply(reason=f"{MODEL_SENTINEL} explains the register"))
    outcome = run_case(root, clock, model=model, case_bytes=_sentinel_case())
    events = events_of(root, outcome.run_id)
    with ReviewStore.open(root, now=clock.now) as store:
        _review(store, outcome.run_id, event_of(events, "model").event_id, note_bytes=NOTE_SENTINEL.encode("utf-8"))
        with pytest.raises(StoreError) as raised:
            _review(store, outcome.run_id, event_of(events, "model").event_id, cited_labels=[CASE_SENTINEL])
        summary = store.summarize()
        view = store.project_run(outcome.run_id)

    assert checked, "metadata records must pass the persistent privacy invariant"
    stored = metadata_text(root)
    rendered = json.dumps(summary) + json.dumps(view.overall) + str(raised.value)
    for sentinel in (CASE_SENTINEL, MODEL_SENTINEL, NOTE_SENTINEL):
        assert sentinel not in stored
        assert sentinel not in rendered
    assert_persistent_privacy_safe(summary)
    assert CASE_SENTINEL.encode() in model.sent[0]
    assert not (tmp_path / ".triagecore").exists()


def test_standard_ledger_is_neither_created_nor_modified(root, clock, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / ".triagecore").mkdir(parents=True)
    ledger = workspace / ".triagecore" / "ledger.jsonl"
    ledger.write_bytes(b'{"event": "existing"}\n')
    before = ledger.read_bytes()
    monkeypatch.chdir(workspace)
    run_case(root, clock)
    assert ledger.read_bytes() == before
    assert sorted(p.name for p in (workspace / ".triagecore").iterdir()) == ["ledger.jsonl"]


# --- Measurements -----------------------------------------------------------


def test_summary_reports_known_counts_coverage_and_missing(root, clock):
    measured = run_case(root, clock, model=ScriptedModel(reply(), runtime={"eval_duration_ns": 2_000_000_000}))
    unknown = run_case(root, clock, model=ScriptedModel(reply(), runtime={}))
    run_case(root, clock, model=ScriptedModel(reply(), runtime={"eval_duration_ns": 4_000_000_000}))
    with ReviewStore.open(root, now=clock.now) as store:
        stopped = local.run_review(
            store,
            workflow_ref="docrev-v1",
            case_bytes=text_fixture("cases/DC-02.txt"),
            model=ScriptedModel(reply()),
            confirm_local_runtime=False,
            clock=clock,
        )
        for outcome, seconds in ((measured, 30.0), (unknown, None)):
            model_event = event_of(store.list_events(outcome.run_id), "model")
            _review(store, outcome.run_id, model_event.event_id, active_seconds=seconds)
        summary = store.summarize()

    assert stopped.status == "stopped"
    generation = summary["metrics"]["model_generation_s"]
    assert (generation["eligible"], generation["known"], generation["missing"]) == (3, 2, 1)
    assert generation["coverage"] == pytest.approx(2 / 3, abs=1e-4)
    assert generation["sum"] == pytest.approx(6.0)
    assert generation["mean"] == pytest.approx(3.0)
    active = summary["metrics"]["active_operator_s"]
    assert (active["eligible"], active["known"], active["missing"]) == (2, 1, 1)
    assert active["sum"] == pytest.approx(30.0)
    to_policy = summary["metrics"]["end_to_end_to_policy_s"]
    assert (to_policy["eligible"], to_policy["known"], to_policy["missing"]) == (3, 3, 0)
    to_decision = summary["metrics"]["end_to_end_to_decision_s"]
    assert (to_decision["eligible"], to_decision["known"]) == (2, 2)
    assert summary["attempt_status_counts"] == {"returned_valid": 3, "stopped": 1}
    human = [e for e in events_of(root, unknown.run_id) if e.step == "human"][0]
    assert human.record["measurements"]["active_operator_s"] == "unknown"
    assert human.record["measurements"]["model_generation_s"] == "inapplicable"


# --- CR-139: verified nested reads for read-only stores ------------------------------------------
#
# These checks use the shared doubles below over ``checklist_review_readonly.IO``:
# they record which objects were listed, opened, and read, and can make an
# entry look like a reparse point, give it an unrecognized attribute, make its
# identity unavailable, or swap it for another object between being listed and
# being opened. The guide and timeline tests import them.

import dataclasses as _dataclasses  # noqa: E402
import pathlib as _pathlib  # noqa: E402

from triage_core import checklist_review_readonly as readonly  # noqa: E402

REPARSE = 0x400
UNKNOWN = 0x10000000


def _key(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


class IODouble:
    """Deterministic doubles over ``readonly.IO``. Real objects are opened and
    read; the double only observes, or injects the conditions it is told to.

    It also records which folder object each root open reported (``roots``),
    how many content bytes each file delivered (``delivered``), and which
    names the file system was asked to resolve (``looked_up``). It can
    rewrite a folder's listing, its root identity, or a lookup's result on
    chosen calls, or make a file's read fail after a set number of bytes."""

    def __init__(self, monkeypatch):
        io = readonly.IO
        names = ("open_root", "open_child", "identity", "entries", "read", "close", "lookup")
        self._real = {name: getattr(io, name) for name in names if hasattr(io, name)}  # no lookup before 82a4972's fix
        self.looked_up = []
        self._lookup_rewrites = {}
        self.paths = {}
        self.listed = []
        self.opened = []
        self.read = []
        self.attributes = {}
        self.identity_unavailable = set()
        self.before_open = {}
        self.during_read = {}
        self.roots = []
        self.delivered = {}
        self.failed_after = {}
        self._root_handles = set()
        self._listing_rewrites = {}
        self._root_rewrites = {}
        self._read_failures = {}
        self._calls = {}
        for name in self._real:
            monkeypatch.setattr(io, name, getattr(self, f"_{name}"))

    # Configuration
    def mark(self, path, attributes):
        """List ``path`` with these attributes added (for example REPARSE or UNKNOWN)."""
        self.attributes[_key(path)] = attributes

    def unavailable(self, path):
        self.identity_unavailable.add(_key(path))

    def swap_before_open(self, path, action):
        self.before_open[_key(path)] = action

    def rewrite_listing(self, path, rewrite):
        """List the folder ``path`` as ``rewrite(entries, call)``, where
        ``call`` counts this folder's listings from now, starting at 1."""
        self._listing_rewrites[_key(path)] = rewrite
        self._calls[("list", _key(path))] = 0

    def rewrite_root_identity(self, path, rewrite):
        """Report the identity of the root folder ``path`` as
        ``rewrite(identity, call)``, where ``call`` counts root opens of
        ``path`` from now, starting at 1. ``rewrite`` may raise ``OSError``."""
        self._root_rewrites[_key(path)] = rewrite
        self._calls[("root", _key(path))] = 0

    def rewrite_lookup(self, path, rewrite):
        """Report the file-system lookup of the name ``path`` as
        ``rewrite((volume, file_id, final_path), call)``, where ``call``
        counts lookups of ``path`` from now, starting at 1. ``rewrite`` may
        raise ``OSError``."""
        self._lookup_rewrites[_key(path)] = rewrite
        self._calls[("lookup", _key(path))] = 0

    def fail_read(self, path, after_bytes):
        """From now on, deliver ``after_bytes`` bytes of the file ``path``,
        then fail its next read with an I/O error. ``failed_after`` records
        how many bytes had been delivered when it failed."""
        self._read_failures[_key(path)] = [after_bytes, 0]

    # Observations
    def was_read(self, path):
        return _key(path) in {_key(item) for item in self.read}

    def was_listed(self, path):
        return _key(path) in {_key(item) for item in self.listed}

    def read_below(self, folder):
        base = _key(folder) + os.sep
        return [item for item in self.read if _key(item).startswith(base)]

    def bytes_delivered(self, path):
        return self.delivered.get(_key(path), 0)

    def failed_after_bytes(self, path):
        return self.failed_after.get(_key(path))

    def _count(self, kind, path):
        key = (kind, _key(path))
        self._calls[key] = self._calls.get(key, 0) + 1
        return self._calls[key]

    # Doubles
    def _open_root(self, path):
        handle = self._real["open_root"](path)
        self.paths[handle] = path
        self._root_handles.add(handle)
        return handle

    def _open_child(self, parent, parent_path, name, directory):
        path = os.path.join(parent_path, name)
        action = self.before_open.pop(_key(path), None)
        if action is not None:
            action()
        handle = self._real["open_child"](parent, parent_path, name, directory)
        self.paths[handle] = path
        self.opened.append(path)
        return handle

    def _identity(self, handle):
        path = self.paths.get(handle, "")
        if _key(path) in self.identity_unavailable:
            raise OSError("simulated: identity is not available")
        identity = self._real["identity"](handle)
        if handle in self._root_handles:
            self._root_handles.discard(handle)  # the identity read made when the root is opened
            rewrite = self._root_rewrites.get(_key(path))
            if rewrite is not None:
                identity = rewrite(identity, self._count("root", path))
            self.roots.append((path, (identity.volume, identity.file_id)))
        return identity

    def _entries(self, handle):
        path = self.paths.get(handle, "")
        self.listed.append(path)
        found = []
        for entry in self._real["entries"](handle):
            extra = self.attributes.get(_key(os.path.join(path, entry.name)), 0)
            found.append(_dataclasses.replace(entry, attributes=entry.attributes | extra) if extra else entry)
        rewrite = self._listing_rewrites.get(_key(path))
        if rewrite is not None:
            found = rewrite(found, self._count("list", path))
        return found

    def _read(self, handle, size):
        path = self.paths.get(handle, "")
        key = _key(path)
        failure = self._read_failures.get(key)
        if failure is not None:
            limit, given = failure
            if given >= limit:
                del self._read_failures[key]
                self.failed_after[key] = given
                raise OSError("simulated: the read failed part way")
            size = min(size, limit - given)
        data = self._real["read"](handle, size)
        if data:
            if failure is not None:
                failure[1] += len(data)
            self.read.append(path)
            self.delivered[key] = self.delivered.get(key, 0) + len(data)
            action = self.during_read.pop(key, None)
            if action is not None:
                action()
        return data

    def _close(self, handle):
        self.paths.pop(handle, None)
        self._root_handles.discard(handle)
        return self._real["close"](handle)

    def _lookup(self, parent, parent_path, name):
        path = os.path.join(parent_path, name)
        self.looked_up.append(path)
        result = self._real["lookup"](parent, parent_path, name)
        rewrite = self._lookup_rewrites.get(_key(path))
        if rewrite is not None:
            result = rewrite(result, self._count("lookup", path))
        return result


class PathnameReads:
    """Records any read by pathname (``Path.read_bytes``, ``Path.open``,
    ``open``) of a file below ``folder``."""

    def __init__(self, monkeypatch, folder):
        self.base = _key(folder) + os.sep
        self.reads = []
        import builtins

        for owner, name in ((_pathlib.Path, "read_bytes"), (_pathlib.Path, "open"), (builtins, "open")):
            original = getattr(owner, name)

            def wrapper(*args, _original=original, **kwargs):
                if args and not isinstance(args[0], int):
                    try:
                        target = _key(args[0])
                    except TypeError:
                        target = ""
                    if target.startswith(self.base):
                        self.reads.append(target)
                return _original(*args, **kwargs)

            monkeypatch.setattr(owner, name, wrapper)


def _replace_with(path, data):
    """Swap ``path`` for a different file object with other bytes."""
    def action():
        fresh = path.with_name(path.name + ".swap")
        fresh.write_bytes(data)
        os.replace(fresh, path)
    return action


def _artifact_file(root, ref):
    return root / store_module.ARTIFACT_DIR / "sha256" / ref.sha256[:2] / ref.sha256


def test_readonly_artifact_reads_go_through_verified_objects(root, clock, monkeypatch):
    raw = (FIXTURES / "recorded" / "R01_DC-02_slm.txt").read_bytes()
    outcome = run_case(root, clock, model=ScriptedModel(raw.decode("utf-8")))
    output_ref = event_of(events_of(root, outcome.run_id), "model").artifacts["output"]
    double = IODouble(monkeypatch)
    pathname = PathnameReads(monkeypatch, root / store_module.ARTIFACT_DIR)
    with ReviewStore.open_readonly(root) as store:
        output = store.read_artifact(output_ref)
        definition = store.load_definition("docrev-v1")
        templates = [store.read_artifact(definition.artifact(name)) for name in ("system_text", "user_template")]
    assert output.status == "verified" and output.data == raw
    assert hashlib.sha256(output.data).hexdigest() == output_ref.sha256
    assert [read.status for read in templates] == ["verified", "verified"]
    assert templates[1].data == cr.USER_TEMPLATE.encode("utf-8")
    for ref in (output_ref, definition.artifact("system_text"), definition.artifact("user_template")):
        assert double.was_read(_artifact_file(root, ref)), "read from a verified handle"
    assert pathname.reads == [], "no artifact is read by pathname"
    assert double.was_listed(root / store_module.ARTIFACT_DIR / "sha256")


@pytest.mark.parametrize("condition", ["reparse-file", "unknown-attribute", "identity-unavailable", "reparse-folder",
                                       "swapped-file", "changed-while-read"])
def test_a_refused_or_changed_artifact_reads_as_missing_and_its_content_is_never_used(root, clock, monkeypatch,
                                                                                    condition):
    raw = (FIXTURES / "recorded" / "R01_DC-02_slm.txt").read_bytes()
    outcome = run_case(root, clock, model=ScriptedModel(raw.decode("utf-8")))
    ref = event_of(events_of(root, outcome.run_id), "model").artifacts["output"]
    target = _artifact_file(root, ref)
    double = IODouble(monkeypatch)
    if condition == "reparse-file":
        double.mark(target, REPARSE)
    elif condition == "unknown-attribute":
        double.mark(target, UNKNOWN)
    elif condition == "identity-unavailable":
        double.unavailable(target)
    elif condition == "reparse-folder":
        double.mark(target.parent, REPARSE)
    elif condition == "swapped-file":
        double.swap_before_open(target, _replace_with(target, raw))  # same bytes, a different file object
    elif condition == "changed-while-read":
        double.during_read[_key(target)] = lambda: target.open("ab").write(b"!")
    with ReviewStore.open_readonly(root) as store:
        read = store.read_artifact(ref)
    assert read.status == "evidence_missing" and read.data is None
    if condition == "changed-while-read":
        assert double.was_read(target), "the change was seen while the verified file was read"
    else:
        assert not double.was_read(target), "a refused target's content is never read"
    if condition == "reparse-folder":
        assert not double.was_listed(target.parent), "a refused folder is never listed"


def test_missing_and_mismatched_artifacts_keep_their_statuses(root, clock):
    outcome = run_case(root, clock)
    ref = event_of(events_of(root, outcome.run_id), "model").artifacts["output"]
    target = _artifact_file(root, ref)
    original = target.read_bytes()
    target.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    with ReviewStore.open_readonly(root) as store:
        assert store.read_artifact(ref).status == "evidence_digest_mismatch"
    target.unlink()
    with ReviewStore.open_readonly(root) as store:
        assert store.read_artifact(ref).status == "evidence_missing"


def test_writable_store_reads_are_unchanged_and_bypass_the_verified_reader(root, clock, monkeypatch):
    outcome = run_case(root, clock)
    ref = event_of(events_of(root, outcome.run_id), "model").artifacts["output"]
    double = IODouble(monkeypatch)
    with ReviewStore.open(root, now=clock.now) as store:
        assert store.read_artifact(ref).status == "verified"
        assert store.verify_definition_templates(store.load_definition("docrev-v1"))[1] == cr.USER_TEMPLATE
    assert double.read == [] and double.opened == []


def test_readonly_open_binds_a_plain_root_and_database_entry(root, tmp_path, monkeypatch):
    with ReviewStore.open_readonly(root) as store:
        assert store.list_runs() == []
    (tmp_path / "plain-file").write_text("x", encoding="utf-8")
    for absent in (tmp_path / "absent", tmp_path / "plain-file", tmp_path):
        with pytest.raises(StoreError) as raised:
            ReviewStore.open_readonly(absent)
        assert raised.value.reason_code == "store_missing"
    double = IODouble(monkeypatch)
    double.mark(root / store_module.DATABASE_NAME, REPARSE)
    with pytest.raises(StoreError) as raised:
        ReviewStore.open_readonly(root)
    assert raised.value.reason_code == "store_unreadable"
    assert not double.was_read(root / store_module.DATABASE_NAME)


# --- CR-139 corrective grant on f0232cd: closed stores and read phases ---------------------------


def _artifact_io(double, pathname):
    return {"pathname reads": len(pathname.reads), "root opens": len(double.roots), "child opens": len(double.opened),
            "listings": len(double.listed), "content reads": len(double.read)}


NO_ARTIFACT_IO = {"pathname reads": 0, "root opens": 0, "child opens": 0, "listings": 0, "content reads": 0}


@pytest.mark.parametrize("closing", ["explicit-close", "context-manager-exit"])
def test_a_closed_readonly_store_refuses_artifact_reads_with_no_artifact_io(root, clock, monkeypatch, closing):
    raw = (FIXTURES / "recorded" / "R01_DC-02_slm.txt").read_bytes()
    outcome = run_case(root, clock, model=ScriptedModel(raw.decode("utf-8")))
    if closing == "explicit-close":
        store = ReviewStore.open_readonly(root)
        ref = event_of(store.list_events(outcome.run_id), "model").artifacts["output"]
        opened = store.read_artifact(ref)
        store.close()
    else:
        with ReviewStore.open_readonly(root) as store:
            ref = event_of(store.list_events(outcome.run_id), "model").artifacts["output"]
            opened = store.read_artifact(ref)
    assert opened.status == "verified" and opened.data == raw, "while open, the store verified the fixture bytes"

    double = IODouble(monkeypatch)
    pathname = PathnameReads(monkeypatch, root)
    outcomes = []
    for _ in range(2):  # a repeated request fails the same way
        try:
            read = store.read_artifact(ref)
            outcomes.append(f"returned {read.status}")
        except StoreError as exc:
            outcomes.append(f"failed {exc.reason_code}")
            assert str(exc) == "store_closed" and str(root) not in repr(exc), "fixed and path-free"
    io_after_close = _artifact_io(double, pathname)
    assert outcomes == ["failed store_closed"] * 2, f"after {closing}: {outcomes}, artifact I/O {io_after_close}"
    assert io_after_close == NO_ARTIFACT_IO, f"after {closing}: artifact I/O {io_after_close}"


def test_open_stores_keep_their_read_paths(root, clock, monkeypatch):
    raw = (FIXTURES / "recorded" / "R01_DC-02_slm.txt").read_bytes()
    outcome = run_case(root, clock, model=ScriptedModel(raw.decode("utf-8")))
    ref = event_of(events_of(root, outcome.run_id), "model").artifacts["output"]
    target = _artifact_file(root, ref)
    double = IODouble(monkeypatch)
    pathname = PathnameReads(monkeypatch, root / store_module.ARTIFACT_DIR)
    with ReviewStore.open_readonly(root) as store:
        read = store.read_artifact(ref)
    assert read.status == "verified" and read.data == raw
    assert double.bytes_delivered(target) == len(raw) and pathname.reads == [], "read-only: verified handle only"
    double.read.clear()
    with ReviewStore.open(root, now=clock.now) as store:
        read = store.read_artifact(ref)
    assert read.status == "verified" and read.data == raw
    assert double.read == [] and pathname.reads and set(pathname.reads) == {_key(target)}, "writable: by pathname"


@pytest.mark.parametrize("phase", ["refused-before-content", "interrupted-after-two-bytes", "changed-while-read"])
def test_consume_reports_how_far_a_failed_read_got(root, clock, monkeypatch, phase):
    raw = (FIXTURES / "recorded" / "R01_DC-02_slm.txt").read_bytes()
    outcome = run_case(root, clock, model=ScriptedModel(raw.decode("utf-8")))
    target = _artifact_file(root, event_of(events_of(root, outcome.run_id), "model").artifacts["output"])
    double = IODouble(monkeypatch)
    if phase == "refused-before-content":
        double.unavailable(target)
    elif phase == "interrupted-after-two-bytes":
        double.fail_read(target, 2)
    else:
        double.during_read[_key(target)] = lambda: target.open("ab").write(b"!")
    sink = []
    with readonly.Folder.open_root(target.parent) as folder:
        with pytest.raises(Exception) as raised:
            folder.consume(folder.find(target.name), sink.append)
    delivered = sum(map(len, sink))
    kind = {"refused-before-content": "ReadRefused", "interrupted-after-two-bytes": "ReadInterrupted",
            "changed-while-read": "ReadInconsistent"}[phase]
    assert type(raised.value).__name__ == kind, f"{phase}: {type(raised.value).__name__} after {delivered} bytes"
    if phase == "refused-before-content":
        assert delivered == 0
    elif phase == "interrupted-after-two-bytes":
        assert delivered == 2 == double.failed_after_bytes(target)
    else:
        assert delivered >= len(raw), "the whole file was read before the final check failed"
    assert getattr(raised.value, "bytes_read", 0) == delivered == double.bytes_delivered(target)


# --- CR-139 corrective grant on 82a4972: Windows filenames --------------------------------------
#
# Two ordinary fixtures in the disposable store, opened through the normal
# read-only entry point. Windows (NTFS) keeps ``Maße.txt`` and ``Masse.txt`` as
# two files even though ``str.casefold`` maps both to ``masse.txt``, and its
# case-insensitive lookup resolves ``checklist_review.sqlite3`` to a database
# stored as ``CHECKLIST_REVIEW.SQLITE3``. The guide checks are in
# ``test_checklist_review_guide_tk``.

SHARP_S_NAME = "Maße.txt"
DOUBLE_S_NAME = "Masse.txt"
STORED_DATABASE_SPELLING = "CHECKLIST_REVIEW.SQLITE3"


def write_folding_pair(folder):
    """Write ``Maße.txt`` and ``Masse.txt`` with different bytes and confirm
    that the file system keeps them as two files. Returns their SHA-256s."""
    contents = {SHARP_S_NAME: b"fixture: sharp s\n", DOUBLE_S_NAME: b"fixture: double s\n"}
    for name, data in contents.items():
        (folder / name).write_bytes(data)
    listed = sorted(name for name in os.listdir(folder) if name in contents)
    assert SHARP_S_NAME.casefold() == DOUBLE_S_NAME.casefold(), "the pair is equal under casefold"
    assert listed == sorted(contents), f"the file system lists both native names: {listed!r}"
    assert os.stat(folder / SHARP_S_NAME).st_ino != os.stat(folder / DOUBLE_S_NAME).st_ino, "two file identities"
    for name, data in contents.items():
        assert (folder / name).read_bytes() == data, f"{name} kept its own bytes"
    return {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}


def store_database_under_stored_spelling(folder):
    """Rename a closed store's database to ``CHECKLIST_REVIEW.SQLITE3`` and
    confirm that the canonical name resolves to that same file."""
    os.rename(folder / store_module.DATABASE_NAME, folder / STORED_DATABASE_SPELLING)
    listed = [name for name in os.listdir(folder) if name.lower() == store_module.DATABASE_NAME]
    assert listed == [STORED_DATABASE_SPELLING], f"stored spelling {listed!r}"
    if not (folder / store_module.DATABASE_NAME).exists():
        pytest.skip("case-sensitive fixture folder: checklist_review.sqlite3 does not name CHECKLIST_REVIEW.SQLITE3")
    assert os.path.samefile(folder / store_module.DATABASE_NAME, folder / STORED_DATABASE_SPELLING)


def test_readonly_store_opens_with_two_files_that_only_casefold_would_merge(root, clock, monkeypatch):
    raw = (FIXTURES / "recorded" / "R01_DC-02_slm.txt").read_bytes()
    outcome = run_case(root, clock, model=ScriptedModel(raw.decode("utf-8")))
    digests = write_folding_pair(root)
    double = IODouble(monkeypatch)
    try:
        store = ReviewStore.open_readonly(root)
    except StoreError as exc:
        pytest.fail(f"open_readonly refused the store holding {SHARP_S_NAME!r} and {DOUBLE_S_NAME!r}: {exc}")
    with store:
        assert [run.run_id for run in store.list_runs()] == [outcome.run_id]
        read = store.read_artifact(event_of(store.list_events(outcome.run_id), "model").artifacts["output"])
    assert read.status == "verified" and read.data == raw, "nested evidence still reads through verified files"

    with readonly.Folder.open_root(root) as folder:
        listed = {entry.name: entry for entry in folder.entries()}
        assert {SHARP_S_NAME, DOUBLE_S_NAME} <= set(listed), "both native names are listed"
        assert listed[SHARP_S_NAME].file_id != listed[DOUBLE_S_NAME].file_id
        for name in (SHARP_S_NAME, DOUBLE_S_NAME):
            entry = folder.find(name)
            assert (entry.name, entry.file_id) == (name, listed[name].file_id), f"{name} finds its own entry"
            assert hashlib.sha256(folder.read_file(entry)).hexdigest() == digests[name]
    assert double.looked_up == [], "exact native names need no file-system lookup"


def test_readonly_store_opens_the_database_under_its_stored_spelling(root, clock, monkeypatch):
    raw = (FIXTURES / "recorded" / "R01_DC-02_slm.txt").read_bytes()
    outcome = run_case(root, clock, model=ScriptedModel(raw.decode("utf-8")))
    store_database_under_stored_spelling(root)
    before = sorted(os.listdir(root))
    double = IODouble(monkeypatch)
    with ReviewStore.open_readonly(root) as store:
        assert [run.run_id for run in store.list_runs()] == [outcome.run_id]
        read = store.read_artifact(event_of(store.list_events(outcome.run_id), "model").artifacts["output"])
    assert read.status == "verified" and read.data == raw
    assert sorted(os.listdir(root)) == before, "nothing created or renamed, and the stored spelling is kept"
    with readonly.Folder.open_root(root) as folder:
        entry = folder.find(store_module.DATABASE_NAME)
        assert entry.name == STORED_DATABASE_SPELLING and entry.plain_file, "the entry the store opens"
    assert [os.path.basename(path) for path in double.looked_up] == [store_module.DATABASE_NAME] * 2, \
        "only the canonical database name needed the file system's lookup: once by the store, once above"


def _drop_stored_spelling(entries, call):
    return [entry for entry in entries if entry.name != STORED_DATABASE_SPELLING]


def _unverifiable_lookup(result, call):
    raise OSError("simulated: the lookup cannot be completed")


def _lookup_on_another_volume(result, call):
    volume, file_id, final = result
    return volume ^ 1, file_id, final


@pytest.mark.parametrize(("condition", "code"), [
    ("lookup-unverifiable", "store_unreadable"),
    ("lookup-on-another-volume", "store_unreadable"),
    ("resolves-to-an-unlisted-object", "store_missing"),
    ("stored-spelling-is-a-folder", "store_missing"),
    ("no-database", "store_missing"),
])
def test_a_database_lookup_that_cannot_be_tied_to_a_listed_file_fails_closed(root, monkeypatch, condition, code):
    store_database_under_stored_spelling(root)
    double = IODouble(monkeypatch)
    if condition == "lookup-unverifiable":
        double.rewrite_lookup(root / store_module.DATABASE_NAME, _unverifiable_lookup)
    elif condition == "lookup-on-another-volume":
        double.rewrite_lookup(root / store_module.DATABASE_NAME, _lookup_on_another_volume)
    elif condition == "resolves-to-an-unlisted-object":
        double.rewrite_listing(root, _drop_stored_spelling)
    elif condition == "stored-spelling-is-a-folder":
        os.rename(root / STORED_DATABASE_SPELLING, root / "moved-aside.sqlite3")
        (root / STORED_DATABASE_SPELLING).mkdir()
    else:
        (root / STORED_DATABASE_SPELLING).unlink()
    with pytest.raises(StoreError) as raised:
        ReviewStore.open_readonly(root)
    assert raised.value.reason_code == code, f"{condition}: {raised.value.reason_code}"
    assert not double.was_read(root / STORED_DATABASE_SPELLING)
