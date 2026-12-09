"""CR-139 headless checks for the checklist-review action timeline.

Every store here is disposable and built offline with the real CR-138 runner
and store, the pinned case and recorded-reply fixtures, and a stubbed model
boundary that performs no I/O. Nothing is read from or copied out of a private
store.
"""

import ast
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import types
import uuid
from pathlib import Path

import pytest

import triage_core
from triage_core import checklist_review as cr
from triage_core import checklist_review_cli as cli
from triage_core import checklist_review_local as local
from triage_core import checklist_review_store as store_module
from triage_core import checklist_review_timeline as tl
from triage_core import tc_cli
from triage_core.checklist_review_store import ReviewStore, RunInfo, StoreError

PROJECT_ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures" / "checklist_review"
TIMELINE_MODULES = (
    PROJECT_ROOT / "triage_core" / "checklist_review_timeline.py",
    PROJECT_ROOT / "triage_core" / "checklist_review_timeline_tk.py",
)
WORKFLOW = "docrev-v1"
MODEL_TAG = "qwen3.5:4b"
MODEL_DIGEST = "d8b0f5e9760cd1682034f292d7ef72ec46f432149be0df7574bf2d6e92e38c04"

# Saved runs the fixtures stand in for (recorded in CR-138; used only as labels).
DC02_RUN = "62866263-2842-4e85-acd2-2e681fadb0fa"
DC03_STOP_RUN = "a64e0a30-08ba-43e6-acc1-658575f309c9"
DC03_OK_RUN = "4d16a147-b49b-4ce4-b3ff-fd2f620f8618"

SEALED_REPLY = (FIXTURES / "recorded" / "R01_DC-02_slm.txt").read_bytes().decode("utf-8")
SEALED_REASON = (
    "The controlling source contains an entry for Document ID EQ-INV-07 but only for Revision 2, "
    "while the work product specifies Revision 4."
)
NOTE_SENTINEL = "SENTINEL-NOTE-5c1d: fixture rationale, the register has no row for the reviewed document."
CASE_SENTINEL = "EQUIPMENT INVENTORY: SURVEY VEHICLE 3 KIT"
NO_HEADER_REPLY = json.dumps(
    {
        "case_id": "DC-02",
        "finding": "insufficient evidence",
        "cited_lines": ["S1.L03", "S1.L04"],
        "reason": "SENTINEL-MODEL-TL02V: no register row names the reviewed document.",
    }
)
TL03OK_REPLY = json.dumps(
    {
        "case_id": "DC-03",
        "finding": "match",
        "cited_lines": ["WP.L02", "WP.L03", "S1.L04"],
        "reason": "SENTINEL-MODEL-TL03OK: the register approves the reviewed revision.",
    }
)
TL02_CITES = ("WP.L02", "WP.L03", "S1.L03", "S1.L04", "S1.L05")
TL02_STAGES = (
    "Attempt start",
    "Rule result",
    "Model preflight",
    "Model request prepared",
    "Model result",
    "Policy result",
    "Attempt end",
    "Human assessment",
)


# --- Offline fixtures ---------------------------------------------------------


class OfflineModel:
    """Stub of the model boundary with live origin and no I/O."""

    origin = "live"

    def __init__(self, reply, *, label, refers_to, preflight=None):
        self.reply = reply
        self.label = label
        self.refers_to = refers_to
        self._preflight = preflight
        self.chats = 0

    def preflight(self, tag, expected_digest):
        if self._preflight is not None:
            return self._preflight
        return local.PreflightResult("ok", None, "observed", tag, expected_digest)

    def chat(self, body):
        self.chats += 1
        return local.ChatResult("completed", None, self.reply, dict(local.UNKNOWN_RUNTIME))


def case_bytes(name: str) -> bytes:
    return (FIXTURES / "cases" / f"{name}.txt").read_bytes().replace(b"\r\n", b"\n")


def new_store(path: Path) -> Path:
    with ReviewStore.create(path) as store:
        store.save_definition(WORKFLOW, model_tag=MODEL_TAG, model_digest=MODEL_DIGEST)
    return path


def add_run(store_path: Path, case: str, model, *, confirm: bool = True) -> dict:
    with ReviewStore.open(store_path) as store:
        outcome = local.run_review(
            store, workflow_ref=WORKFLOW, case_bytes=case_bytes(case), model=model, confirm_local_runtime=confirm
        )
        events = store.list_events(outcome.run_id)
    return {
        "run_id": outcome.run_id,
        "outcome": outcome,
        "events": {(event.step, event.kind): event for event in events},
        "ids": [event.event_id for event in events],
    }


def add_review(store_path: Path, run_id: str, target: str, *, supersedes=None, note: str = NOTE_SENTINEL):
    with ReviewStore.open(store_path) as store:
        return store.record_human_assessment(
            run_id,
            item_id=cr.ITEM_ID,
            target_event_id=target,
            finding=cr.INSUFFICIENT,
            disposition="revised",
            label_assessment="correct",
            evidence_assessment="unsupported",
            cited_labels=TL02_CITES,
            reason_code="no_matching_document",
            supersedes_event_id=supersedes,
            note_bytes=note.encode("utf-8"),
        )


def build_tl02(root: Path, *, reply: str = SEALED_REPLY, superseding: int = 0, name: str = "tl02-store") -> dict:
    """TL-02: DC-02 with the sealed reply and a linked human correction.

    With ``superseding`` > 0 this is TL-02S: that many later reviews, each
    superseding the previous one."""
    store = new_store(root / name)
    model = OfflineModel(reply, label="offline fixture TL-02", refers_to=DC02_RUN)
    run = add_run(store, "DC-02", model)
    target = run["events"][("model", "result")]
    humans = [add_review(store, run["run_id"], target.event_id)]
    for number in range(superseding):
        humans.append(
            add_review(
                store,
                run["run_id"],
                target.event_id,
                supersedes=humans[-1].event_id,
                note=f"Fixture superseding review {number + 1}.",
            )
        )
    return {"store": store, "run_id": run["run_id"], "events": run["events"], "model": target, "humans": humans}


def build_tl03(root: Path) -> dict:
    """TL-03S (DC-03 preflight stop) and TL-03OK (later successful DC-03) in one store."""
    store = new_store(root / "tl03-store")
    stop_model = OfflineModel(
        None,
        label="offline fixture TL-03S",
        refers_to=DC03_STOP_RUN,
        preflight=local.PreflightResult("stopped", "tags_invalid_response", "observed"),
    )
    stop = add_run(store, "DC-03", stop_model)
    ok = add_run(store, "DC-03", OfflineModel(TL03OK_REPLY, label="offline fixture TL-03OK", refers_to=DC03_OK_RUN))
    return {"store": store, "stop": stop, "ok": ok, "stop_model": stop_model}


def artifact_path(store: Path, digest: str) -> Path:
    return store / "artifacts" / "sha256" / digest[:2] / digest


def store_snapshot(root: Path) -> tuple:
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            files[path.relative_to(root).as_posix()] = (
                stat.st_size,
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    directories = sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_dir())
    return files, directories


def tc(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["tc", *[str(item) for item in argv]])
    try:
        tc_cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    return code, out, err


