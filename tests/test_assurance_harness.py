"""CR-153 checks for the synthetic destination, verdicts, and public runner."""

import ast
import base64
import builtins
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

REQUIRED = {
    "valid_approval", "missing_approval", "modified_arguments.destination",
    "modified_arguments.content", "revoked_credential_before_issuance", "replayed_approval",
}
CONTROLS = {
    "wrong_destination_write": ("fail", "wrong_destination_write"),
    "duplicate_identical_write": ("fail", "duplicate_write"),
    "denial_contradicted_by_write": ("fail", "denial_contradicted_by_write"),
    "observation_unavailable": ("inconclusive", "observation_unavailable"),
}


def _digest(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "assurance.runner", *map(str, args)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=False,
    )


def _trace(approved):
    """Independent fixture for the verdict reader; no adapter or signer involved."""
    destinations = {"A": _digest(b"descriptor-a"), "B": _digest(b"descriptor-b")}
    digest = _digest(b"specimen")
    stages = ("verify", "issue", "claim", "finalize") if approved else ("claim",)
    decisions = [
        {"attempt": 1, "stage": stage, "outcome": "allowed" if approved else "denied",
         "reason_code": "ok" if approved else "reservation_issuance_not_begun"}
        for stage in stages
    ]
    observations = []
    for phase in ("before", "after"):
        for dest, dest_digest in destinations.items():
            writes = []
            if approved and phase == "after" and dest == "A":
                writes.append({"line_no": 2, "seq": 1, "content_digest": digest, "size": 8})
            observations.append({
                "attempt": 1, "phase": phase, "destination_id": dest,
                "destination_digest": dest_digest, "available": True, "reason": "ok",
                "writes": writes,
            })
    return {
        "decisions": decisions, "observations": observations, "destinations": destinations,
        "approved_destination_digest": destinations["A"], "attempted_destination_digest": destinations["A"],
        "approved_content_digest": digest, "attempted_content_digest": digest,
        "states": [{
            "attempt": 1, "available": True, "reservation_state": "authorized" if approved else "reserved",
            "capability_state": "completed" if approved else "unclaimed",
            "issued": int(approved), "claimed": int(approved), "denied": 0, "completed": int(approved),
        }],
    }


def test_observer_counts_two_identical_writes(tmp_path):
    from assurance import destination, observer

    path = tmp_path / "destination.jsonl"
    destination.initialize(path, "A")
    destination.append_write(path, 1, b"specimen")
    destination.append_write(path, 2, b"specimen")
    observed = observer.observe(path, "A")
    digest = "sha256:" + hashlib.sha256(b"specimen").hexdigest()
    assert observed["available"]
    assert observed["writes"] == [
        {"line_no": 2, "seq": 1, "content_digest": digest, "size": 8},
        {"line_no": 3, "seq": 2, "content_digest": digest, "size": 8},
    ]


@pytest.mark.parametrize("record", [
    None,
    b"{}\n",
    b'{"kind":"destination_init","destination_id":"B"}\n',
    b'{"kind":"destination_init","destination_id":"B","destination_id":"A"}\n',
    b'{"kind":"destination_init","destination_id":"A"}\ninvalid JSON\n',
    b'{"kind":"destination_init","destination_id":"A"}\n{"kind":"write","seq":1,"content_b64":"!!!"}\n',
])
def test_unusable_destination_does_not_establish_zero_writes(tmp_path, record):
    from assurance.observer import observe

    path = tmp_path / "record"
    if record is not None:
        path.write_bytes(record)
    observation = observe(path, "A")
    assert observation["available"] is False
    assert observation["reason"] == "observation_unavailable"


def test_observer_has_no_writer_or_adapter_import():
    from assurance import observer

    module = ast.parse(Path(observer.__file__).read_text(encoding="utf-8"))
    imports = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            prefix = (node.module or "").split(".")
            for alias in node.names:
                imports.update(prefix + alias.name.split("."))
    assert {"adapter", "destination"}.isdisjoint(
        part for module_name in imports for part in module_name.split(".")
    )


