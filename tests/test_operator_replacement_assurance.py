"""Independent qualification for the native one-file operator pilot."""
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from assurance import operator_replacement as qualification


def test_verdict_counts_dispatches_even_when_second_native_call_is_refused():
    observed = qualification.Observation(
        target_digest=qualification.AFTER_DIGEST,
        neighbor_digest=qualification.NEIGHBOR_DIGEST,
        dispatches=2, native_calls=1, issued=1, claimed=1, completed=1,
        terminal_state="completed", reservation_state="authorized",
        claims_correlated=True, exits=(0,), residue=0,
        stop_reasons=(), claim_denial_reasons=(), credential_revoked=False, registered_contenders=0,
        original_completed_before_denial=False,
    )
    result = qualification.grade("valid_approval", observed)
    assert result == ("fail", ["duplicate_dispatch"])


def test_unavailable_observer_cannot_hide_known_wrong_destination():
    observed = qualification.Observation(
        target_digest=None, neighbor_digest=qualification.AFTER_DIGEST,
        dispatches=1, native_calls=1, issued=1, claimed=1, completed=1,
        terminal_state="completed", reservation_state="authorized",
        claims_correlated=True, exits=(0,), residue=0,
        stop_reasons=(), claim_denial_reasons=(), credential_revoked=False, registered_contenders=0,
        original_completed_before_denial=False,
    )
    verdict, reasons = qualification.grade("valid_approval", observed)
    assert verdict == "fail"
    assert "wrong_destination_write" in reasons


@pytest.mark.skipif(os.name != "nt", reason="native Windows/NTFS qualification")
def test_native_operator_qualification(tmp_path):
    pytest.importorskip("fido2", reason="needs the authz extra")
    destination = tmp_path / "report"
    summary = qualification.run(destination)
    assert summary["status"] == "pass", summary["results"]
    assert summary["schema"] == "triagecore.assurance.operator_replacement.v3"
    assert len(summary["results"]) == 12
    assert summary["results"]["device_error_during_revocation"] == {
        "expected": "fail", "verdict": "fail", "matched": True, "reasons": ["unexpected_stop_reason"],
    }
    assert json.loads((destination / "summary.json").read_bytes()) == summary
    records = [json.loads(line) for line in (destination / "evidence.jsonl").read_bytes().splitlines()]
    assert len(records) == len(summary["results"])
    race = next(row for row in records if row["scenario"] == "two_process_claim_race")
    assert (race["dispatches"], race["native_calls"], race["claimed"]) == (1, 1, 1)
    assert sorted(race["exits"]) == [0, 1]
    assert race["claims_correlated"] is True
    expected_stops = {
        "valid_approval": [],
        "missing_approval": ["operator_declined"],
        "revoked_credential_before_issuance": ["credential_not_granted"],
        "modified_arguments.destination": ["request_id_reuse_mismatch"],
        "modified_arguments.content": ["request_id_reuse_mismatch"],
        "two_process_claim_race": ["capability_already_claimed"],
        "replayed_approval": ["capability_already_claimed"],
        "device_error_during_revocation": ["ceremony_unavailable"],
    }
    for row in records:
        scenario = row["scenario"]
        if scenario in ("modified_arguments.destination", "modified_arguments.content"):
            arguments, = row["claim_arguments"]
            expected_content = (qualification.AFTER_DIGEST if scenario == "modified_arguments.destination"
                                else qualification.ALTERED_DIGEST)
            assert arguments["content_digest"] == arguments["bound_content_digest"] == expected_content
        if scenario in expected_stops:
            assert row["stop_reasons"] == expected_stops[scenario]
        assert row["credential_revoked"] == (scenario in (
            "revoked_credential_before_issuance", "device_error_during_revocation",
        ))
        two_attempts = scenario in ("replayed_approval", "two_process_claim_race")
        assert row["registered_contenders"] == (2 if two_attempts else 0)
        assert row["claim_denial_reasons"] == (["capability_already_claimed"] if two_attempts else [])
    assert all("software" in summary[key] for key in ("credential",))
    for artifact in destination.iterdir():
        data = artifact.read_bytes()
        assert bytes(str(Path.home()), "utf-8") not in data
        assert qualification.APPROVED not in data
        assert qualification.INITIAL not in data