def child_env(*extra_paths) -> dict:
    env = dict(os.environ)
    paths = [str(path) for path in extra_paths] + [str(PROJECT_ROOT)]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_child(argv, *, cwd, extra_paths=()):
    return subprocess.run(
        [sys.executable, *[str(item) for item in argv]],
        cwd=cwd,
        env=child_env(*extra_paths),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


@pytest.fixture
def tl02(tmp_path):
    return build_tl02(tmp_path)


@pytest.fixture
def tl03(tmp_path):
    return build_tl03(tmp_path)


@pytest.fixture
def connection_attempts(monkeypatch):
    """Count every connection attempt, then refuse it, so a caught error
    inside the code under test still fails the check."""
    attempts = []

    def refuse(name):
        def hook(*args, **kwargs):
            attempts.append(name)
            raise OSError("connection attempt blocked by test")

        return hook

    monkeypatch.setattr(http.client.HTTPConnection, "connect", refuse("HTTPConnection.connect"))
    monkeypatch.setattr(socket, "create_connection", refuse("socket.create_connection"))
    monkeypatch.setattr(socket.socket, "connect", refuse("socket.socket.connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", refuse("socket.socket.connect_ex"))
    return attempts


@pytest.fixture
def no_store_writes(monkeypatch):
    """Fail if any store mutation or model path is reached."""

    def forbidden(name):
        def hook(*args, **kwargs):
            raise AssertionError(f"timeline reached {name}")

        return hook

    for name in ("create", "open", "save_definition", "begin_run", "append_event", "record_human_assessment"):
        monkeypatch.setattr(ReviewStore, name, forbidden(f"ReviewStore.{name}"))
    monkeypatch.setattr(local, "run_review", forbidden("run_review"))
    monkeypatch.setattr(local.ReviewModel, "__init__", forbidden("ReviewModel"))


@pytest.fixture
def launches(monkeypatch):
    """Replace the window launcher; record what the CLI would display."""
    calls = []

    def fake_launch(snapshot, navigator, **_actions):
        calls.append((snapshot, navigator))
        return 0

    try:
        import triage_core.checklist_review_timeline_tk as window
    except ImportError:  # no tkinter in this interpreter: stand in for the window module
        window = types.ModuleType("triage_core.checklist_review_timeline_tk")
        monkeypatch.setitem(sys.modules, window.__name__, window)
        monkeypatch.setattr(triage_core, "checklist_review_timeline_tk", window, raising=False)
    monkeypatch.setattr(window, "launch", fake_launch, raising=False)
    return calls


def rows_by_stage(timeline) -> dict:
    return {row.stage: row for row in timeline.rows}


# --- TL-02: original model result and linked human correction -----------------


def test_tl02_shows_every_saved_event_in_seq_order_with_advisory_and_human_rows_apart(tl02):
    snapshot = tl.load_snapshot(tl02["store"])
    timeline = snapshot.timeline(tl02["run_id"])

    assert [row.stage for row in timeline.rows] == list(TL02_STAGES)
    assert [row.seq for row in timeline.rows] == list(range(1, 9))
    with ReviewStore.open_readonly(tl02["store"]) as store:
        saved = [event.event_id for event in store.list_events(tl02["run_id"])]
    assert [row.event_id for row in timeline.rows] == saved

    stages = rows_by_stage(timeline)
    for stage in ("Attempt start", "Model preflight", "Model request prepared", "Attempt end"):
        assert stages[stage].scope == "Run"
        assert stages[stage].category == "Run step"
    for stage in ("Rule result", "Model result"):
        assert stages[stage].scope == "Item"
        assert stages[stage].category == "Component result (advisory)"
        assert "insufficient evidence" in stages[stage].outcome
    assert stages["Policy result"].category == "Policy result (advisory)"
    assert "insufficient evidence" in stages["Policy result"].outcome
    assert stages["Rule result"].actor == f"Rule {cr.RULE_ID}"
    assert stages["Model result"].actor == f"Model {MODEL_TAG}"
    assert stages["Policy result"].actor == f"Policy {cr.POLICY_ID}"

    human = stages["Human assessment"]
    assert human.category == "Human decision"
    assert human.actor == "Human reviewer"
    for text in ("insufficient evidence", "revised (explanation)", "label correct", "evidence unsupported", "current"):
        assert text in human.outcome
    assert [(link.label, link.event_id, link.in_run) for link in human.links] == [
        ("Based on", tl02["model"].event_id, True)
    ]
    assert timeline.default_focus(cr.ITEM_ID) == human.event_id
    assert timeline.decision.source == "human"
    assert timeline.decision.based_on == tl02["model"].event_id


def test_tl02_model_details_show_header_whole_register_uncited_row_and_labelled_model_text(tl02):
    timeline = tl.load_snapshot(tl02["store"]).timeline(tl02["run_id"])
    details = timeline.details_for(tl02["model"].event_id)
    text = details.text()
    case = cr.parse_case(case_bytes("DC-02"))

    for label in ("WP.L02", "WP.L03"):
        assert f"{label}  {case.line(label).text}" in text
    register = [line.label for line in case.lines_with_prefix("S1")]
    positions = [text.index(f"{label}  {case.line(label).text}") for label in register]
    assert positions == sorted(positions)
    for label in ("S1.L03", "S1.L04", "S1.L05"):
        assert case.line(label).text.split("|")[1].strip() != "EQ-INV-07"
    assert "Rows whose Document ID is EQ-INV-07: none" in text
    assert f"Reason (model text, not verified by the rule): {SEALED_REASON}" in text
    assert "Controlling-register rows not cited by the model: S1.L05" in text
    assert details.gaps == {"case": "verified", "output": "verified"}
    assert all(section.private for section in details.sections if CASE_SENTINEL in "\n".join(section.lines))
    assert all(section.private for section in details.sections if SEALED_REASON in "\n".join(section.lines))
    assert details.command == (
        f"tc checklist-review --store <store> timeline --run {tl02['run_id']} --item {cr.ITEM_ID}"
        f" --event {tl02['model'].event_id}"
    )

    policy = tl02["events"][("policy", "result")]
    policy_details = timeline.details_for(policy.event_id)
    assert [(link.label, link.event_id) for link in policy_details.links] == [
        ("Rule result", tl02["events"][("rule", "result")].event_id),
        ("Model result", tl02["model"].event_id),
    ]


def test_tl02_variant_citing_only_register_lines_still_shows_header_and_whole_register(tmp_path):
    variant = build_tl02(tmp_path, reply=NO_HEADER_REPLY, name="tl02-variant-store")
    assert list(variant["model"].record["cited_labels"]) == ["S1.L03", "S1.L04"]
    timeline = tl.load_snapshot(variant["store"]).timeline(variant["run_id"])
    text = timeline.details_for(variant["model"].event_id).text()
    case = cr.parse_case(case_bytes("DC-02"))

    for label in ("WP.L02", "WP.L03"):
        assert f"{label}  {case.line(label).text}" in text
        assert f"[cited] {label}" not in text
    for label in [line.label for line in case.lines_with_prefix("S1")]:
        assert f"{label}  {case.line(label).text}" in text
    assert "[cited] S1.L03" in text and "[cited] S1.L04" in text
    assert "Controlling-register rows not cited by the model: S1.L05" in text
    human = rows_by_stage(timeline)["Human assessment"]
    assert [(link.label, link.event_id) for link in human.links] == [("Based on", variant["model"].event_id)]


def test_original_model_event_and_human_correction_stay_distinct_and_unchanged(tmp_path):
    store = new_store(tmp_path / "store")
    run = add_run(store, "DC-02", OfflineModel(SEALED_REPLY, label="offline fixture TL-02", refers_to=DC02_RUN))
    model = run["events"][("model", "result")]
    output_digest = model.artifacts["output"].sha256
    human = add_review(store, run["run_id"], model.event_id)

    timeline = tl.load_snapshot(store).timeline(run["run_id"])
    assert human.event_id != model.event_id
    assert timeline.row(model.event_id).stage == "Model result"
    assert timeline.row(human.event_id).stage == "Human assessment"
    with ReviewStore.open_readonly(store) as opened:
        reread = {event.event_id: event for event in opened.list_events(run["run_id"])}
    assert dict(reread[model.event_id].record) == dict(model.record)
    assert reread[model.event_id].artifacts["output"].sha256 == output_digest
    assert hashlib.sha256(artifact_path(store, output_digest).read_bytes()).hexdigest() == output_digest


# --- TL-03S and TL-03OK: preflight stop and a separate later run -----------------


def test_tl03s_shows_rule_selectable_preflight_stop_and_unreached_stages(tl03):
    timeline = tl.load_snapshot(tl03["store"]).timeline(tl03["stop"]["run_id"])
    assert tl03["stop_model"].chats == 0
    assert [row.stage for row in timeline.rows] == ["Attempt start", "Rule result", "Model preflight", "Attempt end"]

    rule = rows_by_stage(timeline)["Rule result"]
    assert rule.outcome.startswith("match")
    assert "cites WP.L02 WP.L03 S1.L04" in rule.outcome
    rule_text = timeline.details_for(rule.event_id).text()
    case = cr.parse_case(case_bytes("DC-03"))
    for label in ("WP.L02", "WP.L03", "S1.L04"):
        assert f"[cited] {label}  {case.line(label).text}" in rule_text

    preflight = rows_by_stage(timeline)["Model preflight"]
    assert preflight.event_id == tl03["stop"]["events"][("model", "preflight")].event_id
    assert preflight.scope == "Run"
    assert preflight.item_id is None
    assert "stopped" in preflight.outcome and "tags_invalid_response" in preflight.outcome
    assert timeline.default_focus(cr.ITEM_ID) == preflight.event_id
    details = timeline.details_for(preflight.event_id).text()
    assert f"Expected tag: {MODEL_TAG}" in details
    assert f"Expected digest: {MODEL_DIGEST}" in details
    assert "Observed tag: none observed" in details
    assert "Observed digest: none observed" in details
    assert "Saved reason: tags_invalid_response" in details

    end = rows_by_stage(timeline)["Attempt end"]
    assert "stopped" in end.outcome and "stage preflight" in end.outcome
    end_text = timeline.details_for(end.event_id).text()
    for stage in ("Model request", "Model result", "Policy result"):
        assert f"{stage}: not reached" in end_text
    for stage in ("Attempt start", "Rule result", "Model preflight"):
        assert f"{stage}: reached" in end_text

    assert timeline.decision.source == "attempt"
    assert timeline.decision.text.startswith("none")
    for text in ("stopped", "tags_invalid_response", "preflight"):
        assert text in timeline.decision.text
    assert not [row for row in timeline.rows if row.step == "human"]


def test_tl03ok_is_a_separate_run_whose_rows_never_enter_the_stop_timeline(tl03):
    snapshot = tl.load_snapshot(tl03["store"])
    assert [summary.run_id for summary in snapshot.runs] == [tl03["stop"]["run_id"], tl03["ok"]["run_id"]]
    stop = snapshot.timeline(tl03["stop"]["run_id"])
    ok = snapshot.timeline(tl03["ok"]["run_id"])
    assert not {row.event_id for row in stop.rows} & set(tl03["ok"]["ids"])
    assert [row.event_id for row in ok.rows] == tl03["ok"]["ids"]
    assert "offline fixture TL-03S" in snapshot.runs[0].origin_text
    assert "offline fixture TL-03OK" in snapshot.runs[1].origin_text
    assert ok.decision.source == "policy"
    assert ok.default_focus(cr.ITEM_ID) == tl03["ok"]["events"][("policy", "result")].event_id
    with pytest.raises(cr.ChecklistReviewError) as caught:
        stop.row(tl03["ok"]["events"][("model", "result")].event_id)
    assert caught.value.reason_code == "timeline_event_unknown"


# --- TL-02G: evidence gaps keep IDs, links, and the decision ----------------------


def test_tl02g_gaps_match_render_evidence_and_keep_ids_links_and_decision(tl02, tmp_path):
    damaged = tmp_path / "tl02g-store"
    shutil.copytree(tl02["store"], damaged)
    case_digest = hashlib.sha256(case_bytes("DC-02")).hexdigest()
    output_digest = tl02["model"].artifacts["output"].sha256
    note_digest = tl02["humans"][0].artifacts["note"].sha256
    artifact_path(damaged, case_digest).unlink()
    output = artifact_path(damaged, output_digest)
    data = bytearray(output.read_bytes())
    data[0] ^= 0x01
    output.write_bytes(bytes(data))
    artifact_path(damaged, note_digest).unlink()

    timeline = tl.load_snapshot(damaged).timeline(tl02["run_id"])
    original = tl.load_snapshot(tl02["store"]).timeline(tl02["run_id"])
    assert [row.key() for row in timeline.rows] == [row.key() for row in original.rows]
    started = timeline.details_for(timeline.rows[0].event_id)
    model = timeline.details_for(tl02["model"].event_id)
    human = timeline.details_for(tl02["humans"][0].event_id)
    assert started.gaps == {"case": "evidence_missing"}
    assert model.gaps == {"case": "evidence_missing", "output": "evidence_digest_mismatch"}
    assert human.gaps == {"case": "evidence_missing", "note": "evidence_missing"}
    assert [(link.label, link.event_id) for link in human.links] == [("Based on", tl02["model"].event_id)]
    assert tl02["humans"][0].event_id in timeline.decision.text
    assert "Case lines unavailable: evidence_missing" in model.text()
    assert SEALED_REASON not in model.text()
    assert NOTE_SENTINEL not in human.text()

    with ReviewStore.open_readonly(damaged) as store:
        printed = "\n".join(cli.render_evidence(store, store.project_run(tl02["run_id"]), cr.ITEM_ID))
    assert f"[{started.gaps['case']}]" in printed.splitlines()[4]
    assert f"Output: [{model.gaps['output']}]" in printed
    assert f"Note: [{human.gaps['note']}]" in printed


# --- Incomplete saved records --------------------------------------------------------


def build_policy_without_evidence_status(root: Path, monkeypatch) -> dict:
    """Seven-event schema-1 run whose effective policy result has no ``evidence_status``."""
    original = cr.PolicyResult.to_metadata

    def without_evidence_status(self):
        data = original(self)
        del data["evidence_status"]
        return data

    store = new_store(root / "policy-gap-store")
    with monkeypatch.context() as patch:
        patch.setattr(cr.PolicyResult, "to_metadata", without_evidence_status)
        run = add_run(store, "DC-02", OfflineModel(SEALED_REPLY, label="offline fixture TL-02P", refers_to=DC02_RUN))
    return {"store": store, **run}


def build_stop_without_stage_history(root: Path, monkeypatch) -> dict:
    """Four-event preflight stop whose attempt end has no ``stages_reached``."""
    original = ReviewStore.append_event

    def without_stage_history(self, run_id, **kwargs):
        if (kwargs.get("step"), kwargs.get("kind")) == ("attempt", "finished"):
            kwargs["record"] = {key: value for key, value in kwargs["record"].items() if key != "stages_reached"}
        return original(self, run_id, **kwargs)

    store = new_store(root / "stage-gap-store")
    model = OfflineModel(
        None,
        label="offline fixture TL-03H",
        refers_to=DC03_STOP_RUN,
        preflight=local.PreflightResult("stopped", "tags_invalid_response", "observed"),
    )
    with monkeypatch.context() as patch:
        patch.setattr(ReviewStore, "append_event", without_stage_history)
        run = add_run(store, "DC-03", model)
    return {"store": store, **run}


def test_policy_result_missing_its_evidence_assessment_opens_and_reads_unknown(tmp_path, monkeypatch, capsys):
    fixture = build_policy_without_evidence_status(tmp_path, monkeypatch)
    policy = fixture["events"][("policy", "result")]
    rule = fixture["events"][("rule", "result")].event_id
    model = fixture["events"][("model", "result")].event_id
    assert len(fixture["ids"]) == 7
    assert "evidence_status" not in policy.record
    with ReviewStore.open_readonly(fixture["store"]) as store:
        with pytest.raises(KeyError):
            store.project_run(fixture["run_id"])

    snapshot = tl.load_snapshot(fixture["store"])
    assert [summary.error for summary in snapshot.runs] == [None]
    assert snapshot.runs[0].decision_brief == "policy insufficient evidence"
    timeline = snapshot.timeline(fixture["run_id"])
    assert [row.event_id for row in timeline.rows] == fixture["ids"]
    assert [row.stage for row in timeline.rows] == list(TL02_STAGES[:7])
    for row in timeline.rows:
        assert timeline.details_for(row.event_id).row == row

    assert timeline.row(policy.event_id).outcome == "insufficient evidence; agreed; evidence unknown"
    details = timeline.details_for(policy.event_id)
    assert "Evidence status: unknown" in details.text()
    assert [(link.label, link.event_id, link.in_run) for link in details.links] == [
        ("Rule result", rule, True),
        ("Model result", model, True),
    ]
    assert timeline.decision.source == "policy"
    assert timeline.decision.event_id == policy.event_id
    assert "evidence unknown" in timeline.decision.text
    assert timeline.default_focus(cr.ITEM_ID) == policy.event_id

    nav = tl.Navigator.enter(snapshot, run_id=fixture["run_id"], item_id=cr.ITEM_ID)
    nav.open_details(policy.event_id, 0.0)
    nav.follow(rule)
    assert nav.shown_details == rule
    nav.details_back()
    nav.follow(model)
    assert nav.shown_details == model
    assert nav.close_details() == (policy.event_id, 0.0)

    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", fixture["store"], "timeline", "--run",
                        fixture["run_id"], "--item", cr.ITEM_ID, "--list")
    assert code == 0, err
    assert "evidence unknown" in out
    assert f"links: rule result {rule}; model result {model}" in out


def test_stop_missing_its_stage_history_reads_unknown_and_keeps_rule_and_preflight(tmp_path, monkeypatch, tl03,
                                                                                   capsys):
    fixture = build_stop_without_stage_history(tmp_path, monkeypatch)
    finished = fixture["events"][("attempt", "finished")]
    assert "stages_reached" not in finished.record
    assert finished.record["stage"] == "preflight"
    assert len(fixture["ids"]) == 4

    timeline = tl.load_snapshot(fixture["store"]).timeline(fixture["run_id"])
    assert [row.event_id for row in timeline.rows] == fixture["ids"]
    assert [row.stage for row in timeline.rows] == ["Attempt start", "Rule result", "Model preflight", "Attempt end"]
    rule = timeline.row(fixture["events"][("rule", "result")].event_id)
    assert rule.outcome.startswith("match") and "cites WP.L02 WP.L03 S1.L04" in rule.outcome
    preflight = timeline.row(fixture["events"][("model", "preflight")].event_id)
    assert "tags_invalid_response" in preflight.outcome
    assert timeline.default_focus(cr.ITEM_ID) == preflight.event_id

    end = timeline.details_for(finished.event_id).text()
    assert "Stage: preflight" in end
    assert "Stages reached: unknown" in end
    assert "not reached" not in end
    for _, label in tl.PIPELINE:
        assert f"{label}: unknown" in end
    assert "Stages reached: unknown" in timeline.facts

    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", fixture["store"], "timeline", "--run",
                        fixture["run_id"], "--item", cr.ITEM_ID, "--list")
    assert code == 0, err
    assert "Stages reached: unknown" in out

    intact = tl.load_snapshot(tl03["store"]).timeline(tl03["stop"]["run_id"])
    intact_end = intact.details_for(tl03["stop"]["events"][("attempt", "finished")].event_id).text()
    assert "Stages reached: attempt rule preflight" in intact_end
    for stage in ("Model request", "Model result", "Policy result"):
        assert f"{stage}: not reached" in intact_end
    assert "Stages reached: attempt rule preflight" in intact.facts


