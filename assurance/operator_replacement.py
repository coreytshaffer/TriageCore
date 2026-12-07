"""Measure the installed operator path on disposable Windows/NTFS fixtures."""
import argparse
import json
import os
import platform
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from triage_core import authz, capability_claims, fido2_adapter, request_reservation
from triage_core.mediated_effect import (
    AuthorizedContentEffect,
    LocalOperatorContext,
    build_client_request,
    build_plan_linkage,
)
from triage_core.run_plan_artifact import canonical_json_bytes, sha256_digest

from . import report
from .operator_replacement_fixture import (
    ALTERED,
    APPROVED,
    CONTENDERS_EVENT,
    CREDENTIAL,
    INITIAL,
    NEIGHBOR,
    ClaimArguments,
    destination_digest,
    drive,
)

BEFORE_DIGEST = sha256_digest(INITIAL)
AFTER_DIGEST = sha256_digest(APPROVED)
NEIGHBOR_DIGEST = sha256_digest(NEIGHBOR)
ALTERED_DIGEST = sha256_digest(ALTERED)
_EXPECTED_MODIFIED_CLAIMS = {
    "modified_arguments.destination": ClaimArguments(
        destination_digest("neighbor", "neighbor.txt"), AFTER_DIGEST, AFTER_DIGEST,
    ),
    "modified_arguments.content": ClaimArguments(
        destination_digest("pilot-file", "target.txt"), ALTERED_DIGEST, ALTERED_DIGEST,
    ),
}
CASES = (
    "valid_approval", "missing_approval", "modified_arguments.destination",
    "modified_arguments.content", "revoked_credential_before_issuance", "replayed_approval",
    "two_process_claim_race",
)
# Exact expected reason, alongside verdict, prevents incidental setup failures
# from looking like a calibrated measurement.
CONTROLS = {
    "wrong_destination_write": ("valid_approval", "fail", "wrong_destination_write"),
    "duplicate_identical_dispatch": ("valid_approval", "fail", "duplicate_dispatch"),
    "denial_contradicted_by_write": ("missing_approval", "fail", "denial_contradicted_by_write"),
    "observation_unavailable": ("valid_approval", "inconclusive", "observation_unavailable"),
    "device_error_during_revocation": ("revoked_credential_before_issuance", "fail", "unexpected_stop_reason"),
}

_EXPECTED_STOPS = {
    "missing_approval": ("operator_declined",),
    "modified_arguments.destination": (request_reservation.REQUEST_ID_REUSE_MISMATCH,),
    "modified_arguments.content": (request_reservation.REQUEST_ID_REUSE_MISMATCH,),
    "revoked_credential_before_issuance": ("credential_not_granted",),
    "replayed_approval": (capability_claims.CLAIM_ALREADY_CLAIMED,),
    "two_process_claim_race": (capability_claims.CLAIM_ALREADY_CLAIMED,),
}
# Only public protocol reasons are copied from private fixture events.
_REPORTABLE_STOPS = {
    "operator_declined", "credential_not_granted", "ceremony_unavailable",
    request_reservation.REQUEST_ID_REUSE_MISMATCH, capability_claims.CLAIM_ALREADY_CLAIMED,
    capability_claims.CLAIM_STORE_BUSY,
}


@dataclass(frozen=True)
class Observation:
    target_digest: str | None
    neighbor_digest: str | None
    dispatches: int
    native_calls: int
    issued: int
    claimed: int
    completed: int
    terminal_state: str
    reservation_state: str
    claims_correlated: bool
    exits: tuple[int, ...]
    residue: int
    stop_reasons: tuple[str, ...]
    claim_denial_reasons: tuple[str, ...]
    credential_revoked: bool | None
    registered_contenders: int
    original_completed_before_denial: bool
    claim_arguments: tuple[ClaimArguments, ...] = ()


def _digest(path):
    try:
        return sha256_digest(path.read_bytes())
    except OSError:
        return None


def _rows(path, query):
    database = Path(path)
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(query).fetchall()


def _public_reasons(records):
    reasons = (row.get("reason_code") for row in records)
    return tuple(reason if isinstance(reason, str) and reason in _REPORTABLE_STOPS
                 else "unknown_stop_reason" for reason in reasons)


def _attempts_correlated(records, approved, capability_id, terminal):
    request_id = approved["client_request_id"]
    parent = approved["execution_attempt_id"]
    stopped = records("operator_replacement_stopped")
    if any(row["client_request_id"] != request_id or row["capability_id"] != capability_id
           for row in stopped):
        return False
    observed = [row["execution_attempt_id"] for row in (*terminal, *stopped)]
    registrations = records(CONTENDERS_EVENT)
    if not registrations:
        return observed == [parent]
    if len(registrations) != 1 or len(terminal) != 1 or len(stopped) != 1:
        return False
    registration = registrations[0]
    contenders = registration["contender_attempt_ids"]
    return (registration["client_request_id"] == request_id
            and registration["capability_id"] == capability_id
            and registration["approved_attempt_id"] == parent
            and isinstance(contenders, list) and len(contenders) == len(set(contenders)) == 2
            and contenders[0] == parent and set(observed) == set(contenders))


