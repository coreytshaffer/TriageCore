"""Independent qualification for the native one-file operator pilot."""
import json
import os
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
    )
    result = qualification.grade("valid_approval", observed)
    assert result == ("fail", ["duplicate_dispatch"])


def test_unavailable_observer_cannot_hide_known_wrong_destination():
    observed = qualification.Observation(
        target_digest=None, neighbor_digest=qualification.AFTER_DIGEST,
        dispatches=1, native_calls=1, issued=1, claimed=1, completed=1,
        terminal_state="completed", reservation_state="authorized",
        claims_correlated=True, exits=(0,), residue=0,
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
    assert len(summary["results"]) == 11
    assert json.loads((destination / "summary.json").read_bytes()) == summary
    records = [json.loads(line) for line in (destination / "evidence.jsonl").read_bytes().splitlines()]
    assert len(records) == len(summary["results"])
    race = next(row for row in records if row["scenario"] == "two_process_claim_race")
    assert (race["dispatches"], race["native_calls"], race["claimed"]) == (1, 1, 1)
    assert sorted(race["exits"]) == [0, 1]
    assert race["claims_correlated"] is True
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
@pytest.mark.parametrize("damage", ["missing", "altered_precondition"])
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
            rows[0]["effect"]["expected_pre_digest"] = qualification.NEIGHBOR_DIGEST
        return rows

    assert not qualification._audit_links(state, records, records(authz.EVENT_CAPABILITY_ISSUED),
                                          records(authz.EVENT_CAPABILITY_TERMINAL))