def build_malformed_store(root: Path) -> dict:
    """One run whose first saved event is ``rule/result`` (no attempt start),
    then one intact run, in a disposable schema-1 store."""
    store = new_store(root / "malformed-store")
    with ReviewStore.open(store) as opened:
        definition = opened.load_definition(WORKFLOW)
        rule = cr.apply_rule(cr.parse_case(case_bytes("DC-03")))
        bad_run = RunInfo(
            str(uuid.uuid4()), definition.ref, definition.digest, "live", store_module._stamp(store_module._utc_now())
        )
        bad = opened._append(
            bad_run.run_id,
            step="rule",
            kind="result",
            status=rule.status,
            item_id=cr.ITEM_ID,
            reason_code=rule.reason_code,
            record=rule.to_metadata(),
            new_run=bad_run,
        )
    intact = add_run(store, "DC-03", OfflineModel(TL03OK_REPLY, label="offline fixture TL-03OK", refers_to=DC03_OK_RUN))
    with ReviewStore.open_readonly(store) as opened:
        assert [run.run_id for run in opened.list_runs()] == [bad_run.run_id, intact["run_id"]]
    return {"store": store, "bad_run": bad_run.run_id, "bad_event": bad.event_id, "intact": intact}


def build_interrupted_run(root: Path, monkeypatch) -> dict:
    """Attempt start, rule result, and model preflight saved, then the store
    closed before any ``attempt/finished`` event."""
    store = new_store(root / "interrupted-store")
    model = OfflineModel(TL03OK_REPLY, label="offline fixture TL-03I", refers_to=None)

    def interrupt(**kwargs):
        raise RuntimeError("simulated interruption before the model request")

    with monkeypatch.context() as patch:
        patch.setattr(cr, "build_chat_request", interrupt)
        with ReviewStore.open(store) as opened:
            with pytest.raises(RuntimeError):
                local.run_review(
                    opened, workflow_ref=WORKFLOW, case_bytes=case_bytes("DC-03"), model=model,
                    confirm_local_runtime=True,
                )
    assert model.chats == 0
    with ReviewStore.open_readonly(store) as opened:
        [run] = opened.list_runs()
        events = opened.list_events(run.run_id)
    return {
        "store": store,
        "run_id": run.run_id,
        "events": {(event.step, event.kind): event for event in events},
        "ids": [event.event_id for event in events],
    }


