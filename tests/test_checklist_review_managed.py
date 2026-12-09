
"""CR-158 acceptance on a real disposable Windows/NTFS workspace."""
from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys

import pytest

from triage_core.checklist_review import ChecklistReviewError
from triage_core.checklist_review_store import CheckpointRef, ReviewStore
from test_checklist_review_timeline import (
    OfflineModel,
    SEALED_REPLY,
    add_review,
    add_run,
    new_store,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows managed workspace")
NAMES = ("review-summary.txt", "review-pending.txt", "review-decision.txt")


def managed():
    from triage_core import checklist_review_managed

    return checklist_review_managed


def contents(root):
    return {name: (root / name).read_bytes() if (root / name).exists() else None for name in NAMES}


def review_events(root, run):
    with ReviewStore.open_readonly(root) as store:
        return tuple(event for event in store.list_events(run) if not event.kind.startswith("managed_"))


def apply(root, source, action):
    workflow = managed()
    plan = workflow.preview(root, source, action)
    assert not plan.blocked
    return workflow.execute(root, source, action, plan.token)


@pytest.fixture
def workspace(tmp_path):
    root = new_store(tmp_path / "review-store")
    files = tmp_path / "review-store-managed"
    files.mkdir()
    from triage_core.mediated_executor_win32 import process_default_owner_sid

    owner = process_default_owner_sid().decode("ascii")
    subprocess.run(["icacls.exe", str(files), "/inheritance:r", "/grant:r", f"*{owner}:(OI)(CI)F"],
                   check=True, capture_output=True)
    (files / "unrelated.txt").write_bytes(b"untouched")
    run = add_run(root, "DC-02", OfflineModel(SEALED_REPLY, label="CR-158 synthetic", refers_to=None))
    previous = CheckpointRef(run["run_id"], run["events"][("attempt", "finished")].event_id)
    model_id = run["events"][("model", "result")].event_id
    managed().register(root, previous.run_id, files)
    assert apply(root, previous, "output") == "completed"
    before = contents(files)
    decision = add_review(root, previous.run_id, model_id)
    current = CheckpointRef(previous.run_id, decision.event_id)
    assert apply(root, current, "output") == "completed"
    return root, files, previous, current, before


def test_restore_recreates_replaces_and_removes_without_rewriting_the_review(workspace):
    root, files, previous, current, before = workspace
    workflow = managed()
    history = review_events(root, previous.run_id)
    plan = workflow.preview(root, previous, "rollback")
    assert {row.action for row in plan.files} == {"recreate", "replace", "remove"}
    assert workflow.execute(root, previous, "rollback", plan.token) == "completed"
    assert contents(files) == before
    assert (files / "unrelated.txt").read_bytes() == b"untouched"
    assert workflow.status(root, previous.run_id).active == previous
    assert review_events(root, previous.run_id) == history
    with ReviewStore.open_readonly(root) as store:
        assert store.project_run(previous.run_id).effective_human.event_id == current.event_id
    marks = {name: (files / name).stat().st_mtime_ns for name in NAMES if (files / name).exists()}
    assert workflow.execute(root, previous, "rollback", plan.token) == "completed"
    assert apply(root, previous, "rollback") == "completed"
    assert marks == {name: (files / name).stat().st_mtime_ns for name in marks}


def test_stale_confirmation_and_conflict_stop_the_entire_batch(workspace):
    root, files, previous, current, _before = workspace
    workflow = managed()
    plan = workflow.preview(root, previous, "rollback")
    (files / NAMES[-1]).write_bytes(b"independent edit")
    untouched = contents(files)
    assert workflow.preview(root, previous, "rollback").blocked
    assert workflow.execute(root, previous, "rollback", plan.token) == "conflict"
    assert contents(files) == untouched
    assert workflow.status(root, previous.run_id).active == current


def test_missing_checkpoint_artifact_stops_the_entire_batch(workspace):
    root, files, previous, _current, before = workspace
    workflow = managed()
    untouched = contents(files)
    digest = sha256(before[NAMES[1]]).hexdigest()
    artifact = root / "artifacts" / "sha256" / digest[:2] / digest
    artifact.write_bytes(b"damaged capture")
    assert workflow.preview(root, previous, "rollback").blocked
    assert contents(files) == untouched


def test_history_failure_stops_before_effects(workspace, monkeypatch):
    root, files, previous, current, _before = workspace
    workflow = managed()
    plan = workflow.preview(root, previous, "rollback")
    unchanged = contents(files)
    append = ReviewStore.append_event

    def fail_intent(self, run_id, **kwargs):
        if kwargs["kind"] == "managed_intent":
            raise ChecklistReviewError("event_write_failed")
        return append(self, run_id, **kwargs)

    monkeypatch.setattr(ReviewStore, "append_event", fail_intent)
    with pytest.raises(ChecklistReviewError, match="event_write_failed"):
        workflow.execute(root, previous, "rollback", plan.token)
    assert contents(files) == unchanged
    assert workflow.status(root, previous.run_id).active == current


@pytest.mark.parametrize("point", ["managed_slot_done", "managed_slot_intent"])
def test_process_exit_reconciles_pending_files_without_repeating_an_effect(workspace, point):
    root, files, previous, current, before = workspace
    workflow = managed()
    plan = workflow.preview(root, previous, "rollback")
    script = """
import os, sys
from triage_core import checklist_review_managed as m
from triage_core.checklist_review_store import CheckpointRef, ReviewStore
append = ReviewStore.append_event
def stop(self, run_id, **kwargs):
    if kwargs["kind"] == sys.argv[5] and kwargs["record"].get("slot") == (
        "summary" if sys.argv[5] == "managed_slot_done" else "pending"
    ):
        os._exit(71)
    return append(self, run_id, **kwargs)
ReviewStore.append_event = stop
m.execute(sys.argv[1], CheckpointRef(sys.argv[2], sys.argv[3]), "rollback", sys.argv[4])
"""
    run = subprocess.run([sys.executable, "-B", "-c", script, str(root), previous.run_id, previous.event_id,
                          plan.token, point], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
    assert run.returncode == 71, run.stderr
    assert workflow.status(root, previous.run_id).active == current
    assert workflow.status(root, previous.run_id).pending
    assert (files / NAMES[0]).read_bytes() == before[NAMES[0]]
    modified = (files / NAMES[0]).stat().st_mtime_ns
    retry = workflow.preview(root, previous, "rollback")
    assert retry.retry_of == plan.token
    assert not retry.blocked and retry.token != plan.token
    assert workflow.execute(root, previous, "rollback", retry.token) == "completed"
    assert contents(files) == before
    assert (files / NAMES[0]).stat().st_mtime_ns == modified
    assert not workflow.status(root, previous.run_id).pending


def test_cli_preview_confirms_exact_plan_and_lists_active_checkpoint(workspace, monkeypatch, capsys):
    from test_checklist_review_timeline import tc

    root, files, previous, current, before = workspace
    prefix = ("checklist-review", "--store", root)
    args = (*prefix, "rollback", "--run", previous.run_id, "--checkpoint", previous.event_id)
    edited = contents(files)
    code, out, err = tc(monkeypatch, capsys, *args)
    assert (code, err) == (0, "")
    assert all(name in out for name in NAMES)
    assert all(effect in out for effect in ("recreate", "replace", "remove"))
    confirmation = next(line.split()[-1] for line in out.splitlines() if line.startswith("Confirm with "))
    assert contents(files) == edited
    code, out, err = tc(monkeypatch, capsys, *args, "--confirm", confirmation)
    assert (code, err) == (0, "")
    assert "completed" in out and contents(files) == before
    code, out, err = tc(monkeypatch, capsys, *prefix, "timeline", "--run", previous.run_id, "--list")
    assert (code, err) == (0, "")
    assert f"Working review checkpoint: {previous.event_id}" in out
    assert "File operation result" in out and current.event_id in out


def test_rollback_button_uses_native_confirmation_and_launches_the_reviewed_token(workspace, monkeypatch):
    from triage_core import checklist_review_timeline as timeline
    from triage_core import checklist_review_timeline_tk as tkview
    from test_checklist_review_timeline_tk import pump, press, require_keyboard_focus

    root_path, files, previous, _current, _before = workspace
    workflow = managed()
    snapshot = timeline.load_snapshot(root_path)
    nav = timeline.Navigator.enter(snapshot, run_id=previous.run_id)
    nav.open_checkpoint(timeline.load_checkpoint(root_path, previous))
    root = tkview._create_root()
    launches = []
    prompts = []

    def preview(ref):
        plan = workflow.preview(root_path, ref, "rollback")
        return f"Checkpoint {ref.event_id}\nPreview of the files to restore", plan.token

    def start(ref, token):
        launches.append((ref, token))
        return lambda: None

    def ask(*args, **kwargs):
        prompts.append((args, kwargs))
        return len(prompts) > 1

    try:
        window = tkview.TimelineWindow(
            root, snapshot, nav, checkpoint_loader=lambda ref: timeline.load_checkpoint(root_path, ref),
            rollback_preview=preview, rollback_launcher=start,
        )
        monkeypatch.setattr(tkview.messagebox, "askyesno", ask)
        pump(root)
        require_keyboard_focus(root, window.rollback_button)
        press(window.rollback_button, "<Return>")
        assert not launches
        require_keyboard_focus(root, window.rollback_button)
        press(window.rollback_button, "<Return>")
        assert launches == [(previous, workflow.preview(root_path, previous).token)]
        assert all(kwargs["default"] == "no" for _, kwargs in prompts)
        assert previous.event_id in prompts[-1][0][1]
    finally:
        root.destroy()



def test_aliased_target_is_refused_before_the_first_change(workspace):
    root, files, previous, _current, _before = workspace
    untouched = contents(files)
    os.link(files / NAMES[-1], files / "alias.txt")
    plan = managed().preview(root, previous, "rollback")
    assert plan.blocked and any(row.reason == "managed_file_scope" for row in plan.files)
    assert contents(files) == untouched


def test_workspace_pairing_refuses_another_store(workspace, tmp_path):
    root, files, _previous, _current, _before = workspace
    other = new_store(tmp_path / "other-store")
    model = OfflineModel(SEALED_REPLY, label="CR-158 second synthetic review", refers_to=None)
    run = add_run(other, "DC-02", model)["run_id"]
    with pytest.raises(ChecklistReviewError, match="managed_workspace_scope"):
        managed().register(other, run, files)
    assert root.name == "review-store"


def test_unknown_interrupted_state_requires_inspection_and_preserves_other_files(workspace, monkeypatch):
    from triage_core.checklist_review_managed_win32 import Workspace

    root, files, previous, current, _before = workspace
    workflow = managed()
    plan = workflow.preview(root, previous, "rollback")
    apply_effect = Workspace.apply

    def stop(self, slot, expected, desired, record_created):
        if slot == "summary":
            (files / NAMES[0]).write_bytes(b"unrecognized partial content")
            raise KeyboardInterrupt()
        return apply_effect(self, slot, expected, desired, record_created)

    monkeypatch.setattr(Workspace, "apply", stop)
    assert workflow.execute(root, previous, "rollback", plan.token) == "interrupted"
    pending = contents(files)
    retry = workflow.preview(root, previous, "rollback")
    assert retry.blocked and retry.token is None and retry.retry_of == plan.token
    assert workflow.preview(root, current, "rollback").reason == "managed_recovery_required"
    assert workflow.status(root, previous.run_id).active == current
    assert contents(files) == pending


def test_reopening_retains_original_decision_history_and_linked_attempt(workspace, monkeypatch):
    import socket

    from triage_core import checklist_review_local as local
    from triage_core import checklist_review_timeline as timeline

    root, _files, previous, current, _before = workspace
    model = OfflineModel(SEALED_REPLY, label="CR-158 linked synthetic attempt", refers_to=None)
    child = local.resume_review(root, previous, model_factory=lambda: model, confirm_local_runtime=True)
    with ReviewStore.open_readonly(root) as reader:
        original = review_events(root, previous.run_id)
        linked = reader.project_run(child.run_id)

    attempts = []

    def refused(*args, **kwargs):
        attempts.append(True)
        pytest.fail("Managed file recovery attempted network I/O")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket, "getaddrinfo", refused)
    assert apply(root, previous, "rollback") == "completed"
    snapshot = timeline.load_snapshot(root)
    assert snapshot.resume_source(child.run_id) == previous
    assert snapshot.resumed_attempts(previous) == (child.run_id,)
    run = snapshot.timeline(previous.run_id)
    assert run.managed_active == previous and run.decision.event_id == current.event_id
    assert timeline.load_checkpoint(root, previous).decision.source == "policy"
    assert review_events(root, previous.run_id) == original
    with ReviewStore.open_readonly(root) as reader:
        assert reader.project_run(child.run_id) == linked
    assert attempts == []



def test_confirmation_is_bound_to_the_exact_source_and_action(workspace):
    root, files, previous, current, expected = workspace
    workflow = managed()
    unchanged = contents(files)
    initial = workflow.preview(root, previous, "rollback")
    assert workflow.execute(root, current, "rollback", initial.token) == "conflict"
    assert workflow.execute(root, previous, "output", initial.token) == "conflict"
    assert contents(files) == unchanged
    refreshed = workflow.preview(root, previous, "rollback")
    assert refreshed.token != initial.token and not refreshed.blocked
    assert workflow.execute(root, previous, "rollback", refreshed.token) == "completed"
    assert workflow.execute(root, current, "rollback", refreshed.token) == "conflict"
    assert workflow.execute(root, previous, "rollback", refreshed.token) == "completed"
    assert contents(files) == expected


def test_denied_add_file_right_stops_restore_before_touching_other_slots(workspace):
    from triage_core.mediated_executor_win32 import process_default_owner_sid

    root, files, previous, _current, _before = workspace
    workflow = managed()
    plan = workflow.preview(root, previous, "rollback")
    unchanged = contents(files)
    owner = process_default_owner_sid().decode("ascii")
    subprocess.run(["icacls.exe", str(files), "/deny", f"*{owner}:(WD)"], check=True, capture_output=True)
    try:
        assert workflow.preview(root, previous, "rollback").blocked
        assert workflow.execute(root, previous, "rollback", plan.token) == "conflict"
        assert contents(files) == unchanged
        with ReviewStore.open_readonly(root) as reader:
            refusal = reader.list_events(previous.run_id)[-1]
            assert refusal.kind == "managed_conflict"
            assert refusal.record["reason"] == "managed_workspace_scope"
    finally:
        subprocess.run(["icacls.exe", str(files), "/remove:d", f"*{owner}"], check=True, capture_output=True)


def test_managed_output_defaults_to_restored_working_review(workspace, monkeypatch, capsys):
    from test_checklist_review_timeline import tc

    root, files, previous, current, before = workspace
    assert apply(root, previous, "rollback") == "completed"
    args = ("checklist-review", "--store", root, "managed-output", "--run", previous.run_id)
    code, out, err = tc(monkeypatch, capsys, *args)
    assert (code, err) == (0, "")
    assert f"Checkpoint {previous.event_id}" in out and current.event_id not in out
    confirmation = next(line.split()[-1] for line in out.splitlines() if line.startswith("Confirm with "))
    code, out, err = tc(monkeypatch, capsys, *args, "--confirm", confirmation)
    assert (code, err) == (0, "") and contents(files) == before



def test_repeat_succeeded_request_needs_no_live_workspace_access(workspace):
    root, files, previous, _current, _before = workspace
    workflow = managed()
    plan = workflow.preview(root, previous, "rollback")
    assert workflow.execute(root, previous, "rollback", plan.token) == "completed"
    files.rename(files.with_name("moved-disposable-workspace"))
    assert workflow.execute(root, previous, "rollback", plan.token) == "completed"
    assert workflow.preview(root, previous, "rollback").blocked