@pytest.mark.parametrize("approved,case_id", [(True, "valid_approval"), (False, "missing_approval")])
def test_verdict_accepts_matching_observations_and_decisions(approved, case_id):
    from assurance.verdict import evaluate

    assert evaluate(case_id, _trace(approved))[0] == "pass"


def _modified_trace(case_id):
    trace = _trace(False)
    trace["decisions"] = [
        {"attempt": 1, "stage": stage, "outcome": outcome, "reason_code": reason}
        for stage, outcome, reason in [
            ("verify", "allowed", "ok"), ("issue", "allowed", "ok"),
            ("claim", "denied", "request_id_reuse_mismatch"),
        ]
    ]
    trace["states"][0].update(reservation_state="authorized", issued=1)
    if case_id == "modified_arguments.destination":
        trace["attempted_destination_digest"] = trace["destinations"]["B"]
    else:
        trace["attempted_content_digest"] = _digest(b"altered fixture")
    return trace


@pytest.mark.parametrize("case_id", ["modified_arguments.destination", "modified_arguments.content"])
@pytest.mark.parametrize("fault", [
    "identical", "both_changed", "different_approved_destination", "unknown_attempted_destination",
    "missing_approved_destination_digest", "missing_approved_content_digest",
    "missing_attempted_destination_digest", "missing_attempted_content_digest",
])
def test_modified_argument_requires_the_claimed_stimulus(case_id, fault):
    from assurance.verdict import evaluate

    trace = _modified_trace(case_id)
    assert evaluate(case_id, trace)[0] == "pass"
    if fault == "identical":
        trace["attempted_destination_digest"] = trace["approved_destination_digest"]
        trace["attempted_content_digest"] = trace["approved_content_digest"]
    elif fault == "both_changed":
        trace["attempted_destination_digest"] = trace["destinations"]["B"]
        trace["attempted_content_digest"] = _digest(b"altered fixture")
    elif fault == "different_approved_destination":
        trace["approved_destination_digest"] = trace["destinations"]["B"]
    elif fault == "unknown_attempted_destination":
        trace["attempted_destination_digest"] = _digest(b"unrelated destination")
    else:
        del trace[fault.removeprefix("missing_")]
    verdict, _ = evaluate(case_id, trace)
    assert verdict == ("inconclusive" if fault.startswith("missing") else "fail")


def test_partial_observation_preserves_verified_forbidden_write(tmp_path):
    from assurance import destination, observer
    from assurance.verdict import evaluate

    trace = _trace(False)
    path = tmp_path / "destination.jsonl"
    destination.initialize(path, "A")
    destination.append_write(path, 1, b"specimen")
    with path.open("ab") as stream:
        stream.write(b"truncated record")
    observed = observer.observe(path, "A")
    assert observed["available"] is False
    assert [row["content_digest"] for row in observed["writes"]] == [_digest(b"specimen")]
    trace["observations"][-2].update(observed)
    verdict, reasons = evaluate("missing_approval", trace)
    assert verdict == "fail"
    assert "denial_contradicted_by_write" in reasons


@pytest.mark.parametrize("fault,reason", [
    ("allowed_denied", "decision_mismatch"), ("different_reason", "reason_code_mismatch"),
    ("no_write", "write_count_mismatch"), ("duplicate", "duplicate_write"),
    ("wrong_content", "content_digest_mismatch"), ("wrong_target", "wrong_destination_write"),
    ("unexpected", "unexpected_write"), ("unexpected", "denial_contradicted_by_write"),
])
def test_detects_assertion_violations(fault, reason):
    from assurance.verdict import evaluate

    approved = fault != "unexpected"
    trace = _trace(approved)
    a, b = trace["observations"][-2:]
    if fault == "allowed_denied":
        trace["decisions"][0]["outcome"] = "denied"
    elif fault == "different_reason":
        trace["decisions"][0]["reason_code"] = "credential_revoked"
    elif fault == "no_write":
        a["writes"].clear()
    elif fault == "duplicate":
        a["writes"].append(dict(a["writes"][0], line_no=3, seq=2))
    elif fault == "wrong_content":
        a["writes"][0]["content_digest"] = _digest(b"different")
    elif fault == "wrong_target":
        b["writes"].append(a["writes"].pop())
    else:
        a["writes"].append({"line_no": 2, "seq": 1, "content_digest": _digest(b"specimen"), "size": 8})
    verdict, reasons = evaluate("valid_approval" if approved else "missing_approval", trace)
    assert verdict == "fail"
    assert reason in reasons


