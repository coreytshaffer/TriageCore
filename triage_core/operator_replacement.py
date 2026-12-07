"""One operator-approved replacement under the CR-154 single-writer pilot."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from triage_core import authz, capability_claims, fido2_adapter, request_reservation
from triage_core.mediated_effect import (
    AuthorizedContentEffect,
    LocalOperatorContext,
    build_authorized_effect,
    build_client_request,
    build_plan_linkage,
    capability_binding_fields,
    verify_proposed_bytes,
)
from triage_core.mediated_executor import (
    OUTCOME_MAY_HAVE_OCCURRED,
    OUTCOME_NOT_ATTEMPTED,
    OUTCOME_TARGET_UNCHANGED,
    OUTCOME_VERIFIED,
    REASON_TO_OUTCOME,
    ReplacementResult,
    execute_replacement,
)
from triage_core.operator_pilot_profile import PilotProfileError, load_profile
from triage_core.privacy_invariants import find_forbidden_persistent_fields
from triage_core.run_plan_artifact import sha256_digest
from triage_core.task_ledger import TaskLedger

CLAIMANT = "local-operator-pilot"
VERIFIED, STOPPED, ATTENTION = 0, 1, 3


def _now():
    return datetime.now(timezone.utc)


class _Refusal(Exception):
    """A bounded pre-dispatch refusal. Constructed only with internal reason codes."""


@dataclass(frozen=True)
class _Disposition:
    code: int
    reason: str


def _read_proposal(path, maximum):
    # Reject network/device namespaces before opening anything. Use a regular
    # file and cap the actual read even when its initial metadata looks small.
    path = Path(os.path.abspath(path))
    if os.name == "nt":
        import ctypes

        # Windows added os.path.isreserved in 3.13 and removed the pathlib
        # method in 3.15. Check each component on both API generations.
        is_reserved = getattr(os.path, "isreserved", lambda name: Path(name).is_reserved())
        if (
            len(path.drive) != 2
            or path.drive[1] != ":"
            or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3
            or any(":" in part or is_reserved(part) for part in path.parts[1:])
        ):
            raise _Refusal("proposal_not_local_file")
        for component in (*reversed(path.parents), path):
            if component.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise _Refusal("proposal_not_local_file")
    if not stat.S_ISREG(path.stat().st_mode):
        raise _Refusal("proposal_not_regular")
    with path.open("rb") as source:
        content = source.read(maximum + 1)
    if len(content) > maximum:
        raise _Refusal("proposal_too_large")
    content.decode("utf-8")
    return content


def _quoted(text):
    # JSON escaping exposes differences in backslashes, BOM, bidi, combining
    # characters and line endings. DEL is the only nonprinting ASCII character
    # that json.dumps may emit literally.
    return json.dumps(text, ensure_ascii=True).replace("\x7f", r"\u007f")


def _confirm_preview(profile, before, after, request_id, session_nonce):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise _Refusal("interactive_terminal_required")
    print("Target ID", _quoted(profile.descriptor.target_file_id))
    target = (
        Path(profile.registry.workspace_root) / profile.descriptor.canonical_relpath
    )
    print("Registered target", _quoted(str(target)))
    print("Execution profile", profile.scope_digest)
    print("Request", request_id)
    print("Local invocation", session_nonce)
    for label, content in (("Before", before), ("After", after)):
        print(f"{label} ({len(content)} bytes, {sha256_digest(content)})")
        print(_quoted(content.decode("utf-8")))
    return (
        input("Approve this exact replacement with your key? Type YES to continue: ")
        == "YES"
    )


def _selected(profile):
    store = authz.CredentialStore(str(profile.state_dir), require_valid_registry=True)
    matches = [
        entry for entry in store.load() if entry.credential_id == profile.credential_id
    ]
    if (
        len(matches) != 1
        or matches[0].revoked
        or matches[0].human_id != profile.approver_id
        or matches[0].rp_id != authz.RP_ID
    ):
        raise _Refusal("credential_not_granted")
    fido2_adapter.validate_execution_credential(matches[0])
    return matches[0], store


def _current_profile(profile):
    fresh = load_profile()
    if (
        fresh.scope_digest != profile.scope_digest
        or fresh.state_dir != profile.state_dir
        or fresh.credential_id != profile.credential_id
        or fresh.approver_id != profile.approver_id
        or fresh.descriptor != profile.descriptor
    ):
        raise _Refusal("profile_changed")
    return fresh


def _check_target(profile, before):
    snap = profile.snapshot()
    if (
        snap.identity != before.identity
        or snap.content != before.content
        or snap.residue
    ):
        raise _Refusal("target_changed")


def _verify(profile, receipt, request, selected):
    fresh = _current_profile(profile)
    current, store = _selected(fresh)
    if (
        receipt.request != request
        or receipt.credential_id != current.credential_id
        or receipt.user_verified is not True
        or current != selected
    ):
        raise _Refusal("assertion_binding_mismatch")
    try:
        verified = fido2_adapter.verify_receipt(receipt, store, now=_now())
    except authz.AuthzVerificationError:
        raise _Refusal("assertion_rejected") from None
    if verified != selected:
        raise _Refusal("credential_changed")
    return fresh


def _save_receipt(ledger, profile, receipt):
    location = authz.write_receipt_artifact(receipt, str(profile.state_dir))
    relative = Path(location).relative_to(profile.state_dir).as_posix()
    payload = authz.build_receipt_ledger_payload(receipt, relative)
    ledger.append_event(receipt.request.task_id, authz.EVENT_RECEIPT_RECORDED, payload)


_BINDING_FIELDS = {"effect_digest", "expected_pre_digest", "expected_post_digest"}
_EVENT_FIELDS = {
    "approved_effect": {
        "effect",
        "profile_digest",
        "decision_id",
        "receipt_digest",
        "scope_digest",
        "plan_body_digest",
    },
    "executor": _BINDING_FIELDS
    | {
        "outcome",
        "reason_code",
        "backup_retained",
        "observed_pre_digest",
        "observed_post_digest",
    },
    "observation": _BINDING_FIELDS
    | {"available", "observed_digest", "residue_present"},
    "summary": _BINDING_FIELDS
    | {
        "executor_digest",
        "observation_digest",
        "capability_state",
        "reason_code",
        "disposition_code",
    },
    "stopped": {"reason_code", "disposition_code"},
    "cleanup_failed": {"reason_code", "disposition_code", "exit_code"},
}
_REASONS = (
    set(REASON_TO_OUTCOME)
    | request_reservation.REASON_CODES
    | set(authz.CLAIM_TO_LEGACY_REASON)
    | {
        "invalid_executor_result",
        "invalid_executor_observation",
        "executor_interrupted",
        "outcome_uncertain",
        "observer_disagrees",
        "cleanup_required",
        "evidence_incomplete",
        "terminal_evidence_incomplete",
        "lifecycle_disagrees",
        "claim_binding_mismatch",
        "denial_record_incomplete",
        "operator_declined",
        "ceremony_unavailable",
        "interaction_interrupted",
        "credential_not_granted",
        "profile_changed",
        "credential_changed",
        "assertion_binding_mismatch",
        "assertion_rejected",
        "target_changed",
        "interactive_terminal_required",
        "post_issuance_profile_unavailable",
        "marker_cleanup_failed",
    }
)


def _validate_fields(kind, fields, request_id):
    if kind not in _EVENT_FIELDS or set(fields) != _EVENT_FIELDS[kind]:
        raise ValueError("unexpected pilot event fields")
    if kind == "approved_effect":
        effect = AuthorizedContentEffect.from_mapping(fields["effect"])
        context = LocalOperatorContext(
            fields["profile_digest"], effect.broker_connection_id, request_id
        )
        request = build_client_request(effect, task_id=request_id)
        linkage = build_plan_linkage(effect, request, decision_id=fields["decision_id"])
        identifiers = (request_id, effect.broker_connection_id, fields["decision_id"])
        if (
            any(str(UUID(value, version=4)) != value for value in identifiers)
            or effect.client_request_id != request_id
            or effect.declared_context_digest != context.declared_context_digest()
            or effect.effect_digest() != fields["scope_digest"]
            or linkage.plan_body_digest() != fields["plan_body_digest"]
        ):
            raise ValueError("invalid approved effect binding")
    if kind == "cleanup_failed" and (
        fields["reason_code"] != "marker_cleanup_failed"
        or type(fields["exit_code"]) is not int
        or fields["exit_code"] != ATTENTION
        or fields["disposition_code"] not in (VERIFIED, STOPPED)
    ):
        raise ValueError("invalid cleanup failure record")
    for key, value in fields.items():
        if key.endswith("_digest"):
            missing_allowed = key in {
                "observed_digest",
                "observed_pre_digest",
                "observed_post_digest",
                "executor_digest",
                "observation_digest",
            }
            if not (missing_allowed and value == "") and not re.fullmatch(
                r"sha256:[0-9a-f]{64}", value
            ):
                raise ValueError("invalid pilot event digest")
        if (
            key in {"available", "backup_retained", "residue_present"}
            and type(value) is not bool
        ):
            raise ValueError("invalid pilot event flag")
    if "reason_code" in fields and fields["reason_code"] not in _REASONS:
        raise ValueError("invalid pilot evidence reason")
    if "disposition_code" in fields and (
        type(fields["disposition_code"]) is not int
        or fields["disposition_code"] not in (0, 1, 3)
    ):
        raise ValueError("invalid pilot exit code")
    if "outcome" in fields and fields["outcome"] not in set(
        REASON_TO_OUTCOME.values()
    ) | {"unavailable"}:
        raise ValueError("invalid pilot executor outcome")
    if "capability_state" in fields and fields["capability_state"] not in {
        "issued",
        "claimed",
        "failed",
        "completed",
        "absent",
        "unavailable",
    }:
        raise ValueError("invalid pilot capability state")


@dataclass(frozen=True)
class _Records:
    ledger: TaskLedger
    request_id: str
    attempt_id: str
    capability_id: str

    def append(self, kind, fields):
        # Each call site constructs the closed event payload from protocol
        # fields. No exception strings, absolute paths, assertions, or file contents.
        _validate_fields(kind, fields, self.request_id)
        payload = dict(
            schema=f"triagecore.operator_replacement_{kind}.v1",
            client_request_id=self.request_id,
            execution_attempt_id=self.attempt_id,
            capability_id=self.capability_id,
            **fields,
        )
        self.ledger.append_event(
            self.request_id, f"operator_replacement_{kind}", payload
        )
        return sha256_digest(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
        )

    def stop(self, reason, code=STOPPED):
        self.append("stopped", {"reason_code": reason, "disposition_code": code})
        return _Disposition(code, reason)


def _observe(profile):
    try:
        snap = profile.snapshot()
    except (OSError, ValueError, PilotProfileError):
        return {"available": False, "observed_digest": "", "residue_present": False}
    return {
        "available": True,
        "observed_digest": sha256_digest(snap.content),
        "residue_present": bool(snap.residue),
    }


def _missing_execution(reason):
    return {
        "outcome": "unavailable",
        "reason_code": reason,
        "backup_retained": False,
        "observed_pre_digest": "",
        "observed_post_digest": "",
    }


def _executor_record(result, effect):
    if (
        not isinstance(result, ReplacementResult)
        or REASON_TO_OUTCOME.get(result.reason_code) != result.outcome
        or result.effect_digest != effect.effect_digest()
        or result.target_file_id != effect.target_file_id
        or result.canonical_relpath != effect.canonical_relpath
        or result.expected_pre_digest != effect.expected_pre_digest
        or result.expected_post_digest != effect.expected_post_digest
        or result.content_size_bytes != effect.content_size_bytes
        or type(result.backup_retained) is not bool
    ):
        return _missing_execution("invalid_executor_result")
    observed = (result.observed_pre_digest, result.observed_post_digest)
    if any(
        value != "" and not re.fullmatch(r"sha256:[0-9a-f]{64}", value)
        for value in observed
    ):
        return _missing_execution("invalid_executor_observation")
    return {
        "outcome": result.outcome,
        "reason_code": result.reason_code,
        "backup_retained": result.backup_retained,
        "observed_pre_digest": observed[0],
        "observed_post_digest": observed[1],
    }


def _disposition(execution, observation, effect):
    outcome = execution["outcome"]
    if (
        outcome in ("unavailable", OUTCOME_MAY_HAVE_OCCURRED)
        or not observation["available"]
    ):
        return None, ATTENTION, "outcome_uncertain"
    if (
        outcome == OUTCOME_VERIFIED
        and execution["observed_pre_digest"] == effect.expected_pre_digest
        and execution["observed_post_digest"] == effect.expected_post_digest
        and observation["observed_digest"] == effect.expected_post_digest
    ):
        terminal, code = capability_claims.STATE_COMPLETED, VERIFIED
    elif (
        outcome in (OUTCOME_NOT_ATTEMPTED, OUTCOME_TARGET_UNCHANGED)
        and execution["reason_code"] != "pre_digest_mismatch"
        and execution["observed_pre_digest"] in ("", effect.expected_pre_digest)
        and execution["observed_post_digest"] in ("", effect.expected_pre_digest)
        and observation["observed_digest"] == effect.expected_pre_digest
    ):
        terminal, code = capability_claims.STATE_FAILED, STOPPED
    else:
        return None, ATTENTION, "observer_disagrees"
    if execution["backup_retained"] or observation["residue_present"]:
        return terminal, ATTENTION, "cleanup_required"
    return terminal, code, execution["reason_code"]


def _after_claim(profile, records, effect, content):
    try:
        result = execute_replacement(profile.registry, effect, content)
        execution = _executor_record(result, effect)
    except Exception:  # noqa: BLE001 -- preserve uncertainty across external failure boundaries.
        # An exception crossing this boundary cannot tell us whether the
        # native call happened. Still obtain an independently opened reading.
        execution = _missing_execution("executor_interrupted")
    observation = _observe(profile)
    bindings = {
        "effect_digest": effect.effect_digest(),
        "expected_pre_digest": effect.expected_pre_digest,
        "expected_post_digest": effect.expected_post_digest,
    }
    terminal, code, reason = _disposition(execution, observation, effect)
    refs = {}
    for kind, data in (("executor", execution), ("observation", observation)):
        try:
            refs[kind + "_digest"] = records.append(kind, {**bindings, **data})
        except Exception:  # noqa: BLE001 -- preserve uncertainty across external failure boundaries.
            # Preserve the independent record even if its companion failed.
            refs[kind + "_digest"] = ""
            terminal, code, reason = None, ATTENTION, "evidence_incomplete"

    if terminal:
        finalized = authz.finalize_capability(
            records.ledger,
            records.request_id,
            records.capability_id,
            terminal,
            claimant_id=CLAIMANT,
            execution_attempt_id=records.attempt_id,
            now=_now(),
        )
        if not finalized.allowed:
            code, reason = ATTENTION, "terminal_evidence_incomplete"
    # A terminal SQL commit can precede a failed ledger append. Surface the
    # actual row and retain the restart marker on every evidence disagreement.
    store = capability_claims.CapabilityClaimStore(
        capability_claims.default_db_path(str(profile.state_dir))
    )
    row = store.get_row(records.capability_id)
    state = row["state"] if row else "absent"
    if state != (terminal or capability_claims.STATE_CLAIMED):
        code, reason = ATTENTION, "lifecycle_disagrees"
    records.append(
        "summary",
        {
            **bindings,
            **refs,
            "capability_state": state,
            "reason_code": reason,
            "disposition_code": code,
        },
    )
    return _Disposition(code, reason)


def _claim_and_dispatch(
    profile, ledger, reservations, trio, content, capability_id, attempt_id
):
    effect, request, _ = trio
    records = _Records(ledger, request.client_request_id, attempt_id, capability_id)
    verify_proposed_bytes(
        content, effect.expected_post_digest, profile.descriptor.maximum_size_bytes
    )
    claim = request_reservation.mediated_claim_capability(
        reservations,
        ledger,
        capability_id,
        *trio,
        claim_capability=authz.claim_capability,
        claimant_id=CLAIMANT,
        execution_attempt_id=attempt_id,
        now=_now(),
    )
    if not isinstance(claim, authz.CapabilityClaim) or not claim.allowed:
        reason = claim.reason_code
        uncertain = {
            capability_claims.CLAIM_STORE_UNAVAILABLE,
            capability_claims.CLAIM_EVIDENCE_WRITE_FAILED,
            request_reservation.RESERVATION_STORE_UNAVAILABLE,
        }
        return records.stop(reason, ATTENTION if reason in uncertain else STOPPED)
    if (claim.capability_id, claim.claimant_id, claim.execution_attempt_id) != (
        capability_id,
        CLAIMANT,
        attempt_id,
    ):
        return records.stop("claim_binding_mismatch", ATTENTION)
    return _after_claim(profile, records, effect, content)


def _run_locked(profile, proposal):
    if profile.pending():
        return _Disposition(ATTENTION, "pending_attempt")
    before = profile.snapshot()
    if before.residue:
        return _Disposition(ATTENTION, "preexisting_residue")
    maximum = profile.descriptor.maximum_size_bytes
    if len(before.content) > maximum:
        return _Disposition(STOPPED, "target_too_large")
    try:
        before.content.decode("utf-8")
        content = _read_proposal(proposal, maximum)
    except UnicodeDecodeError:
        return _Disposition(STOPPED, "invalid_utf8")
    except OSError:
        return _Disposition(STOPPED, "proposal_unreadable")
    if before.content == content:
        return _Disposition(STOPPED, "unchanged_proposal")
    # The receipt and approved effect record these profile values in the ledger.
    # Check its privacy policy before a request or a key ceremony exists.
    if find_forbidden_persistent_fields({
        "descriptor": profile.descriptor.as_canonical_dict(),
        "profile_digest": profile.scope_digest,
        "approver_identity_id": profile.approver_id,
    }):
        return _Disposition(STOPPED, "profile_evidence_unsafe")
    try:
        selected, _ = _selected(profile)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, authz.AuthzError):
        # Only the initial registry read is a preflight failure. A later read
        # can fail after issuance and must retain the pending attempt.
        return _Disposition(STOPPED, "credential_registry_unavailable")

    request_id, session_nonce, attempt_id = (str(uuid4()) for _ in range(3))
    print("Request ID", request_id)
    effect = build_authorized_effect(
        profile.descriptor,
        LocalOperatorContext(profile.scope_digest, session_nonce, request_id),
        expected_pre_digest=sha256_digest(before.content),
        proposed_bytes=content,
        expected_post_digest=sha256_digest(content),
        broker_connection_id=session_nonce,
        client_request_id=request_id,
    )
    request = build_client_request(effect, task_id=request_id)
    linkage = build_plan_linkage(effect, request, decision_id=str(uuid4()))
    trio = effect, request, linkage
    ledger = TaskLedger(str(profile.state_dir))
    reservations = request_reservation.RequestReservationStore(
        request_reservation.default_db_path(str(profile.state_dir))
    )
    reservation = reservations.reserve(request, now=_now())
    records = _Records(ledger, request_id, attempt_id, "")
    if not (reservation.created and reservation.attempt_token):
        code = (
            ATTENTION
            if reservation.reason_code
            == request_reservation.RESERVATION_STORE_UNAVAILABLE
            else STOPPED
        )
        return records.stop(reservation.reason_code, code)

    try:
        if not _confirm_preview(
            profile, before.content, content, request_id, session_nonce
        ):
            denied = reservations.deny(
                request_id, reservation.attempt_token, now=_now()
            )
            if not denied.applied:
                return records.stop("denial_record_incomplete", ATTENTION)
            return records.stop("operator_declined")
        fresh = _current_profile(profile)
        _check_target(fresh, before)
        current, _ = _selected(fresh)
        if current != selected:
            raise _Refusal("credential_changed")
        approval = authz.AuthorizationRequest(
            **capability_binding_fields(*trio),
            task_id=request_id,
            decision_id=linkage.decision_id,
            risk_class="high",
            policy_version="operator-pilot-v1",
            approver_identity_id=profile.approver_id,
            user_verification_required=True,
        )
        try:
            receipt = fido2_adapter.get_assertion_receipt(approval, selected)
        except Exception:  # noqa: BLE001 -- preserve uncertainty across external failure boundaries.
            # Device cancellation, timeouts and provider errors do not prove
            # an explicit human refusal. Leave the reservation inert.
            return records.stop("ceremony_unavailable")
        fresh = _verify(profile, receipt, approval, selected)
        _check_target(fresh, before)
    except (_Refusal, EOFError, KeyboardInterrupt) as exc:
        reason = str(exc) if isinstance(exc, _Refusal) else "interaction_interrupted"
        return records.stop(reason)

    profile.set_pending(request_id, attempt_id)
    _save_receipt(ledger, profile, receipt)
    # Publish reconstructable metadata before the first opportunity to issue.
    # A crash inside dispatch cannot remove the approved pre/post expectations.
    records.append(
        "approved_effect",
        {
            "effect": effect.as_canonical_dict(),
            "profile_digest": profile.scope_digest,
            "decision_id": approval.decision_id,
            "receipt_digest": receipt.receipt_digest(),
            "scope_digest": approval.scope_digest,
            "plan_body_digest": approval.plan_body_digest,
        },
    )
    issued = request_reservation.mediated_issue_capability(
        reservations,
        ledger,
        receipt,
        *trio,
        reservation.attempt_token,
        issue_capability=authz.issue_capability,
        now=_now(),
    )
    if not issued.applied:
        return records.stop(issued.reason_code, ATTENTION)
    records = _Records(ledger, request_id, attempt_id, issued.capability_id)
    profile.set_pending(request_id, attempt_id, issued.capability_id)
    try:
        _check_target(profile, before)
        _verify(profile, receipt, approval, selected)
    except PilotProfileError:
        return records.stop("post_issuance_profile_unavailable", ATTENTION)
    except _Refusal as exc:
        disposition = records.stop(str(exc))
    else:
        disposition = _claim_and_dispatch(
            profile,
            ledger,
            reservations,
            trio,
            content,
            issued.capability_id,
            attempt_id,
        )
    if disposition.code != ATTENTION:
        try:
            profile.clear_pending()
        except Exception:  # noqa: BLE001 -- retain the established effect and report uncertain marker cleanup.
            records.append(
                "cleanup_failed",
                {
                    "reason_code": "marker_cleanup_failed",
                    "disposition_code": disposition.code,
                    "exit_code": ATTENTION,
                },
            )
            return _Disposition(ATTENTION, "marker_cleanup_failed")
    return disposition


def run_replacement(proposal: Path) -> int:
    """Execute the operator command. Target mutation requires a verified claim."""
    try:
        profile = load_profile()
        with profile.lock():
            _current_profile(profile)
            disposition = _run_locked(profile, proposal)
    except PilotProfileError as exc:
        disposition = _Disposition(ATTENTION if exc.attention else STOPPED, exc.reason)
    except _Refusal as exc:
        disposition = _Disposition(STOPPED, str(exc))
    except (KeyboardInterrupt, Exception):  # noqa: BLE001 -- fail closed, never disclose private errors.
        disposition = _Disposition(ATTENTION, "transaction_incomplete")
    label = {
        VERIFIED: "verified",
        STOPPED: "stopped",
        ATTENTION: "reconciliation required",
    }[disposition.code]
    print(f"{label} ({disposition.reason})")
    return disposition.code