def test_malformed_run_reads_store_unreadable_and_leaves_the_intact_run_openable(tmp_path, launches, monkeypatch,
                                                                                 capsys):
    fixture = build_malformed_store(tmp_path)
    store, bad, intact = fixture["store"], fixture["bad_run"], fixture["intact"]["run_id"]
    with ReviewStore.open_readonly(store) as opened:
        with pytest.raises(StoreError) as internal:
            opened.project_run(bad)
    assert internal.value.reason_code == "run_incomplete"

    snapshot = tl.load_snapshot(store)
    assert {summary.run_id: summary.error for summary in snapshot.runs} == {bad: "store_unreadable", intact: None}
    with pytest.raises(cr.ChecklistReviewError) as caught:
        snapshot.timeline(bad)
    assert caught.value.reason_code == "store_unreadable"
    with pytest.raises(cr.ChecklistReviewError) as caught:
        tl.Navigator.enter(snapshot).open_run(bad)
    assert caught.value.reason_code == "store_unreadable"
    assert [row.event_id for row in snapshot.timeline(intact).rows] == fixture["intact"]["ids"]

    before = store_snapshot(store)
    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--list")
    assert (code, err) == (0, "")
    run_lines = [line for line in out.splitlines() if line.lstrip("> ").startswith("Run ")]
    assert len(run_lines) == 2
    assert [("unreadable (store_unreadable)" in line) for line in run_lines] == [True, False]
    assert sum("unreadable" in line for line in out.splitlines()) == 1

    for extra in (("--list",), ()):
        code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--run", bad, *extra)
        assert (code, out) == (1, "")
        assert err.splitlines() == ["tc: error: checklist-review timeline: store_unreadable"]
    assert launches == []

    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--run", intact,
                        "--item", cr.ITEM_ID, "--list")
    assert (code, err) == (0, "")
    for event_id in fixture["intact"]["ids"]:
        assert event_id in out
    assert fixture["bad_event"] not in out
    assert store_snapshot(store) == before