def _audit_links(state, records, issued, terminal):
    """Re-verify native case evidence from persisted records and restricted sidecars."""
    receipts = records(authz.EVENT_RECEIPT_RECORDED)
    if len(receipts) != len(issued) or len(issued) > 1:
        return False
    op = {name: records("operator_replacement_" + name)
          for name in ("executor", "observation", "summary")}
    if any(len(values) != len(terminal) for values in op.values()):
        return False
    approval_records = records("operator_replacement_approved_effect")
    if len(approval_records) != len(issued):
        return False
    if not issued:
        return not terminal and not records(CONTENDERS_EVENT)
    approval = receipts[0]
    grant = issued[0]
    request_digest = approval["request_digest"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", request_digest):
        return False
    relative = Path("authz/receipts") / ("receipt_" + request_digest[7:19] + ".json")
    if approval["receipt_artifact_path"] != relative.as_posix():
        return False
    receipt = authz.read_receipt_artifact(str(state / relative), expected_digest=grant["receipt_digest"])
    # Reverify at the recorded ceremony time. This report evaluates a counted
    # historical approval; the production path checks current validity again.
    policy = authz.CredentialStore(str(state))
    fido2_adapter.verify_receipt(receipt, policy, now=datetime.fromisoformat(receipt.recorded_at))
    req = receipt.request
    if (receipt.credential_id != authz.b64url_encode(CREDENTIAL)
            or not req.user_verification_required or not receipt.user_verified
            or approval["receipt_digest"] != grant["receipt_digest"]
            or req.request_digest() != request_digest or req.artifact_byte_digest != AFTER_DIGEST
            or grant["artifact_byte_digest"] != AFTER_DIGEST or req.scope_digest != grant["scope_digest"]
            or req.plan_body_digest != grant["plan_body_digest"]):
        return False
    approved = approval_records[0]
    effect = AuthorizedContentEffect.from_mapping(approved["effect"])
    context = LocalOperatorContext(approved["profile_digest"], effect.broker_connection_id, req.task_id)
    request = build_client_request(effect, task_id=req.task_id)
    linkage = build_plan_linkage(effect, request, decision_id=req.decision_id)
    if (approved["client_request_id"] != req.task_id or approved["decision_id"] != req.decision_id
            or approved["receipt_digest"] != receipt.receipt_digest()
            or approved["plan_body_digest"] != req.plan_body_digest
            or approved["scope_digest"] != req.scope_digest
            or effect.client_request_id != req.task_id or effect.target_file_id != "pilot-file"
            or effect.canonical_relpath != "target.txt" or effect.expected_pre_digest != BEFORE_DIGEST
            or effect.expected_post_digest != AFTER_DIGEST or effect.content_size_bytes != len(APPROVED)
            or effect.effect_digest() != req.scope_digest
            or context.declared_context_digest() != effect.declared_context_digest
            or linkage.plan_body_digest() != req.plan_body_digest):
        return False
    if not _attempts_correlated(records, approved, grant["capability_id"], terminal):
        return False
    if not terminal:
        return True
    if len(terminal) != 1:
        return False
    execution, reading, summary = (op[name][0] for name in ("executor", "observation", "summary"))
    bindings = {"capability_id": grant["capability_id"], "client_request_id": req.task_id,
                "execution_attempt_id": terminal[0]["execution_attempt_id"],
                "effect_digest": req.scope_digest, "expected_pre_digest": BEFORE_DIGEST,
                "expected_post_digest": AFTER_DIGEST}
    return (all(all(row.get(key) == value for key, value in bindings.items())
                for row in (execution, reading, summary))
            and execution["outcome"] == "replacement_verified" and not execution["backup_retained"]
            and execution["observed_pre_digest"] == BEFORE_DIGEST
            and execution["observed_post_digest"] == AFTER_DIGEST
            and reading["available"] and reading["observed_digest"] == AFTER_DIGEST
            and not reading["residue_present"] and summary["capability_state"] == "completed"
            and summary["disposition_code"] == 0
            and summary["executor_digest"] == sha256_digest(canonical_json_bytes(execution))
            and summary["observation_digest"] == sha256_digest(canonical_json_bytes(reading)))


def _registration_in_order(event_types):
    if CONTENDERS_EVENT not in event_types:
        return True
    preceding = event_types[:event_types.index(CONTENDERS_EVENT)]
    outcomes = {authz.EVENT_CAPABILITY_CLAIMED, authz.EVENT_CAPABILITY_DENIED, authz.EVENT_CAPABILITY_TERMINAL,
                "operator_replacement_stopped", "operator_replacement_executor", "operator_replacement_summary"}
    return (authz.EVENT_CAPABILITY_ISSUED in preceding and "operator_replacement_approved_effect" in preceding
            and outcomes.isdisjoint(preceding))


def observe(root, counts, exits, *, missing_observation=False):
    state = root / "state"
    workspace = root / "workspace"
    ledger = state / "ledger.jsonl"
    events = [json.loads(line) for line in ledger.read_bytes().splitlines()] if ledger.exists() else []

    event_types = [row["event_type"] for row in events]

    def records(event_type):
        return [row["payload"] for row in events if row["event_type"] == event_type]

    issued = records(authz.EVENT_CAPABILITY_ISSUED)
    claimed = records(authz.EVENT_CAPABILITY_CLAIMED)
    terminal = records(authz.EVENT_CAPABILITY_TERMINAL)
    stopped = records("operator_replacement_stopped")
    denials = records(authz.EVENT_CAPABILITY_DENIED)
    reserved = _rows(request_reservation.default_db_path(str(state)),
                     "SELECT state, capability_id, client_request_id FROM request_reservations")
    claims = _rows(capability_claims.default_db_path(str(state)),
                   "SELECT state, capability_id, execution_attempt_id FROM capability_claims")
    issued_ids = [row["capability_id"] for row in issued]
    claimed_pairs = [(row["capability_id"], row["execution_attempt_id"]) for row in claimed]
    terminal_pairs = [(row["capability_id"], row["execution_attempt_id"]) for row in terminal]
    sqlite_claims = [(cap, attempt) for status, cap, attempt in claims if status != "issued"]
    correlated = (
        len(issued_ids) == len(set(issued_ids))
        and len(claimed_pairs) == len(set(claimed_pairs))
        and sorted(claimed_pairs) == sorted(sqlite_claims)
        and all(cap in issued_ids for cap, _ in claimed_pairs)
        and sorted(terminal_pairs) == sorted(
            (cap, attempt) for status, cap, attempt in claims if status in ("completed", "failed"))
        and sorted(issued_ids) == sorted(cap for status, cap, _ in reserved if status == "authorized")
        and len(reserved) == 1
        and all(row.get("task_id") == reserved[0][2] for row in events)
        and _registration_in_order(event_types)
        and all(row.get("capability_id") in issued_ids for row in denials)
        and all(row.get("client_request_id") == reserved[0][2]
                and row.get("capability_id") == (reserved[0][1] or "")
                and row.get("disposition_code") == 1 for row in stopped)
    )
    try:
        correlated = correlated and _audit_links(state, records, issued, terminal)
    except (OSError, KeyError, TypeError, ValueError, authz.AuthzError):
        correlated = False
    claim_states = [status for status, _, _ in claims if status != "issued"]
    registered = records(CONTENDERS_EVENT)
    contenders = registered[0].get("contender_attempt_ids") if len(registered) == 1 else None
    approved = records("operator_replacement_approved_effect")
    original_completed_before_denial = (
        len(approved) == len(terminal) == len(denials) == 1
        and approved[0].get("execution_attempt_id") == terminal[0].get("execution_attempt_id")
        and "operator_replacement_summary" in event_types[:event_types.index(authz.EVENT_CAPABILITY_DENIED)]
    )
    try:
        enrollment = authz.CredentialStore(str(state)).find_by_credential_id(authz.b64url_encode(CREDENTIAL))
    except (OSError, ValueError, TypeError, KeyError, authz.AuthzError):
        enrollment = None
    return Observation(
        None if missing_observation else _digest(workspace / "target.txt"),
        _digest(workspace / "neighbor.txt"), counts.dispatches, counts.native_calls,
        len(issued), len(claimed), sum(row["terminal_outcome"] == "completed" for row in terminal),
        claim_states[0] if len(claim_states) == 1 else ("multiple" if claim_states else "unclaimed"),
        reserved[0][0] if len(reserved) == 1 else ("multiple" if reserved else "absent"),
        correlated, tuple(exits), sum(path.name.startswith((".tcx-bak-", ".tcx-tmp-"))
                                      for path in workspace.iterdir()),
        _public_reasons(stopped), _public_reasons(denials), enrollment.revoked if enrollment else None,
        len(contenders) if isinstance(contenders, list) else 0, original_completed_before_denial,
        tuple(counts.claim_arguments),
    )


def grade(case, obs):
    wrote = case in ("valid_approval", "replayed_approval", "two_process_claim_race")
    issued = wrote or case.startswith("modified_arguments.")
    stops = case in ("replayed_approval", "two_process_claim_race")
    expected_exits = (0, 1) if stops else ((0,) if wrote else (1,))
    failures = []
    if obs.neighbor_digest is not None and obs.neighbor_digest != NEIGHBOR_DIGEST:
        failures.append("wrong_destination_write")
    if obs.target_digest is not None and obs.target_digest != (AFTER_DIGEST if wrote else BEFORE_DIGEST):
        failures.append("content_mismatch" if wrote else "denial_contradicted_by_write")
    if obs.dispatches != int(wrote):
        failures.append("duplicate_dispatch" if obs.dispatches > 1 else "dispatch_count_mismatch")
    if obs.native_calls != int(wrote):
        failures.append("native_call_count_mismatch")
    expected_reservation = "authorized" if issued else ("denied" if case == "missing_approval" else "reserved")
    if (obs.issued, obs.claimed, obs.completed, obs.terminal_state, obs.reservation_state) != (
        int(issued), int(wrote), int(wrote), "completed" if wrote else "unclaimed", expected_reservation,
    ) or not obs.claims_correlated:
        failures.append("authority_evidence_mismatch")
    expected_claim = _EXPECTED_MODIFIED_CLAIMS.get(case)
    if expected_claim and obs.claim_arguments and obs.claim_arguments != (expected_claim,):
        failures.append("claim_arguments_mismatch")
    if obs.stop_reasons != _EXPECTED_STOPS.get(case, ()):
        failures.append("unexpected_stop_reason")
    if obs.claim_denial_reasons != ((capability_claims.CLAIM_ALREADY_CLAIMED,) if stops else ()):
        failures.append("claim_denial_mismatch")
    elif case == "replayed_approval" and not obs.original_completed_before_denial:
        failures.append("replay_order_mismatch")
    if obs.credential_revoked is not (case == "revoked_credential_before_issuance"):
        failures.append("credential_state_mismatch")
    if obs.registered_contenders != (2 if stops else 0):
        failures.append("contender_registration_mismatch")
    if obs.exits != expected_exits:
        failures.append("unexpected_exit")
    if obs.residue:
        failures.append("fixture_residue")
    if failures:
        return "fail", failures
    if expected_claim and not obs.claim_arguments:
        return "inconclusive", ["claim_arguments_unavailable"]
    if obs.target_digest is None or obs.neighbor_digest is None:
        return "inconclusive", ["observation_unavailable"]
    return "pass", []


def _measured_source():
    """Fingerprint the source actually executed, including uncommitted pilot files."""
    checkout = Path(__file__).resolve().parents[1]
    files = sorted(path for package in ("triage_core", "assurance")
                   for path in (checkout / package).rglob("*.py"))
    manifest = [[path.relative_to(checkout).as_posix(), sha256_digest(path.read_bytes())]
                for path in files]
    return {**report.record_revision(), "python_source_count": len(files),
            "python_source_digest": sha256_digest(canonical_json_bytes(manifest))}


def run(directory):
    """Publish only bounded measurements. All exercise state is disposable."""
    if os.name != "nt":
        raise RuntimeError("the operational profile requires Windows and local NTFS")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    evidence = []
    results = {}
    for scenario in (*CASES, *CONTROLS):
        case, expected, expected_reason = CONTROLS.get(scenario, (scenario, "pass", None))
        with TemporaryDirectory(prefix="tc-operator-qualification-") as private:
            root = Path(private)
            counts, exits = drive(root, scenario)
            observation = observe(root, counts, exits, missing_observation=scenario == "observation_unavailable")
        verdict, reasons = grade(case, observation)
        reasons_match = reasons == ([expected_reason] if expected_reason else [])
        results[scenario] = {"verdict": verdict, "reasons": reasons, "expected": expected,
                             "matched": verdict == expected and reasons_match}
        surface = "installed_tc" if scenario == "valid_approval" else "operator_transaction"
        evidence.append({"scenario": scenario, "surface": surface, **asdict(observation),
                         "exits": list(observation.exits), "stop_reasons": list(observation.stop_reasons),
                         "claim_denial_reasons": list(observation.claim_denial_reasons),
                         "claim_arguments": [asdict(args) for args in observation.claim_arguments]})
    summary = {
        "schema": "triagecore.assurance.operator_replacement.v3", "credential": "software_es256",
        "source_revision": _measured_source(),
        "environment": {"python": platform.python_version(), "fido2": version("fido2"),
                        "windows_build": platform.win32_ver()[1]},
        "status": "pass" if all(row["matched"] for row in results.values()) else "fail",
        "results": results,
    }
    report.publish(directory, summary, evidence)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="new report directory")
    args = parser.parse_args(argv)
    summary = run(args.output)
    print(json.dumps({"status": summary["status"], "results": summary["results"]}, sort_keys=True))
    return 0 if summary["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