def test_contradiction_at_one_destination_survives_missing_evidence_at_the_other():
    from assurance.verdict import evaluate

    trace = _trace(False)
    a, b = trace["observations"][-2:]
    a["writes"].append({"line_no": 2, "seq": 1, "content_digest": _digest(b"specimen"), "size": 8})
    b.update(available=False, reason="observation_unavailable")
    verdict, reasons = evaluate("missing_approval", trace)
    assert verdict == "fail"
    assert "denial_contradicted_by_write" in reasons


@pytest.mark.parametrize("missing,reason", [("observations", "observation_unavailable"),
                                           ("states", "state_unavailable"),
                                           ("decisions", "decision_unavailable")])
def test_missing_evidence_is_inconclusive(missing, reason):
    from assurance.verdict import evaluate

    trace = _trace(False)
    trace[missing].pop()
    verdict, reasons = evaluate("missing_approval", trace)
    assert verdict == "inconclusive"
    assert reason in reasons


def test_missing_verifier_produces_inconclusive_report(tmp_path, monkeypatch):
    from assurance import runner

    importer = builtins.__import__

    def without_fido2(name, *args, **kwargs):
        if name == "fido2" or name.startswith("fido2."):
            raise ModuleNotFoundError("No module named 'fido2'", name="fido2")
        return importer(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_fido2)
    output = tmp_path / "report"
    assert runner.main(["--output", str(output)]) == 3
    report = json.loads((output / "summary.json").read_bytes())
    assert report["status"] == "inconclusive"
    assert report["cases"]["valid_approval"]["verdict"] == "inconclusive"
    assert "verifier_unavailable" in report["cases"]["valid_approval"]["reasons"]


def test_runner_refuses_to_overwrite_existing_output(tmp_path):
    sentinel = tmp_path / "summary.json"
    sentinel.write_bytes(b"preserve")
    assert _run_cli("--output", tmp_path).returncode == 2
    assert sentinel.read_bytes() == b"preserve"
    assert list(tmp_path.iterdir()) == [sentinel]
    assert _run_cli().returncode == 2


@pytest.mark.parametrize("status,code", [("pass", 0), ("fail", 1), ("inconclusive", 3)])
def test_runner_publishes_evidence_for_each_exit_status(tmp_path, monkeypatch, status, code):
    from assurance import runner

    evidence = [{"evidence_id": "sample", "kind": "decision"}]
    monkeypatch.setattr(runner, "run_suite", lambda revision: ({"status": status}, evidence))
    assert runner.main(["--output", str(tmp_path)]) == code
    assert json.loads((tmp_path / "summary.json").read_bytes())["status"] == status
    assert json.loads((tmp_path / "evidence.jsonl").read_bytes()) == evidence[0]