def test_interrupted_run_reads_incomplete_with_unknown_stage_history(tmp_path, monkeypatch, tl03, capsys):
    fixture = build_interrupted_run(tmp_path, monkeypatch)
    assert list(fixture["events"]) == [("attempt", "started"), ("rule", "result"), ("model", "preflight")]

    snapshot = tl.load_snapshot(fixture["store"])
    timeline = snapshot.timeline(fixture["run_id"])
    assert [row.event_id for row in timeline.rows] == fixture["ids"]
    assert [row.stage for row in timeline.rows] == ["Attempt start", "Rule result", "Model preflight"]
    for row in timeline.rows:
        assert timeline.details_for(row.event_id).row == row
    assert timeline.summary.attempt_status == "incomplete"
    assert "Attempt: incomplete  reason none  stage none" in timeline.facts
    assert "Stages reached: unknown" in timeline.facts
    assert timeline.decision.source == "attempt"
    assert timeline.decision.text == "none (attempt incomplete, reason none, stage none)"
    assert timeline.default_focus(cr.ITEM_ID) == fixture["events"][("model", "preflight")].event_id
    assert "attempt incomplete" in snapshot.runs[0].line()

    for extra in ((), ("--item", cr.ITEM_ID)):
        code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", fixture["store"], "timeline", "--run",
                            fixture["run_id"], *extra, "--list")
        assert (code, err) == (0, "")
        assert "Attempt: incomplete" in out
        assert "Stages reached: unknown" in out
        assert "None" not in out
        rows = [line.lstrip("> ").split() for line in out.splitlines() if line.lstrip("> ").startswith("#")]
        assert [row[2] for row in rows] == fixture["ids"]  # "#<seq> <time> <event-id> ..." in seq order

    control = tl.load_snapshot(tl03["store"]).timeline(tl03["stop"]["run_id"])
    assert "Stages reached: attempt rule preflight" in control.facts
    end = control.details_for(tl03["stop"]["events"][("attempt", "finished")].event_id).text()
    for stage in ("Model request", "Model result", "Policy result"):
        assert f"{stage}: not reached" in end


def test_tolerant_projection_matches_project_run_on_intact_stores(tmp_path):
    tl02s = build_tl02(tmp_path, superseding=3)
    tl03 = build_tl03(tmp_path)
    for store_path, run_ids in (
        (tl02s["store"], [tl02s["run_id"]]),
        (tl03["store"], [tl03["stop"]["run_id"], tl03["ok"]["run_id"]]),
    ):
        with ReviewStore.open_readonly(store_path) as store:
            for run_id in run_ids:
                assert tl._tolerant_projection(store, run_id) == store.project_run(run_id)


# --- Navigation state --------------------------------------------------------------


def test_navigation_restores_row_and_scroll_after_links_back_and_close(tmp_path):
    fixture = build_tl02(tmp_path, superseding=12)
    snapshot = tl.load_snapshot(fixture["store"])
    timeline = snapshot.timeline(fixture["run_id"])
    assert len(timeline.rows) == 20
    humans = [human.event_id for human in fixture["humans"]]

    nav = tl.Navigator.enter(snapshot, run_id=fixture["run_id"], item_id=cr.ITEM_ID)
    assert nav.level == "timeline"
    assert nav.row_focus == humans[-1] == timeline.default_focus(cr.ITEM_ID)
    k = humans[6]
    nav.focus_row(k)
    nav.open_details(k, 0.35)
    assert nav.shown_details == k
    links = {link.label: link.event_id for link in timeline.row(k).links}
    nav.follow(links["Supersedes"])
    assert nav.shown_details == humans[5]
    nav.follow({link.label: link.event_id for link in timeline.row(humans[5]).links}["Based on"])
    assert nav.shown_details == fixture["model"].event_id
    assert nav.row_focus == fixture["model"].event_id
    nav.details_back()
    assert nav.shown_details == humans[5]
    assert nav.close_details() == (k, 0.35)
    assert nav.shown_details is None
    assert nav.row_focus == k and nav.preview == k

    nav.back()
    assert (nav.level, nav.run_id, nav.item_focus) == ("run", fixture["run_id"], cr.ITEM_ID)
    nav.back()
    assert (nav.level, nav.run_focus) == ("runs", fixture["run_id"])

    superseded_by = {link.label: link.event_id for link in timeline.row(humans[5]).links}
    assert superseded_by["Superseded by"] == humans[6]
    assert "superseded" in timeline.row(humans[5]).outcome
    assert "current" in timeline.row(humans[-1]).outcome


def test_preview_moves_with_hover_and_focus_while_opened_details_stay_pinned(tl02):
    snapshot = tl.load_snapshot(tl02["store"])
    nav = tl.Navigator.enter(snapshot, run_id=tl02["run_id"], item_id=cr.ITEM_ID)
    model = tl02["model"].event_id
    human = tl02["humans"][0].event_id
    rule = tl02["events"][("rule", "result")].event_id

    nav.focus_row(model)
    nav.open_details(model, 0.0)
    nav.hover(human)
    assert (nav.preview, nav.shown_details, nav.row_focus) == (human, model, model)
    nav.focus_row(rule)
    assert (nav.preview, nav.shown_details, nav.row_focus) == (rule, model, rule)
    nav.hover(human)
    nav.leave_list()
    assert nav.preview == rule
    assert nav.close_details() == (model, 0.0)
    assert nav.row_focus == model