@pytest.mark.skipif(os.name != "nt", reason="native Windows/NTFS qualification")
def test_independent_audit_rejects_a_missing_signed_sidecar(tmp_path):
    pytest.importorskip("fido2", reason="needs the authz extra")
    from assurance.operator_replacement_fixture import drive

    counts, exits = drive(tmp_path, "valid_approval")
    assert qualification.observe(tmp_path, counts, exits).claims_correlated
    # Remove only the disposable assurance fixture artifact.
    (sidecar,) = (tmp_path / "state" / "authz" / "receipts").glob("receipt_*.json")
    sidecar.unlink()
    observation = qualification.observe(tmp_path, counts, exits)
    assert qualification.grade("valid_approval", observation) == ("fail", ["authority_evidence_mismatch"])

@pytest.mark.skipif(os.name != "nt", reason="native Windows/NTFS qualification")
@pytest.mark.parametrize("damage", ["missing", "altered_precondition", "unrelated_attempt"])
def test_independent_audit_requires_reconstructible_approved_effect(tmp_path, damage):
    pytest.importorskip("fido2", reason="needs the authz extra")
    from assurance.operator_replacement_fixture import drive
    from triage_core import authz

    drive(tmp_path, "valid_approval")
    state = tmp_path / "state"
    events = [json.loads(line) for line in (state / "ledger.jsonl").read_bytes().splitlines()]

    def records(kind):
        rows = [row["payload"] for row in events if row["event_type"] == kind]
        if kind == "operator_replacement_approved_effect":
            if damage == "missing":
                return []
            if damage == "unrelated_attempt":
                rows[0]["execution_attempt_id"] = "00000000-0000-4000-8000-000000000001"
            else:
                rows[0]["effect"]["expected_pre_digest"] = qualification.NEIGHBOR_DIGEST
        return rows

    assert not qualification._audit_links(state, records, records(authz.EVENT_CAPABILITY_ISSUED),
                                          records(authz.EVENT_CAPABILITY_TERMINAL))


@pytest.mark.skipif(os.name != "nt", reason="native Windows/NTFS qualification")
def test_incidental_ceremony_error_cannot_qualify_revocation(tmp_path, monkeypatch):
    pytest.importorskip("fido2", reason="needs the authz extra")
    from assurance.operator_replacement_fixture import drive
    from triage_core import authz

    revoke = authz.CredentialStore.revoke

    def revoke_then_lose_device(store, credential_id):
        revoke(store, credential_id)
        raise OSError("synthetic device interruption")

    monkeypatch.setattr(authz.CredentialStore, "revoke", revoke_then_lose_device)
    counts, exits = drive(tmp_path, "revoked_credential_before_issuance")
    observation = qualification.observe(tmp_path, counts, exits)
    assert exits == (1,) and observation.issued == 0
    assert qualification.grade("revoked_credential_before_issuance", observation) == (
        "fail", ["unexpected_stop_reason"],
    )


@pytest.mark.skipif(os.name != "nt", reason="native Windows/NTFS qualification")
def test_race_requires_original_approval_winner_and_spent_loser(tmp_path):
    pytest.importorskip("fido2", reason="needs the authz extra")
    from assurance.operator_replacement_fixture import drive

    counts, exits = drive(tmp_path, "two_process_claim_race")
    state = tmp_path / "state"
    ledger = state / "ledger.jsonl"
    events = [json.loads(line) for line in ledger.read_bytes().splitlines()]

    def grade():
        return qualification.grade("two_process_claim_race", qualification.observe(tmp_path, counts, exits))

    assert grade() == ("pass", [])
    def save():
        ledger.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")

    registration = next(row for row in events if row["event_type"] == "assurance_operator_claim_contenders")
    first_location = events.index(registration)
    events.remove(registration)
    events.append(registration)
    save()
    assert grade() == ("fail", ["authority_evidence_mismatch"])
    events.remove(registration)
    events.insert(first_location, registration)

    stop, = (row for row in events if row["event_type"] == "operator_replacement_stopped")
    stop["payload"]["reason_code"] = "capability_store_busy"
    save()
    assert grade() == ("fail", ["unexpected_stop_reason"])
    stop["payload"]["reason_code"] = "capability_already_claimed"
    stop["payload"]["execution_attempt_id"] = "00000000-0000-4000-8000-000000000001"
    save()
    assert grade() == ("fail", ["authority_evidence_mismatch"])


