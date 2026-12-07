"""Direct-approval transaction and failure-ordering tests using disposable stores."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from triage_core import authz, capability_claims
from triage_core import operator_replacement as pilot
from triage_core.mediated_effect import MediatedFileDescriptor
from triage_core.mediated_executor import REASON_TO_OUTCOME, ReplacementResult
from triage_core.run_plan_artifact import sha256_digest
from triage_core.task_ledger import TaskLedger


class Profile:
    def __init__(self, root):
        self.state_dir = root / "state"
        self.state_dir.mkdir()
        self.approver_id = "operator"
        self.credential_id = authz.b64url_encode(b"pilot-test-key")
        self.scope_digest = sha256_digest(b"pilot-profile")
        self.descriptor = MediatedFileDescriptor("A", "note.txt", 1024)
        self.registry = object()
        self.content = b"old\r\n"
        self.identity = 1
        self.residue = ()
        self.marker = None

    def lock(self):
        return nullcontext()

    def snapshot(self):
        return SimpleNamespace(
            content=self.content, identity=self.identity, residue=self.residue
        )

    def pending(self):
        return self.marker is not None

    def set_pending(self, request_id, attempt_id, capability_id=""):
        self.marker = (request_id, attempt_id, capability_id)

    def clear_pending(self):
        self.marker = None


@pytest.fixture
def trial(tmp_path, monkeypatch):
    pytest.importorskip("fido2")
    from cryptography.hazmat.primitives.asymmetric import ec
    from fido2 import cbor
    from fido2.cose import ES256

    from assurance.software_webauthn import build_software_receipt

    p = Profile(tmp_path)
    proposal = tmp_path / "proposal.txt"
    proposal.write_bytes(b"new\n")
    key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(ec, "generate_private_key", lambda *args: key)
    credentials = authz.CredentialStore(str(p.state_dir))
    credentials.add(
        authz.EnrolledCredential(
            human_id=p.approver_id,
            label="fixture",
            credential_id=p.credential_id,
            public_key_cose=authz.b64url_encode(
                cbor.encode(ES256.from_cryptography_key(key.public_key()))
            ),
        )
    )
    state = SimpleNamespace(
        profile=p,
        path=proposal,
        reason="ok",
        after=b"new\n",
        dispatches=0,
        approved=True,
        uv=True,
        signer=b"pilot-test-key",
        receipts=0,
        backup=False,
    )

    def sign(request, credential):
        state.receipts += 1
        receipt, _ = build_software_receipt(
            request,
            up=True,
            uv=state.uv,
            rp_for_hash=None,
            origin=authz.ORIGIN,
            tamper_auth=False,
            tamper_sig=False,
            wrong_key=False,
            human_id=credential.human_id,
            credential_id=state.signer,
            recorded_at=datetime.now(timezone.utc).isoformat(),
        )
        return receipt

    def execute(registry, effect, content):
        state.dispatches += 1
        assert registry is p.registry
        assert content == b"new\n"
        p.content = state.after
        outcome = REASON_TO_OUTCOME[state.reason]
        return ReplacementResult(
            outcome,
            state.reason,
            effect.target_file_id,
            effect.canonical_relpath,
            effect.effect_digest(),
            effect.expected_pre_digest,
            effect.expected_post_digest,
            len(content),
            observed_pre_digest=(
                sha256_digest(b"transient third value")
                if state.reason == "pre_digest_mismatch"
                else effect.expected_pre_digest
            ),
            observed_post_digest=sha256_digest(p.content)
            if outcome == "replacement_verified"
            else "",
            backup_retained=state.backup,
        )

    monkeypatch.setattr(pilot, "load_profile", lambda: p)
    monkeypatch.setattr(pilot, "_confirm_preview", lambda *args: state.approved)
    monkeypatch.setattr(pilot.fido2_adapter, "get_assertion_receipt", sign)
    monkeypatch.setattr(pilot, "execute_replacement", execute)
    return state


def events(t):
    path = t.profile.state_dir / "ledger.jsonl"
    return (
        [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        if path.exists()
        else []
    )


def claim_state(t):
    issued = [e for e in events(t) if e["event_type"] == authz.EVENT_CAPABILITY_ISSUED]
    if not issued:
        return None
    store = capability_claims.CapabilityClaimStore(
        capability_claims.default_db_path(str(t.profile.state_dir))
    )
    row = store.get_row(issued[0]["payload"]["capability_id"])
    return row["state"] if row else None


@pytest.mark.parametrize(
    ("reason", "after", "backup", "exit_code", "terminal"),
    [
        ("ok", b"new\n", False, 0, "completed"),
        ("ok", b"new\n", True, 3, "completed"),
        ("ok", b"old\r\n", False, 3, "claimed"),
        ("pre_digest_mismatch", b"old\r\n", False, 3, "claimed"),
        ("temp_creation_failed", b"old\r\n", False, 1, "failed"),
        ("replacement_refused", b"old\r\n", False, 1, "failed"),
        ("pre_digest_mismatch", b"new\n", False, 3, "claimed"),
        ("replacement_outcome_unknown", b"new\n", False, 3, "claimed"),
    ],
)
def test_effect_observation_and_terminal(
    trial, reason, after, backup, exit_code, terminal
):
    trial.reason, trial.after, trial.backup = reason, after, backup
    assert pilot.run_replacement(trial.path) == exit_code
    assert trial.dispatches == 1
    assert claim_state(trial) == terminal
    assert trial.profile.pending() == (exit_code == 3)
    history = events(trial)
    assert {
        "operator_replacement_executor",
        "operator_replacement_observation",
        "operator_replacement_summary",
    } <= {e["event_type"] for e in history}
    recorded = json.dumps(history)
    assert str(trial.profile.state_dir) not in json.loads(json.dumps(recorded))
    assert "new\\n" not in recorded
    if trial.profile.pending():
        assert pilot.run_replacement(trial.path) == 3
        assert trial.dispatches == 1


@pytest.mark.parametrize("field", ["canonical_relpath", "target_file_id", "approver_id"])
def test_ledger_bound_profile_values_refused_before_reservation(trial, monkeypatch, capsys, field):
    unsafe_id = "batch-1234567890"
    profile = trial.profile
    if field == "approver_id":
        store = authz.CredentialStore(str(profile.state_dir))
        store.save([replace(store.load()[0], human_id=unsafe_id)])
        profile.approver_id = unsafe_id
    else:
        value = unsafe_id + ".txt" if field == "canonical_relpath" else unsafe_id
        profile.descriptor = replace(profile.descriptor, **{field: value})

    monkeypatch.setattr(pilot, "_confirm_preview", lambda *args: pytest.fail("unexpected preview"))
    assert pilot.run_replacement(trial.path) == 1
    assert capsys.readouterr().out.strip() == "stopped (profile_evidence_unsafe)"
    assert not Path(pilot.request_reservation.default_db_path(str(profile.state_dir))).exists()
    assert not profile.pending() and not events(trial)
    assert (trial.receipts, trial.dispatches) == (0, 0)


@pytest.mark.parametrize(
    "contents",
    [None, b"{", b"[]", b"{}", b'{"credentials": [null]}', b"\xff",
     b'{"schema":"triagecore.authz_credentials.v2","credentials":[{}]}'],
)
def test_invalid_initial_registry_is_a_preflight_refusal(trial, capsys, contents):
    state_dir = trial.profile.state_dir
    registry = Path(authz.CredentialStore(str(state_dir)).path)
    if contents is None:
        registry.unlink()
    else:
        registry.write_bytes(contents)
    assert pilot.run_replacement(trial.path) == 1
    assert capsys.readouterr().out.strip() == "stopped (credential_registry_unavailable)"
    assert not Path(pilot.request_reservation.default_db_path(str(state_dir))).exists()
    assert not trial.profile.pending() and not events(trial)
    assert (trial.receipts, trial.dispatches) == (0, 0)


@pytest.mark.parametrize(("field", "value"), [
    ("schema", "unknown"), ("revoked", None), ("revoked", 0),
    ("public_key_cose", None), ("aaguid", None),
])
def test_initial_registry_requires_valid_enrollment_document(trial, capsys, field, value):
    state_dir = trial.profile.state_dir
    registry = Path(authz.CredentialStore(str(state_dir)).path)
    document = json.loads(registry.read_bytes())
    record = document if field == "schema" else document["credentials"][0]
    record[field] = value
    registry.write_text(json.dumps(document), encoding="utf-8")

    assert pilot.run_replacement(trial.path) == 1
    assert capsys.readouterr().out.strip() == "stopped (credential_registry_unavailable)"
    assert not Path(pilot.request_reservation.default_db_path(str(state_dir))).exists()
    assert not trial.profile.pending() and not events(trial)
    assert (trial.receipts, trial.dispatches) == (0, 0)


@pytest.mark.parametrize("revocation", [
    {"revoked_at": "2026-12-06T00:00:00+00:00"},
    {"revoked": False, "revoked_at": "2026-12-06T00:00:00+00:00"},
    {"revoked": True, "revoked_at": ""},
    {"revoked_at": ""},
    {"revoked": False},
], ids=["missing-flag-with-timestamp", "active-with-timestamp", "revoked-without-time",
        "missing-flag", "missing-time-field"])
def test_initial_registry_requires_unambiguous_revocation(trial, capsys, revocation):
    state_dir = trial.profile.state_dir
    registry = Path(authz.CredentialStore(str(state_dir)).path)
    document = json.loads(registry.read_bytes())
    entry = document["credentials"][0]
    del entry["revoked"], entry["revoked_at"]
    entry.update(revocation)
    registry.write_text(json.dumps(document), encoding="utf-8")

    trial.approved = False
    assert pilot.run_replacement(trial.path) == 1
    assert capsys.readouterr().out.strip() == "stopped (credential_registry_unavailable)"
    assert not Path(pilot.request_reservation.default_db_path(str(state_dir))).exists()
    assert not trial.profile.pending() and not events(trial)
    assert (trial.receipts, trial.dispatches) == (0, 0)


def test_missing_enrolled_at_stops_before_preview_and_reservation(trial, monkeypatch, capsys):
    state = trial.profile.state_dir
    registry = Path(authz.CredentialStore(str(state)).path)
    document = json.loads(registry.read_bytes())
    del document["credentials"][0]["enrolled_at"]
    registry.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(pilot, "_confirm_preview", lambda *args: pytest.fail("unexpected preview"))

    assert pilot.run_replacement(trial.path) == 1
    assert capsys.readouterr().out.strip() == "stopped (credential_registry_unavailable)"
    assert not Path(pilot.request_reservation.default_db_path(str(state))).exists()
    assert not trial.profile.pending() and not events(trial)
    assert (trial.receipts, trial.dispatches) == (0, 0)


@pytest.mark.parametrize("invalidity", ["schema", "contradictory_revocation", "missing_enrolled_at"])
def test_invalid_registry_after_issuance_prevents_claim(trial, monkeypatch, invalidity):
    issue = authz.issue_capability
    registry = Path(authz.CredentialStore(str(trial.profile.state_dir)).path)

    def change_registry(*args, **kwargs):
        result = issue(*args, **kwargs)
        document = json.loads(registry.read_bytes())
        if invalidity == "schema":
            document["schema"] = "unknown"
        elif invalidity == "missing_enrolled_at":
            del document["credentials"][0]["enrolled_at"]
        else:
            document["credentials"][0]["revoked_at"] = "2026-12-06T00:00:00+00:00"
        registry.write_text(json.dumps(document), encoding="utf-8")
        return result

    monkeypatch.setattr(authz, "issue_capability", change_registry)
    assert pilot.run_replacement(trial.path) == 3
    assert trial.profile.pending() and trial.dispatches == 0
    assert _reservation_state(trial) == "authorized"
    assert not any(row["event_type"] == authz.EVENT_CAPABILITY_CLAIMED for row in events(trial))


def test_unreadable_registry_stops_before_reservation(trial, monkeypatch, capsys):
    def unreadable(self):
        raise PermissionError("private registry details")

    monkeypatch.setattr(authz.CredentialStore, "load", unreadable)
    assert pilot.run_replacement(trial.path) == 1
    assert capsys.readouterr().out.strip() == "stopped (credential_registry_unavailable)"
    assert not Path(pilot.request_reservation.default_db_path(str(trial.profile.state_dir))).exists()
    assert not trial.profile.pending() and not events(trial)


def test_registry_read_failure_after_issuance_requires_reconciliation(trial, monkeypatch, capsys):
    load = authz.CredentialStore.load

    def read(self):
        if trial.profile.marker and trial.profile.marker[2]:
            raise PermissionError("private registry details")
        return load(self)

    monkeypatch.setattr(authz.CredentialStore, "load", read)
    assert pilot.run_replacement(trial.path) == 3
    assert trial.profile.pending() and trial.dispatches == 0
    assert _reservation_state(trial) == "authorized"
    assert "private registry details" not in capsys.readouterr().out


def test_declined_or_unchanged_proposal_does_not_request_key(trial):
    trial.approved = False
    assert pilot.run_replacement(trial.path) == 1
    assert (trial.receipts, trial.dispatches) == (0, 0)
    trial.approved = True
    trial.path.write_bytes(trial.profile.content)
    assert pilot.run_replacement(trial.path) == 1
    assert (trial.receipts, trial.dispatches) == (0, 0)


@pytest.mark.parametrize("bad", ["unsigned_uv", "ungranted_key"])
def test_approval_requires_uv_and_designated_key(trial, bad):
    if bad == "unsigned_uv":
        trial.uv = False
    else:
        trial.signer = b"different-key"
        store = authz.CredentialStore(str(trial.profile.state_dir))
        store.add(
            replace(store.load()[0], credential_id=authz.b64url_encode(trial.signer))
        )
    assert pilot.run_replacement(trial.path) == 1
    assert trial.dispatches == 0
    assert not any(
        e["event_type"] == authz.EVENT_CAPABILITY_ISSUED for e in events(trial)
    )


@pytest.mark.parametrize(
    ("stage", "expected_calls", "terminal"),
    [
        (authz.EVENT_CAPABILITY_CLAIMED, 0, "claimed"),
        ("operator_replacement_observation", 1, "claimed"),
        (authz.EVENT_CAPABILITY_TERMINAL, 1, "completed"),
        ("operator_replacement_summary", 1, "completed"),
    ],
)
def test_evidence_failures_preserve_state(
    trial, monkeypatch, stage, expected_calls, terminal
):
    append = TaskLedger.append_event

    def fail(self, task_id, kind, payload):
        if kind == stage:
            raise OSError("fixture")
        return append(self, task_id, kind, payload)

    monkeypatch.setattr(TaskLedger, "append_event", fail)
    assert pilot.run_replacement(trial.path) == 3
    assert trial.dispatches == expected_calls
    assert claim_state(trial) == terminal
    assert trial.profile.pending()
    assert pilot.run_replacement(trial.path) == 3
    assert trial.dispatches == expected_calls


def test_rechecks_target_before_requesting_key(trial, monkeypatch):
    def change_while_reviewing(*args):
        trial.profile.identity += 1
        return True

    monkeypatch.setattr(pilot, "_confirm_preview", change_while_reviewing)
    assert pilot.run_replacement(trial.path) == 1
    assert (trial.receipts, trial.dispatches) == (0, 0)


def test_preview_encoding_distinguishes_every_display_sensitive_input():
    text = "\x1b[2J\r\n\u202e\u200b\ufeff\\u202e\x7f"
    encoded = pilot._quoted(text)
    assert json.loads(encoded) == text
    assert encoded.isascii() and encoded.isprintable()
    assert "\\r\\n" in encoded and "\\\\u202e" in encoded
    assert pilot._quoted("value\n") != pilot._quoted("value")


def test_uses_frozen_proposal_after_preview(trial, monkeypatch):
    def change_source(*args):
        trial.path.write_bytes(b"unreviewed later file content")
        return True

    monkeypatch.setattr(pilot, "_confirm_preview", change_source)
    assert pilot.run_replacement(trial.path) == 0
    assert trial.profile.content == b"new\n"


def test_revoked_after_issuance_stops_before_claim(trial, monkeypatch):
    issue = pilot.request_reservation.mediated_issue_capability

    def withdraw(*args, **kwargs):
        result = issue(*args, **kwargs)
        authz.CredentialStore(str(trial.profile.state_dir)).revoke(
            trial.profile.credential_id
        )
        return result

    monkeypatch.setattr(
        pilot.request_reservation, "mediated_issue_capability", withdraw
    )
    assert pilot.run_replacement(trial.path) == 1
    assert claim_state(trial) is None
    assert trial.dispatches == 0
    assert not trial.profile.pending()


def test_changed_after_signing_stops_before_issue(trial, monkeypatch):
    sign = pilot.fido2_adapter.get_assertion_receipt

    def change(*args):
        receipt = sign(*args)
        trial.profile.content = b"changed"
        return receipt

    monkeypatch.setattr(pilot.fido2_adapter, "get_assertion_receipt", change)
    assert pilot.run_replacement(trial.path) == 1
    assert not any(
        e["event_type"] == authz.EVENT_CAPABILITY_ISSUED for e in events(trial)
    )


def _reservation_state(t):
    import sqlite3

    db = pilot.request_reservation.default_db_path(str(t.profile.state_dir))
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT state FROM request_reservations").fetchone()[0]


def test_refusal_denies_but_device_timeout_leaves_reservation(trial, monkeypatch):
    def timeout(*args):
        raise TimeoutError("private provider details")

    monkeypatch.setattr(pilot.fido2_adapter, "get_assertion_receipt", timeout)
    assert pilot.run_replacement(trial.path) == 1
    assert trial.dispatches == 0
    assert _reservation_state(trial) == "reserved"
    assert "private provider details" not in json.dumps(events(trial))


def test_positive_decline_is_recorded(trial):
    trial.approved = False
    assert pilot.run_replacement(trial.path) == 1
    assert _reservation_state(trial) == "denied"


def test_receipt_save_failure_preserves_inert_request(trial, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("private error")

    monkeypatch.setattr(authz, "write_receipt_artifact", fail)
    assert pilot.run_replacement(trial.path) == 3
    assert _reservation_state(trial) == "reserved"
    assert trial.dispatches == 0 and trial.profile.pending()


def test_issuance_interruption_preserves_gate(trial, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("private error")

    monkeypatch.setattr(authz, "issue_capability", fail)
    assert pilot.run_replacement(trial.path) == 3
    assert _reservation_state(trial) == "issuing"
    assert trial.dispatches == 0 and trial.profile.pending()


def test_profile_failure_after_pending_is_attention(trial, monkeypatch):
    original = trial.profile.snapshot

    def broken():
        if trial.profile.marker and trial.profile.marker[2]:
            raise pilot.PilotProfileError("target_unavailable")
        return original()

    monkeypatch.setattr(trial.profile, "snapshot", broken)
    assert pilot.run_replacement(trial.path) == 3
    assert trial.dispatches == 0 and trial.profile.pending()


def test_invalid_or_oversized_text_never_prompts(trial):
    for bad in (b"\xff", b"X" * (trial.profile.descriptor.maximum_size_bytes + 1)):
        trial.path.write_bytes(bad)
        assert pilot.run_replacement(trial.path) == 1
    assert trial.receipts == 0 and trial.dispatches == 0


def test_stopped_event_rejects_unexpected_fields_or_reason(trial):
    records = pilot._Records(
        TaskLedger(str(trial.profile.state_dir)), "request", "attempt", ""
    )
    for fields in (
        {
            "reason_code": "operator_declined",
            "disposition_code": 1,
            "user_input": "private",
        },
        {"reason_code": "not an approved reason", "disposition_code": 1},
    ):
        with pytest.raises(ValueError):
            records.append("stopped", fields)
    assert not events(trial)


def test_revocation_during_last_target_recheck_stops_dispatch(trial, monkeypatch):
    original = trial.profile.snapshot

    def snapshot():
        if trial.profile.marker and trial.profile.marker[2] and trial.dispatches == 0:
            authz.CredentialStore(str(trial.profile.state_dir)).revoke(
                trial.profile.credential_id
            )
        return original()

    monkeypatch.setattr(trial.profile, "snapshot", snapshot)
    assert pilot.run_replacement(trial.path) == 1
    assert trial.dispatches == 0 and not trial.profile.pending()


def test_confirmation_identifies_actual_target_and_escapes_control_characters(
    monkeypatch, capsys
):
    import sys
    from pathlib import Path

    profile = SimpleNamespace(
        descriptor=MediatedFileDescriptor("A", "target.txt", 1024),
        registry=SimpleNamespace(workspace_root=str(Path.cwd())),
        scope_digest=sha256_digest(b"profile"),
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "YES")
    assert pilot._confirm_preview(profile, b"old\n", b"\x1b[2J\x7f", "request", "nonce")
    output = capsys.readouterr().out
    assert pilot._quoted(str(Path.cwd() / "target.txt")) in output
    assert profile.scope_digest in output
    assert "\x1b" not in output and "\x7f" not in output


def test_interrupted_dispatch_retains_exact_preissued_effect(trial, monkeypatch):
    from triage_core.mediated_effect import (
        AuthorizedContentEffect,
        LocalOperatorContext,
        build_client_request,
        build_plan_linkage,
        capability_binding_fields,
    )

    def interrupted_dispatch(registry, effect, content):
        trial.profile.content = content
        raise SystemExit(99)

    monkeypatch.setattr(pilot, "execute_replacement", interrupted_dispatch)
    with pytest.raises(SystemExit):
        pilot.run_replacement(trial.path)
    log = events(trial)
    kinds = [event["event_type"] for event in log]
    binding_name = "operator_replacement_approved_effect"
    assert (
        kinds.index(authz.EVENT_RECEIPT_RECORDED)
        < kinds.index(binding_name)
        < kinds.index(authz.EVENT_CAPABILITY_ISSUED)
    )
    bound = log[kinds.index(binding_name)]["payload"]
    effect = AuthorizedContentEffect.from_mapping(bound["effect"])
    assert effect.expected_pre_digest == sha256_digest(b"old\r\n")
    assert effect.expected_post_digest == sha256_digest(b"new\n")
    assert effect.target_file_id == "A" and effect.canonical_relpath == "note.txt"
    local = LocalOperatorContext(
        bound["profile_digest"], effect.broker_connection_id, bound["client_request_id"]
    )
    assert local.declared_context_digest() == effect.declared_context_digest
    request = build_client_request(effect, task_id=bound["client_request_id"])
    linkage = build_plan_linkage(effect, request, decision_id=bound["decision_id"])
    receipt_record = log[kinds.index(authz.EVENT_RECEIPT_RECORDED)]["payload"]
    receipt = authz.read_receipt_artifact(
        str(trial.profile.state_dir / receipt_record["receipt_artifact_path"]),
        bound["receipt_digest"],
    )
    for field, value in capability_binding_fields(effect, request, linkage).items():
        assert getattr(receipt.request, field) == value
    assert claim_state(trial) == "claimed" and trial.profile.pending()
    assert "operator_replacement_executor" not in kinds


def test_preissue_effect_evidence_failure_stops_issuance(trial, monkeypatch):
    real = TaskLedger.append_event

    def fail(self, task_id, name, payload):
        if name == "operator_replacement_approved_effect":
            raise OSError("storage unavailable")
        return real(self, task_id, name, payload)

    monkeypatch.setattr(TaskLedger, "append_event", fail)
    assert pilot.run_replacement(trial.path) == 3
    assert trial.profile.pending() and trial.dispatches == 0
    assert _reservation_state(trial) == "reserved"
    assert authz.EVENT_CAPABILITY_ISSUED not in [
        event["event_type"] for event in events(trial)
    ]


def test_executor_pre_digest_contradiction_survives_in_both_observations(trial):
    trial.reason = "pre_digest_mismatch"
    trial.after = b"old\r\n"  # independent read sees precondition restored
    assert pilot.run_replacement(trial.path) == 3
    payloads = {e["event_type"]: e["payload"] for e in events(trial)}
    executor = payloads["operator_replacement_executor"]
    assert executor["reason_code"] == "pre_digest_mismatch"
    assert executor["observed_pre_digest"] == sha256_digest(b"transient third value")
    assert executor["observed_post_digest"] == ""
    assert payloads["operator_replacement_observation"][
        "observed_digest"
    ] == sha256_digest(b"old\r\n")
    assert claim_state(trial) == "claimed"


@pytest.mark.parametrize(
    ("reason", "after", "effect_code", "terminal"),
    [
        ("ok", b"new\n", 0, "completed"),
        ("replacement_refused", b"old\r\n", 1, "failed"),
    ],
)
def test_cleanup_failure_reports_one_final_status_and_preserves_terminal(
    trial, monkeypatch, capsys, reason, after, effect_code, terminal
):
    trial.reason, trial.after = reason, after

    def fail():
        raise pilot.PilotProfileError("pending_state_unavailable", attention=True)

    monkeypatch.setattr(trial.profile, "clear_pending", fail)
    assert pilot.run_replacement(trial.path) == 3
    out = capsys.readouterr().out
    assert out.count("reconciliation required") == 1
    assert "stopped (" not in out and "verified (" not in out
    records = {e["event_type"]: e["payload"] for e in events(trial)}
    summary = records["operator_replacement_summary"]
    failure = records["operator_replacement_cleanup_failed"]
    assert "exit_code" not in summary
    assert summary["disposition_code"] == failure["disposition_code"] == effect_code
    assert (
        failure["exit_code"] == 3 and failure["reason_code"] == "marker_cleanup_failed"
    )
    for key in ("execution_attempt_id", "client_request_id", "capability_id"):
        assert summary[key] == failure[key]
    assert claim_state(trial) == terminal and trial.profile.pending()
    assert pilot.run_replacement(trial.path) == 3 and trial.dispatches == 1


@pytest.mark.parametrize(
    "damage",
    ["nonhex_aaguid", "short_aaguid", "empty_cose", "bad_base64", "missing_coordinate",
     "wrong_key_type", "wrong_curve", "invalid_point"],
)
def test_unusable_selected_key_stops_before_preview_and_reservation(trial, monkeypatch, capsys, damage):
    from fido2 import cbor

    state = trial.profile.state_dir
    registry = Path(authz.CredentialStore(str(state)).path)
    document = json.loads(registry.read_bytes())
    record = document["credentials"][0]
    if damage == "nonhex_aaguid":
        record["aaguid"] = "zz" * 16
    elif damage == "short_aaguid":
        record["aaguid"] = "00" * 15
    elif damage == "empty_cose":
        record["public_key_cose"] = ""
    elif damage == "bad_base64":
        record["public_key_cose"] += "!!!!"
    else:
        key = cbor.decode(authz.b64url_decode(record["public_key_cose"]))
        if damage == "missing_coordinate":
            del key[-2]
        elif damage == "wrong_key_type":
            key[1] = 3
        elif damage == "wrong_curve":
            key[-1] = 2
        elif damage == "invalid_point":
            key[-2] = key[-3] = bytes(32)
        record["public_key_cose"] = authz.b64url_encode(cbor.encode(key))
    registry.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(pilot, "_confirm_preview", lambda *args: pytest.fail("unexpected preview"))

    assert pilot.run_replacement(trial.path) == 1
    assert capsys.readouterr().out.strip() == "stopped (credential_registry_unavailable)"
    assert not Path(pilot.request_reservation.default_db_path(str(state))).exists()
    assert not trial.profile.pending() and not events(trial)
    assert (trial.receipts, trial.dispatches) == (0, 0)


def test_selected_key_damaged_after_issuance_retains_pending_attempt(trial, monkeypatch):
    registry = Path(authz.CredentialStore(str(trial.profile.state_dir)).path)
    issue = authz.issue_capability

    def issue_then_damage(*args, **kwargs):
        result = issue(*args, **kwargs)
        document = json.loads(registry.read_bytes())
        document["credentials"][0]["public_key_cose"] = ""
        registry.write_text(json.dumps(document), encoding="utf-8")
        return result

    monkeypatch.setattr(authz, "issue_capability", issue_then_damage)
    assert pilot.run_replacement(trial.path) == 3
    assert _reservation_state(trial) == "authorized"
    assert trial.profile.pending() and trial.dispatches == 0
    assert not any(row["event_type"] == authz.EVENT_CAPABILITY_CLAIMED for row in events(trial))