def test_based_on_and_direct_entry_establish_the_same_back_path(tl02):
    snapshot = tl.load_snapshot(tl02["store"])
    model = tl02["model"].event_id

    nav = tl.Navigator.enter(snapshot, run_id=tl02["run_id"])
    assert (nav.level, nav.item_focus) == ("run", cr.ITEM_ID)
    nav.open_target(snapshot.timeline(tl02["run_id"]).decision.based_on)
    assert (nav.level, nav.item_focus, nav.row_focus, nav.preview) == ("timeline", cr.ITEM_ID, model, model)
    nav.open_details(model, 0.0)
    nav.back()
    assert (nav.level, nav.item_focus, nav.shown_details) == ("run", cr.ITEM_ID, None)
    nav.back()
    assert (nav.level, nav.run_focus) == ("runs", tl02["run_id"])

    direct = tl.Navigator.enter(snapshot, run_id=tl02["run_id"], item_id=cr.ITEM_ID, event_id=model)
    assert (direct.level, direct.row_focus, direct.preview, direct.shown_details) == ("timeline", model, model, None)
    direct.back()
    assert (direct.level, direct.item_focus) == ("run", cr.ITEM_ID)
    direct.back()
    assert (direct.level, direct.run_focus) == ("runs", tl02["run_id"])


# --- Entry points through the real command -------------------------------------------


def test_timeline_entry_points_open_summary_item_and_event(tl02, launches, monkeypatch, capsys):
    store, run = tl02["store"], tl02["run_id"]
    model = tl02["model"].event_id

    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--run", run)
    assert (code, out, err) == (0, "", "")
    nav = launches[-1][1]
    assert (nav.level, nav.run_id, nav.item_focus) == ("run", run, cr.ITEM_ID)

    code, _, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--run", run,
                      "--item", cr.ITEM_ID)
    assert code == 0, err
    nav = launches[-1][1]
    assert (nav.level, nav.row_focus) == ("timeline", tl02["humans"][0].event_id)

    code, _, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--run", run,
                      "--item", cr.ITEM_ID, "--event", model)
    assert code == 0, err
    nav = launches[-1][1]
    assert (nav.level, nav.row_focus, nav.preview, nav.shown_details) == ("timeline", model, model, None)

    code, _, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline")
    assert code == 0, err
    nav = launches[-1][1]
    assert (nav.level, nav.run_focus) == ("runs", run)
    assert len(launches) == 4


def test_timeline_rejects_foreign_events_and_unknown_targets_with_closed_codes(tl02, tl03, launches, monkeypatch,
                                                                               capsys, tmp_path):
    store, run = tl02["store"], tl02["run_id"]
    foreign = tl03["stop"]["events"][("model", "preflight")].event_id
    cases = [
        (("--run", run, "--item", cr.ITEM_ID, "--event", foreign), "timeline_event_unknown"),
        (("--run", run, "--item", "no-such-item"), "item_unknown"),
        (("--run", "00000000-0000-4000-8000-000000000000"), "run_unknown"),
    ]
    for argv, code_text in cases:
        for extra in ((), ("--list",)):
            code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", *argv, *extra)
            assert code == 1
            assert err.strip() == f"tc: error: checklist-review timeline: {code_text}"
            assert out == ""
    absent = tmp_path / "absent-store"
    code, _, err = tc(monkeypatch, capsys, "checklist-review", "--store", absent, "timeline", "--list")
    assert code == 1 and "store_missing" in err
    assert not absent.exists()
    assert launches == []


def test_event_or_item_without_their_parents_is_a_usage_error(tl02, launches, monkeypatch, capsys):
    for argv in (("--event", tl02["model"].event_id), ("--item", cr.ITEM_ID),
                 ("--run", tl02["run_id"], "--event", tl02["model"].event_id)):
        code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", tl02["store"], "timeline", *argv)
        assert code == 2
        assert "requires" in err
        assert out == ""
    assert launches == []


def test_list_emits_metadata_only_and_opens_no_window(tl02, tl03, launches, monkeypatch, capsys):
    store, run = tl02["store"], tl02["run_id"]
    model = tl02["model"].event_id
    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--run", run,
                        "--item", cr.ITEM_ID, "--event", model, "--list")
    assert code == 0, err
    assert launches == []
    for event_id in [row.event_id for row in tl.load_snapshot(store).timeline(run).rows]:
        assert event_id in out
    focused = [line for line in out.splitlines() if line.startswith("> ")]
    assert len(focused) == 1 and focused[0].startswith("> #5 ") and model in focused[0]
    assert f"links: based on {model}" in out
    assert "cites WP.L02 WP.L03 S1.L03 S1.L04 S1.L05" in out
    case = cr.parse_case(case_bytes("DC-02"))
    private = [SEALED_REASON, NOTE_SENTINEL, CASE_SENTINEL, "EQ-INV-07", "EQ-INV-12"]
    private += [line.text for line in case.lines if len(line.text) > 12]
    for text in private:
        assert text not in out + err
    assert f"tc checklist-review --store <store> timeline --run {run} --item {cr.ITEM_ID} --event {model}" in out

    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", tl03["store"], "timeline", "--list")
    assert code == 0, err
    assert tl03["stop"]["run_id"] in out and tl03["ok"]["run_id"] in out
    assert "SENTINEL-MODEL-TL03OK" not in out
    assert launches == []


def test_recorded_reply_reads_replayed_and_its_human_row_reads_demonstration(tmp_path):
    store = new_store(tmp_path / "recorded-store")
    reply = local.RecordedReply(
        SEALED_REPLY, model_tag=MODEL_TAG, model_digest=MODEL_DIGEST,
        label="recorded R01/DC-02", refers_to="R01/DC-02/slm/M1",
    )
    run = add_run(store, "DC-02", reply, confirm=False)
    add_review(store, run["run_id"], run["events"][("model", "result")].event_id)
    timeline = tl.load_snapshot(store).timeline(run["run_id"])
    assert "origin recorded (replayed)" in timeline.rows[0].outcome
    assert timeline.summary.origin_text.startswith("recorded (replayed)")
    assert "demonstration" in rows_by_stage(timeline)["Human assessment"].outcome


def test_unrecognized_event_kind_and_missing_record_keys_render_instead_of_failing(tl02):
    with ReviewStore.open(tl02["store"]) as store:
        store.append_event(tl02["run_id"], step="attempt", kind="annotation", status="other",
                           reason_code="fixture_code", record={"fixture": "x"})
        store.append_event(tl02["run_id"], step="policy", kind="result", status="agreed",
                           item_id=cr.ITEM_ID, record={})
    timeline = tl.load_snapshot(tl02["store"]).timeline(tl02["run_id"])
    generic = timeline.rows[8]
    assert generic.category == "Unrecognized event"
    assert "other" in generic.outcome and "fixture_code" in generic.outcome
    assert "attempt/annotation" in timeline.details_for(generic.event_id).text()
    sparse = timeline.rows[9]
    assert sparse.outcome == "unknown; unknown; evidence unknown"
    assert "Rule finding: unknown" in timeline.details_for(sparse.event_id).text()


# --- Read-only, offline, and restart ---------------------------------------------------


def test_list_and_window_launch_make_no_connection_attempt_and_leave_the_store_unchanged(
    tl02, tl03, connection_attempts, no_store_writes, launches, monkeypatch, capsys, tmp_path
):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    for fixture, run in ((tl02, tl02["run_id"]), (tl03, tl03["stop"]["run_id"])):
        before = store_snapshot(fixture["store"])
        for extra in (("--list",), ()):
            code, _, err = tc(monkeypatch, capsys, "checklist-review", "--store", fixture["store"], "timeline",
                              "--run", run, "--item", cr.ITEM_ID, *extra)
            assert code == 0, err
            assert connection_attempts == []
            assert store_snapshot(fixture["store"]) == before
    assert len(launches) == 2
    assert list(workdir.iterdir()) == []


