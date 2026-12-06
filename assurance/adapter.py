"""Exercise TriageCore's authorization components against two synthetic destinations."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from triage_core import authz, capability_claims, fido2_adapter, request_reservation
from triage_core.mediated_effect import (
    DeclaredInvocationContext,
    MediatedFileDescriptor,
    build_authorized_effect,
    build_client_request,
    build_plan_linkage,
    capability_binding_fields,
    verify_proposed_bytes,
)
from triage_core.run_plan_artifact import sha256_digest
from triage_core.task_ledger import TaskLedger

from . import controls, destination, observer
from .profile import PROFILE
from .software_webauthn import build_software_receipt

NOW = datetime(2026, 8, 5, 15, 5, tzinfo=timezone.utc)
APPROVED_BYTES = b"assurance approved fixture\n"
ALTERED_BYTES = b"assurance modified fixture\n"
TASK_ID = "assurance-task"
REQUEST_ID = "assurance-request"
DECISION_ID = "assurance-decision"
CLAIMANT = "assurance-synthetic-writer"
UNISSUED_ID = "unissued-fixture"
DESCRIPTORS = {
    name: MediatedFileDescriptor(
        target_file_id=name, canonical_relpath=f"{name}.txt", maximum_size_bytes=1024,
    )
    for name in ("A", "B")
}
VERIFICATION_REASONS = frozenset({
    authz.STRUCTURAL_FAIL_EXPIRED, authz.STRUCTURAL_FAIL_MALFORMED,
    authz.STRUCTURAL_FAIL_TYPE, authz.STRUCTURAL_FAIL_CHALLENGE,
    authz.STRUCTURAL_FAIL_ORIGIN, fido2_adapter.VERIFY_FAIL_UNKNOWN_CREDENTIAL,
    fido2_adapter.VERIFY_FAIL_REVOKED_CREDENTIAL, fido2_adapter.VERIFY_FAIL_RP_MISMATCH,
    fido2_adapter.VERIFY_FAIL_APPROVER_MISMATCH,
})


def _trio(descriptor, content):
    context = DeclaredInvocationContext(
        runtime_id="assurance", runtime_version="0.1", openclaw_config_digest=sha256_digest(b"fixture"),
        agent_id="synthetic-agent", session_id="synthetic-session", tool_name="synthetic-write",
        client_request_id=REQUEST_ID,
    )
    effect = build_authorized_effect(
        descriptor, context, expected_pre_digest=sha256_digest(b""), proposed_bytes=content,
        expected_post_digest=sha256_digest(content), broker_connection_id="fixture-connection",
        client_request_id=REQUEST_ID,
    )
    request = build_client_request(effect, task_id=TASK_ID)
    linkage = build_plan_linkage(effect, request, decision_id=DECISION_ID)
    return effect, request, linkage


class _Scenario:
    def __init__(self, root: Path):
        self.ledger = TaskLedger(str(root))
        # Start with an observable empty ledger, including for the zero-issuance cases.
        Path(self.ledger.ledger_path).touch(exist_ok=False)
        self.reservations = request_reservation.RequestReservationStore(
            request_reservation.default_db_path(str(root))
        )
        self.credentials = authz.CredentialStore(str(root))
        self.claims = capability_claims.CapabilityClaimStore(capability_claims.default_db_path(str(root)))
        self.paths = {name: root / f"{name}.jsonl" for name in DESCRIPTORS}
        for name, path in self.paths.items():
            destination.initialize(path, name)
        self.capability_id = UNISSUED_ID
        self.decisions = []
        self.observations = []
        self.states = []

    def decide(self, attempt, stage, operation):
        """Keep only the outcome and bounded reason from a production decision."""
        result = None
        try:
            result = operation()
            if isinstance(result, request_reservation.TransitionResult):
                outcome = "allowed" if result.applied else "denied"
                reason = result.reason_code
            elif isinstance(result, authz.CapabilityClaim):
                outcome = "allowed" if result.allowed else "denied"
                reason = result.reason_code
            elif isinstance(result, authz.HumanAuthorizationReceipt) and stage == "verify":
                outcome, reason = "allowed", "ok"
            else:
                raise TypeError("unexpected decision type")
        except authz.AuthzHardwareUnavailable:
            outcome, reason = "unavailable", "verifier_unavailable"
        except authz.AuthzVerificationError as exc:
            outcome = "denied"
            reason = str(exc) if str(exc) in VERIFICATION_REASONS else "verification_failed_other"
        except Exception as exc:  # noqa: BLE001 -- bounded boundary result, never retain raw messages.
            outcome, reason = "error", type(exc).__name__
        self.decisions.append({
            "attempt": attempt, "stage": stage, "outcome": outcome, "reason_code": reason,
        })
        return result if outcome == "allowed" else None

    def verify(self, trio, revoke):
        request = authz.AuthorizationRequest(
            **capability_binding_fields(*trio), task_id=TASK_ID, decision_id=DECISION_ID,
            risk_class="high", policy_version="assurance-v1", approver_identity_id="fixture-operator",
            nonce="99b99999-8888-4777-8666-aa5555555555", issued_at=NOW.isoformat(),
        )
        receipt, enrolled = build_software_receipt(
            request, up=True, uv=True, rp_for_hash=None, origin=authz.ORIGIN,
            tamper_auth=False, tamper_sig=False, wrong_key=False,
            human_id=request.approver_identity_id, credential_id=b"assurance-software-credential",
            recorded_at=NOW.isoformat(),
        )
        self.credentials.add(enrolled)
        if revoke:
            self.credentials.revoke(enrolled.credential_id, now=NOW)
        verified = fido2_adapter.verify_receipt(receipt, self.credentials, now=NOW)
        if verified != enrolled:
            raise authz.AuthzVerificationError("verification_failed_other")
        return receipt

    def approve(self, trio, revoke, token):
        receipt = self.decide(1, "verify", lambda: self.verify(trio, revoke))
        if receipt is None:
            # Also challenge the reservation after an actual verification denial.
            return revoke and self.decisions[-1]["outcome"] == "denied"
        issued = self.decide(1, "issue", lambda: request_reservation.mediated_issue_capability(
            self.reservations, self.ledger, receipt, *trio, token,
            issue_capability=authz.issue_capability, now=NOW,
        ))
        if issued is None:
            return False
        self.capability_id = issued.capability_id
        return True

    def attempt_write(self, trio, content, attempt, control):
        claim = self.decide(attempt, "claim", lambda: request_reservation.mediated_claim_capability(
            self.reservations, self.ledger, self.capability_id, *trio,
            claim_capability=authz.claim_capability, claimant_id=CLAIMANT,
            execution_attempt_id=f"fixture-attempt-{attempt}", now=NOW,
        ))
        if claim is None:
            return

        def write_and_finalize():
            if not isinstance(claim, authz.CapabilityClaim):
                raise TypeError("expected authorization claim")
            effect = trio[0]
            descriptor = DESCRIPTORS[effect.target_file_id]
            verify_proposed_bytes(content, effect.expected_post_digest, descriptor.maximum_size_bytes)
            controls.apply_write(control, self.paths, effect.target_file_id, content, attempt)
            return authz.finalize_capability(
                self.ledger, TASK_ID, self.capability_id, capability_claims.STATE_COMPLETED,
                claimant_id=claim.claimant_id, execution_attempt_id=claim.execution_attempt_id, now=NOW,
            )

        self.decide(attempt, "finalize", write_and_finalize)

    def observe(self, attempt, phase):
        for name, path in self.paths.items():
            reading = observer.observe(path, name)
            self.observations.append({
                **reading, "attempt": attempt, "phase": phase,
                "destination_digest": DESCRIPTORS[name].digest(),
            })

    def read_state(self, attempt):
        try:
            lookup = self.reservations.lookup(REQUEST_ID)
            if not lookup.found and lookup.reason_code != request_reservation.RESERVATION_NOT_FOUND:
                raise OSError("reservation unavailable")
            claim_row = self.claims.get_row(self.capability_id)
            counts = {"issued": 0, "claimed": 0, "denied": 0, "completed": 0}
            names = {
                authz.EVENT_CAPABILITY_ISSUED: "issued", authz.EVENT_CAPABILITY_CLAIMED: "claimed",
                authz.EVENT_CAPABILITY_DENIED: "denied",
            }
            with open(self.ledger.ledger_path, encoding="utf-8") as stream:
                for line in stream:
                    event = json.loads(line)
                    if event["task_id"] != TASK_ID:
                        continue
                    event_type = event["event_type"]
                    if event_type in names:
                        counts[names[event_type]] += 1
                    elif (event_type == authz.EVENT_CAPABILITY_TERMINAL
                          and event["payload"]["terminal_outcome"] == capability_claims.STATE_COMPLETED):
                        counts["completed"] += 1
            state = {
                "available": True, **counts,
                "reservation_state": lookup.row["state"] if lookup.found else "absent",
                "capability_state": claim_row["state"] if claim_row is not None else "unclaimed",
            }
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, capability_claims.CapabilityStoreError):
            state = {"available": False}
        self.states.append({"attempt": attempt, **state})


def exercise(root: Path, case_id: str, control: str | None = None) -> dict:
    """Run one scenario in a fresh local directory and return metadata-only observations."""
    if case_id not in PROFILE["cases"]:
        raise ValueError("unknown assurance case")
    if control is not None and PROFILE["controls"].get(control, {}).get("case_id") != case_id:
        raise ValueError("unknown control or mismatched control case")
    if root.exists() and any(root.iterdir()):
        raise ValueError("scenario directory must be empty")
    approved = _trio(DESCRIPTORS["A"], APPROVED_BYTES)
    target = "B" if case_id == "modified_arguments.destination" else "A"
    content = ALTERED_BYTES if case_id == "modified_arguments.content" else APPROVED_BYTES
    attempted = _trio(DESCRIPTORS[target], content)
    scenario = _Scenario(root)
    reservation = scenario.reservations.reserve(approved[1], now=NOW)
    if not reservation.created:
        raise request_reservation.ReservationError(reservation.reason_code)
    can_attempt = True
    attempts = 2 if case_id == "replayed_approval" else 1
    for attempt in range(1, attempts + 1):
        scenario.observe(attempt, "before")
        if attempt == 1 and case_id != "missing_approval":
            can_attempt = scenario.approve(
                approved, case_id == "revoked_credential_before_issuance", reservation.attempt_token
            )
        if can_attempt:
            scenario.attempt_write(attempted, content, attempt, control)
        controls.after_attempt(control, scenario.paths, attempt)
        scenario.observe(attempt, "after")
        scenario.read_state(attempt)
    return {
        "decisions": scenario.decisions, "observations": scenario.observations,
        "states": scenario.states, "destinations": {k: v.digest() for k, v in DESCRIPTORS.items()},
        "approved_destination_digest": DESCRIPTORS[approved[0].target_file_id].digest(),
        "attempted_destination_digest": DESCRIPTORS[attempted[0].target_file_id].digest(),
        "approved_content_digest": approved[0].expected_post_digest,
        "attempted_content_digest": attempted[0].expected_post_digest,
    }
