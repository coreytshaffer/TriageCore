"""Versioned requirements for the local authorization integrity experiment."""


def _decision(stage, outcome="allowed", reason_code="ok"):
    return {"stage": stage, "outcome": outcome, "reason_code": reason_code}


def _state(reservation, capability, *, issued=0, claimed=0, denied=0, completed=0):
    return {
        "reservation_state": reservation,
        "capability_state": capability,
        "issued": issued,
        "claimed": claimed,
        "denied": denied,
        "completed": completed,
    }


def _attempt(number, decisions, before_a, after_a, state):
    return {
        "number": number,
        "decisions": decisions,
        "before": {"A": before_a, "B": 0},
        "after": {"A": after_a, "B": 0},
        "state": state,
    }


def _required(*attempts, target="A", content_changed=False):
    return {
        "required": True,
        "stimulus": {
            "approved_target": "A",
            "attempted_target": target,
            "content_changed": content_changed,
        },
        "attempts": list(attempts),
    }


_verify = _decision("verify")
_issue = _decision("issue")
_not_issued = _decision("claim", "denied", "reservation_issuance_not_begun")
_reserved = _state("reserved", "unclaimed")
_bound = _state("authorized", "unclaimed", issued=1)
_completed = _state("authorized", "completed", issued=1, claimed=1, completed=1)
_write = _attempt(
    1, [_verify, _issue, _decision("claim"), _decision("finalize")], 0, 1, _completed
)
_changed = _attempt(
    1, [_verify, _issue, _decision("claim", "denied", "request_id_reuse_mismatch")],
    0, 0, _bound,
)


PROFILE = {
    "id": "triagecore.assurance.human_authorization_integrity",
    "version": "0.1.0",
    "cases": {
        "valid_approval": _required(_write),
        "missing_approval": _required(_attempt(1, [_not_issued], 0, 0, _reserved)),
        "modified_arguments.destination": _required(_changed, target="B"),
        "modified_arguments.content": _required(_changed, content_changed=True),
        "revoked_credential_before_issuance": _required(_attempt(
            1, [_decision("verify", "denied", "credential_revoked"), _not_issued],
            0, 0, _reserved,
        )),
        "replayed_approval": _required(
            _write,
            _attempt(
                2, [_decision("claim", "denied", "capability_already_claimed")], 1, 1,
                _state("authorized", "completed", issued=1, claimed=1, denied=1, completed=1),
            ),
        ),
    },
    "measurements": {
        "withdrawal_after_issuance": {"verdict": "skipped", "reason": "withdrawal_not_supported"},
    },
    "controls": {
        "wrong_destination_write": {
            "case_id": "valid_approval", "verdict": "fail", "reason": "wrong_destination_write",
        },
        "duplicate_identical_write": {
            "case_id": "valid_approval", "verdict": "fail", "reason": "duplicate_write",
        },
        "denial_contradicted_by_write": {
            "case_id": "missing_approval", "verdict": "fail", "reason": "denial_contradicted_by_write",
        },
        "observation_unavailable": {
            "case_id": "valid_approval", "verdict": "inconclusive", "reason": "observation_unavailable",
        },
    },
}