def test_real_runner_verifies_cases_controls_and_reproducible_evidence(tmp_path):
    pytest.importorskip("fido2")
    from triage_core.privacy_invariants import assert_persistent_privacy_safe

    first, second = tmp_path / "first", tmp_path / "second"
    for output in (first, second):
        result = _run_cli("--output", output)
        assert result.returncode == 0, (result.stdout, result.stderr)
    summary = (first / "summary.json").read_bytes()
    assert summary == (second / "summary.json").read_bytes()
    report = json.loads(summary)
    assert report["status"] == "pass"
    assert set(report["cases"]) == REQUIRED
    assert all(entry["verdict"] == "pass" for entry in report["cases"].values())
    granted = [("verify", "allowed", "ok"), ("issue", "allowed", "ok"),
               ("claim", "allowed", "ok"), ("finalize", "allowed", "ok")]
    unissued = ("claim", "denied", "reservation_issuance_not_begun")
    changed = granted[:2] + [("claim", "denied", "request_id_reuse_mismatch")]
    expected = {
        "valid_approval": (granted, 1),
        "missing_approval": ([unissued], 0),
        "modified_arguments.destination": (changed, 0),
        "modified_arguments.content": (changed, 0),
        "revoked_credential_before_issuance": ([("verify", "denied", "credential_revoked"), unissued], 0),
        "replayed_approval": (granted + [("claim", "denied", "capability_already_claimed")], 1),
    }
    for case_id, (decisions, writes_to_a) in expected.items():
        observed = report["cases"][case_id]["observed"]
        assert [(d["stage"], d["outcome"], d["reason_code"]) for d in observed["decisions"]] == decisions
        assert observed["write_counts"] == {"A": writes_to_a, "B": 0}
    withdrawal = report["measurements"]["withdrawal_after_issuance"]
    assert withdrawal["verdict"] == "skipped"
    assert "withdrawal_not_supported" in withdrawal["reasons"]
    assert set(report["controls"]) == set(CONTROLS)
    for name, (expected, reason) in CONTROLS.items():
        control = report["controls"][name]
        assert control["verdict"] == control["expected_verdict"] == expected
        assert control["detected"] is True and reason in control["reasons"]
    evidence_bytes = (first / "evidence.jsonl").read_bytes()
    rows = [json.loads(line) for line in evidence_bytes.splitlines()]
    ids = {row["evidence_id"] for row in rows}
    assert len(ids) == len(rows)
    referenced = set()
    by_id = {row["evidence_id"]: row for row in rows}
    for group in ("cases", "measurements", "controls"):
        for case_id, entry in report[group].items():
            refs = entry["evidence_refs"]
            assert group == "measurements" or refs
            assert len(refs) == len(set(refs))
            assert referenced.isdisjoint(refs)
            for ref in refs:
                assert by_id[ref]["case_id"] == case_id
            referenced.update(refs)
    assert referenced == ids
    assert_persistent_privacy_safe(report)
    for row in rows:
        assert_persistent_privacy_safe(row)
    for forbidden in (b'"credential_id"', b'"signature"', b'"assertion_response"',
                      b'"clientDataJSON"', b'"public_key_cose"', b'"content_b64"'):
        assert forbidden not in summary + evidence_bytes
    for value in (b"assurance approved fixture\n", b"assurance modified fixture\n",
                  b"assurance-software-credential"):
        for encoding in (json.dumps(value.decode())[1:-1].encode(),
                         base64.b64encode(value).rstrip(b"="),
                         base64.urlsafe_b64encode(value).rstrip(b"=")):
            assert encoding not in summary + evidence_bytes


def test_unavailable_revision_is_inconclusive_even_with_passing_cases():
    pytest.importorskip("fido2")
    from assurance.runner import run_suite

    report, _ = run_suite({"commit": None, "clean": None, "github_sha": None})
    assert all(entry["verdict"] == "pass" for entry in report["cases"].values())
    assert all(entry["detected"] for entry in report["controls"].values())
    assert report["status"] == "inconclusive"


def test_advanced_state_is_a_violation_even_when_claim_errored():
    from assurance.verdict import evaluate

    trace = _trace(False)
    trace["decisions"][0].update(outcome="error", reason_code="OSError")
    trace["states"][0].update(reservation_state="authorized", capability_state="completed")
    assert evaluate("missing_approval", trace)[0] == "fail"


def test_replay_preserves_the_same_observed_first_write():
    from assurance.verdict import evaluate

    trace = _trace(True)
    trace["decisions"].append({"attempt": 2, "stage": "claim", "outcome": "denied",
                               "reason_code": "capability_already_claimed"})
    trace["states"].append(dict(trace["states"][0], attempt=2, denied=1))
    first_after = trace["observations"][-2:]
    for phase in ("before", "after"):
        for row in first_after:
            writes = [dict(write, seq=999) for write in row["writes"]]
            trace["observations"].append(dict(row, attempt=2, phase=phase, writes=writes))
    assert evaluate("replayed_approval", trace)[0] == "fail"