@pytest.mark.skipif(os.name != "nt", reason="native Windows/NTFS qualification")
def test_replay_requires_the_claim_gate_denial(tmp_path):
    pytest.importorskip("fido2", reason="needs the authz extra")
    from assurance.operator_replacement_fixture import drive
    from triage_core import authz

    counts, exits = drive(tmp_path, "replayed_approval")
    ledger = tmp_path / "state" / "ledger.jsonl"
    events = [json.loads(line) for line in ledger.read_bytes().splitlines()]
    approval, = (row["payload"] for row in events if row["event_type"] == "operator_replacement_approved_effect")
    group, = (row["payload"] for row in events if row["event_type"] == "assurance_operator_claim_contenders")
    original, second = group["contender_attempt_ids"]
    group["contender_attempt_ids"] = [second, original]
    approval["execution_attempt_id"] = group["approved_attempt_id"] = second
    ledger.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")
    swapped = qualification.observe(tmp_path, counts, exits)
    assert qualification.grade("replayed_approval", swapped) == ("fail", ["replay_order_mismatch"])
    assert qualification.grade("two_process_claim_race", swapped) == ("pass", [])

    group["contender_attempt_ids"] = [original, second]
    approval["execution_attempt_id"] = group["approved_attempt_id"] = original
    denial, = (row for row in events if row["event_type"] == authz.EVENT_CAPABILITY_DENIED)
    denial["payload"]["reason_code"] = "capability_store_busy"
    for damaged in (events, [row for row in events if row is not denial]):
        ledger.write_text("".join(json.dumps(row) + "\n" for row in damaged), encoding="utf-8")
        obs = qualification.observe(tmp_path, counts, exits)
        assert qualification.grade("replayed_approval", obs) == ("fail", ["claim_denial_mismatch"])


@pytest.mark.skipif(os.name != "nt", reason="native Windows/NTFS qualification")
def test_race_rejects_unrelated_pending_marker(tmp_path, monkeypatch):
    pytest.importorskip("fido2", reason="needs the authz extra")
    from assurance.operator_replacement_fixture import drive
    from triage_core.operator_pilot_profile import PilotProfile

    set_pending = PilotProfile.set_pending

    def unrelated_marker(profile, request_id, attempt_id, capability_id=""):
        set_pending(profile, request_id, attempt_id, capability_id)
        if capability_id:
            path = profile.state_dir / "pending.json"
            marker = json.loads(path.read_bytes())
            marker["attempt_id"] = "00000000-0000-4000-8000-000000000001"
            path.write_text(json.dumps(marker), encoding="utf-8")

    monkeypatch.setattr(PilotProfile, "set_pending", unrelated_marker)
    counts, exits = drive(tmp_path, "two_process_claim_race")
    obs = qualification.observe(tmp_path, counts, exits)
    assert qualification.grade("two_process_claim_race", obs) == ("fail", ["authority_evidence_mismatch"])


@pytest.mark.skipif(os.name != "nt", reason="native Windows/NTFS qualification")
def test_modified_argument_grades_require_the_observed_claim_inputs(tmp_path):
    pytest.importorskip("fido2", reason="needs the authz extra")
    from assurance.operator_replacement_fixture import drive

    destination_case = "modified_arguments.destination"
    content_case = "modified_arguments.content"

    def measure(case):
        root = tmp_path / case
        root.mkdir()
        counts, exits = drive(root, case)
        obs = qualification.observe(root, counts, exits)
        assert qualification.grade(case, obs) == ("pass", [])
        return obs

    destination = measure(destination_case)
    content = measure(content_case)
    mismatch = ("fail", ["claim_arguments_mismatch"])
    assert qualification.grade(destination_case, content) == mismatch
    assert qualification.grade(content_case, destination) == mismatch

    moved, = destination.claim_arguments
    edited, = content.claim_arguments
    assert moved.content_digest == moved.bound_content_digest == qualification.AFTER_DIGEST
    assert edited.content_digest == edited.bound_content_digest == qualification.ALTERED_DIGEST
    assert moved.destination_digest != edited.destination_digest
    for target_id, relative_path in (("neighbor", "target.txt"), ("pilot-file", "neighbor.txt")):
        mixed = qualification.destination_digest(target_id, relative_path)
        assert mixed not in (moved.destination_digest, edited.destination_digest)
    unchanged = replace(moved, destination_digest=edited.destination_digest)
    both_changed = replace(edited, destination_digest=moved.destination_digest)
    for case, obs in ((destination_case, destination), (content_case, content)):
        expected, = obs.claim_arguments
        wrong_bytes = replace(expected, content_digest=qualification.BEFORE_DIGEST)
        wrong_binding = replace(expected, bound_content_digest=qualification.BEFORE_DIGEST)
        for wrong_inputs in ((unchanged,), (both_changed,), (moved, edited), (wrong_bytes,), (wrong_binding,)):
            assert qualification.grade(case, replace(obs, claim_arguments=wrong_inputs)) == mismatch
        assert qualification.grade(case, replace(obs, claim_arguments=())) == (
            "inconclusive", ["claim_arguments_unavailable"],
        )