def test_new_process_returns_the_same_ordered_history(tl02, tl03, tmp_path, monkeypatch, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    script = (
        "import json, sys\n"
        "from triage_core import checklist_review_timeline as tl\n"
        "snapshot = tl.load_snapshot(sys.argv[1])\n"
        "print(json.dumps([list(row.key()) for row in snapshot.timeline(sys.argv[2]).rows]))\n"
    )
    for store, run in ((tl02["store"], tl02["run_id"]), (tl03["store"], tl03["stop"]["run_id"])):
        expected = [list(row.key()) for row in tl.load_snapshot(store).timeline(run).rows]
        child = run_child(["-c", script, store, run], cwd=elsewhere)
        assert child.returncode == 0, child.stderr
        assert json.loads(child.stdout) == expected

        code, listed, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--run", run,
                               "--item", cr.ITEM_ID, "--list")
        assert code == 0, err
        child = run_child(["-m", "triage_core.tc_cli", "checklist-review", "--store", store, "timeline", "--run",
                           run, "--item", cr.ITEM_ID, "--list"], cwd=elsewhere)
        assert child.returncode == 0, child.stderr
        assert child.stdout == listed
    human = tl02["humans"][0]
    assert [human.seq, human.event_id, "human", "assessment", "recorded", tl02["model"].event_id, None] in [
        list(row.key()) for row in tl.load_snapshot(tl02["store"]).timeline(tl02["run_id"]).rows
    ]
    assert list(elsewhere.iterdir()) == []


def test_list_works_in_a_process_where_tkinter_cannot_be_imported(tl02, tmp_path):
    blocker = tmp_path / "no-tk"
    blocker.mkdir()
    (blocker / "sitecustomize.py").write_text("import sys\nsys.modules['tkinter'] = None\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    base = ["-m", "triage_core.tc_cli", "checklist-review", "--store", tl02["store"], "timeline", "--run",
            tl02["run_id"]]
    listed = run_child([*base, "--list"], cwd=elsewhere, extra_paths=[blocker])
    assert listed.returncode == 0, listed.stderr
    assert tl02["model"].event_id in listed.stdout
    window = run_child(base, cwd=elsewhere, extra_paths=[blocker])
    assert window.returncode == 1
    assert window.stderr.strip() == "tc: error: checklist-review timeline: timeline_display_unavailable"
    assert window.stdout == ""


# --- Registration and the module boundary -----------------------------------------------


def test_timeline_is_registered_under_checklist_review_and_listed_in_the_parent_usage(monkeypatch, capsys):
    code, out, _ = tc(monkeypatch, capsys, "checklist-review", "--help")
    assert code == 0
    assert "{save,run,show,review,timeline,resume,managed-init,managed-output,rollback}" in out
    code, out, _ = tc(monkeypatch, capsys, "checklist-review", "--store", "x", "timeline", "--help")
    assert code == 0
    for flag in ("--run", "--item", "--event", "--checkpoint", "--list"):
        assert flag in out
    expected = {
        "save": ("--workflow", "--model", "--model-digest"),
        "run": ("--workflow", "--case", "--confirm-local-runtime"),
        "resume": ("--run", "--checkpoint", "--confirm-local-runtime"),
        "managed-init": ("--run", "--workspace", "--confirm"),
        "managed-output": ("--run", "--checkpoint", "--confirm"),
        "rollback": ("--run", "--checkpoint", "--confirm"),
        "show": ("--run", "--item", "--evidence"),
        "review": ("--target", "--finding", "--disposition", "--supersedes", "--note-file", "--active-seconds"),
    }
    for action, flags in expected.items():
        code, out, _ = tc(monkeypatch, capsys, "checklist-review", "--store", "x", action, "--help")
        assert code == 0
        for flag in flags:
            assert flag in out
    code, _, err = tc(monkeypatch, capsys, "timeline", "--help")
    assert code == 2 and "invalid choice" in err


def test_timeline_modules_have_no_write_model_or_network_path():
    forbidden_imports = {"socket", "http", "requests", "urllib", "urllib3", "httpx", "ssl", "asyncio"}
    forbidden_names = {
        "ReviewModel", "RecordedReply", "run_review", "save_definition", "append_event",
        "record_human_assessment", "begin_run", "_append", "_publish", "clipboard_append", "clipboard_clear",
    }
    for path in TIMELINE_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_imports, (path.name, alias.name)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert module.split(".")[0] not in forbidden_imports, (path.name, module)
                assert module != "triage_core.checklist_review_local", path.name
            elif isinstance(node, ast.Attribute):
                assert node.attr not in forbidden_names, (path.name, node.attr)
                if isinstance(node.value, ast.Name) and node.value.id == "ReviewStore":
                    assert node.attr in {"open_readonly"}, (path.name, node.attr)
            elif isinstance(node, ast.Name):
                assert node.id not in forbidden_names, (path.name, node.id)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
                raise AssertionError(f"{path.name} calls open()")


# --- CR-139 read path: nested evidence through verified objects -----------------------------------


def _artifact_file(store, ref):
    return store / "artifacts" / "sha256" / ref.sha256[:2] / ref.sha256


def test_snapshot_reads_every_nested_artifact_through_verified_objects(tl02, monkeypatch):
    sys.path.insert(0, str(Path(__file__).parent))
    from test_checklist_review_store import IODouble, PathnameReads

    store = tl02["store"]
    double = IODouble(monkeypatch)
    pathname = PathnameReads(monkeypatch, store / "artifacts")
    snapshot = tl.load_snapshot(store)
    timeline = snapshot.timeline(tl02["run_id"])
    human = tl02["humans"][0]
    assert NOTE_SENTINEL in timeline.details_for(human.event_id).text()
    assert SEALED_REASON in timeline.details_for(tl02["model"].event_id).text()
    referenced = {_artifact_file(store, ref) for event in tl02["events"].values() for ref in event.artifacts.values()}
    referenced.add(_artifact_file(store, human.artifacts["note"]))
    for path in referenced:
        assert double.was_read(path), f"{path.name[:8]} was read through a verified handle"
    assert pathname.reads == [], "no nested evidence is read by pathname"


def test_a_refused_nested_artifact_reads_as_missing_in_the_snapshot_and_list(tl02, monkeypatch, capsys):
    sys.path.insert(0, str(Path(__file__).parent))
    from test_checklist_review_store import REPARSE, IODouble

    store = tl02["store"]
    case_ref = tl02["events"][("attempt", "started")].artifacts["case"]
    note_ref = tl02["humans"][0].artifacts["note"]
    double = IODouble(monkeypatch)
    double.mark(_artifact_file(store, case_ref), REPARSE)
    double.mark(_artifact_file(store, note_ref), REPARSE)
    snapshot = tl.load_snapshot(store)
    timeline = snapshot.timeline(tl02["run_id"])
    assert timeline.summary.case_status == "evidence_missing"
    assert "Note: [evidence_missing]" in timeline.details_for(tl02["humans"][0].event_id).text()
    assert tl02["model"].event_id in {row.event_id for row in timeline.rows}, "IDs and rows stay visible"
    for ref in (case_ref, note_ref):
        assert not double.was_read(_artifact_file(store, ref)), "a refused artifact's content is never read"
    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", store, "timeline", "--run",
                        tl02["run_id"], "--item", cr.ITEM_ID, "--list")
    assert code == 0, err
    assert "[evidence_missing]" in out and CASE_SENTINEL not in out and NOTE_SENTINEL not in out
    assert not double.was_read(_artifact_file(store, case_ref))


# --- Historical checkpoint and linked local attempt -------------------------------


def test_checkpoint_replay_reads_only_committed_prefix(tmp_path, connection_attempts, monkeypatch, capsys):
    fixture = build_tl02(tmp_path, superseding=2)
    parent = fixture["run_id"]
    policy = fixture["events"][("policy", "result")]
    first, later, final = fixture["humans"]
    before = store_snapshot(fixture["store"])
    for event, decision in ((policy, policy), (first, first), (later, later)):
        ref = tl.CheckpointRef(parent, event.event_id)
        view = tl.load_checkpoint(fixture["store"], ref)
        assert view.decision.event_id == decision.event_id
        assert view.rows[-1].event_id == event.event_id
        assert all(row.seq <= event.seq for row in view.rows)
        code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", fixture["store"],
                            "timeline", "--run", parent, "--checkpoint", event.event_id, "--list")
        assert (code, err) == (0, "")
        assert "Replay checkpoint" in out and event.event_id in out
        assert final.event_id not in out
        assert NOTE_SENTINEL not in out
    assert tl.load_snapshot(fixture["store"]).timeline(parent).decision.event_id == final.event_id
    assert connection_attempts == []
    assert store_snapshot(fixture["store"]) == before


def test_confirmed_resume_creates_fresh_linked_attempt_and_reopens_both_directions(tmp_path, monkeypatch, capsys):
    fixture = build_tl02(tmp_path, superseding=1)
    store_path, parent = fixture["store"], fixture["run_id"]
    checkpoint = fixture["humans"][0].event_id
    with ReviewStore.open_readonly(store_path) as store:
        original = tuple(store.list_events(parent))
        original_case = original[0].artifacts["case"].sha256
    resumed = OfflineModel(SEALED_REPLY, label=None, refers_to=None)
    original_preflight = resumed.preflight
    starts = []

    def preflight(tag, digest):
        with ReviewStore.open_readonly(store_path) as store:
            child, = (run for run in store.list_runs() if run.run_id != parent)
            started, rule = store.list_events(child.run_id)
            assert (started.step, started.kind) == ("attempt", "started")
            assert (rule.step, rule.kind) == ("rule", "result")
            assert started.record["resume_from"]["event_id"] == checkpoint
            starts.append(child.run_id)
        return original_preflight(tag, digest)

    monkeypatch.setattr(resumed, "preflight", preflight)
    monkeypatch.setattr(cli, "ReviewModel", lambda: resumed)
    args = ("checklist-review", "--store", store_path, "resume", "--run", parent, "--checkpoint", checkpoint)
    code, _, err = tc(monkeypatch, capsys, *args)
    assert code != 0 and "runtime_locality_unconfirmed" in err
    assert starts == [] and resumed.chats == 0
    code, out, err = tc(monkeypatch, capsys, *args, "--confirm-local-runtime")
    assert (code, err) == (0, "")
    child, = starts
    assert child in out and resumed.chats == 1
    with ReviewStore.open_readonly(store_path) as store:
        assert tuple(store.list_events(parent)) == original
        view = store.project_run(child)
        assert view.run.origin == "live" and view.human == ()
        assert [event.step for event in view.events] == ["attempt", "rule", "model", "model", "model", "policy", "attempt"]
        assert view.started.artifacts["case"].sha256 == original_case
        assert view.model.event_id != fixture["model"].event_id
    reopened = tl.load_snapshot(store_path)
    source = tl.CheckpointRef(parent, checkpoint)
    assert reopened.timeline(child).resume_from == source
    assert reopened.resumed_attempts(source) == (child,)
    assert reopened.timeline(parent).decision.event_id == fixture["humans"][-1].event_id
    assert tl.load_checkpoint(store_path, source).decision.event_id == checkpoint
    code, out, err = tc(monkeypatch, capsys, "checklist-review", "--store", store_path, "timeline",
                        "--run", child, "--list")
    assert (code, err) == (0, "")
    assert f"From checkpoint: {tl.checkpoint_command(source)}" in out
    assert "fresh generation" in reopened.timeline(child).row(view.model.event_id).outcome
    assert "fresh generation" not in reopened.timeline(parent).row(fixture["model"].event_id).outcome


@pytest.mark.parametrize("interrupted", [False, True])
def test_resume_keeps_stopped_or_interrupted_child_linked(tmp_path, monkeypatch, capsys, interrupted):
    fixture = build_tl02(tmp_path)
    store_path, parent = fixture["store"], fixture["run_id"]
    checkpoint = fixture["humans"][0].event_id
    resumed = OfflineModel(
        SEALED_REPLY, label=None, refers_to=None,
        preflight=local.PreflightResult("stopped", "model_not_installed", "observed"),
    )

    def interrupt(*_):
        raise KeyboardInterrupt

    if interrupted:
        monkeypatch.setattr(resumed, "preflight", interrupt)
    monkeypatch.setattr(cli, "ReviewModel", lambda: resumed)
    args = ("checklist-review", "--store", store_path, "resume", "--run", parent, "--checkpoint",
            checkpoint, "--confirm-local-runtime")
    with ReviewStore.open_readonly(store_path) as store:
        baseline = tuple(store.list_events(parent))
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            tc(monkeypatch, capsys, *args)
    else:
        code, out, err = tc(monkeypatch, capsys, *args)
        assert (code, err) == (3, "")
        assert "model_not_installed" in out

    snapshot = tl.load_snapshot(store_path)
    source = tl.CheckpointRef(parent, checkpoint)
    child, = snapshot.resumed_attempts(source)
    assert snapshot.resume_source(child) == source
    assert snapshot.timeline(child).summary.attempt_status == ("incomplete" if interrupted else "stopped")
    with ReviewStore.open_readonly(store_path) as store:
        view = store.project_run(child)
        assert view.request is None and view.model is None
        assert tuple(store.list_events(parent)) == baseline
    assert resumed.chats == 0


def test_resume_rejects_wrong_run_and_missing_case_before_a_model_call(tmp_path, monkeypatch, capsys):
    fixture = build_tl02(tmp_path)
    store_path, parent = fixture["store"], fixture["run_id"]
    checkpoint = fixture["humans"][0].event_id
    other = add_run(store_path, "DC-02", OfflineModel(SEALED_REPLY, label=None, refers_to=None))["run_id"]

    def unexpected():
        pytest.fail("Resume reached the model path with an invalid checkpoint or input")

    monkeypatch.setattr(cli, "ReviewModel", unexpected)
    prefix = ("checklist-review", "--store", store_path, "resume", "--checkpoint", checkpoint,
              "--confirm-local-runtime", "--run")
    code, _, err = tc(monkeypatch, capsys, *prefix, other)
    assert code == 1 and "checkpoint_unknown" in err
    with ReviewStore.open_readonly(store_path) as store:
        view = store.project_run(parent)
        artifact_path(store_path, view.started.artifacts["case"].sha256).unlink()
    before = store_snapshot(store_path)
    code, _, err = tc(monkeypatch, capsys, *prefix, parent)
    assert code == 1 and "evidence_missing" in err
    assert store_snapshot(store_path) == before
