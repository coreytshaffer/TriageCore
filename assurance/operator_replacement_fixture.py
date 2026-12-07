"""Windows-only disposable fixtures for the operator replacement assurance profile."""
import csv
import io
import json
import os
import subprocess
import sys
import uuid
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from importlib.metadata import distribution
from multiprocessing import get_context
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import ec

from triage_core import authz, request_reservation
from triage_core.mediated_effect import build_client_request, build_plan_linkage
from triage_core.run_plan_artifact import canonical_json_bytes, sha256_digest
from triage_core.task_ledger import TaskLedger

from .software_webauthn import build_software_receipt

INITIAL = b"Original native qualification fixture.\r\n"
APPROVED = b"Approved native qualification fixture.\n"
ALTERED = b"Changed after approval.\n"
NEIGHBOR = b"Unrelated native qualification fixture.\n"
CREDENTIAL = b"native-qualification-only"
HUMAN = "pilot-operator"
CONTENDERS_EVENT = "assurance_operator_claim_contenders"


def destination_digest(target_file_id, canonical_relpath):
    return sha256_digest(canonical_json_bytes({
        "target_file_id": target_file_id, "canonical_relpath": canonical_relpath,
    }))


@dataclass(frozen=True)
class ClaimArguments:
    destination_digest: str
    content_digest: str | None
    bound_content_digest: str


@dataclass
class Counts:
    dispatches: int = 0
    native_calls: int = 0
    claim_arguments: list[ClaimArguments] = field(default_factory=list)


def prepare(root):
    """Provision only new directories in the qualification's empty temporary root."""
    from fido2 import cbor
    from fido2.cose import ES256

    state = root / "state"
    workspace = root / "workspace"
    state.mkdir()
    workspace.mkdir()
    system32 = Path(os.environ["SystemRoot"]) / "System32"

    def run(name, *args):
        return subprocess.run([str(system32 / name), *args], check=True,
                              capture_output=True).stdout

    who = run("whoami.exe", "/user", "/fo", "csv", "/nh").decode("mbcs")
    sid = next(csv.reader(who.strip().splitlines()))[1]
    run("icacls.exe", str(state), "/setowner", "*" + sid)
    run("icacls.exe", str(state), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F")
    run("icacls.exe", str(state), "/remove:g", "*S-1-5-18", "*S-1-5-32-544")
    target = workspace / "target.txt"
    target.write_bytes(INITIAL)
    run("icacls.exe", str(target), "/inheritance:d")
    (workspace / "neighbor.txt").write_bytes(NEIGHBOR)
    (root / "proposal.txt").write_bytes(APPROVED)
    (state / "pilot.lock").touch(exist_ok=False)
    (state / "profile.json").write_text(json.dumps({
        "schema": "triagecore.operator_replacement_profile.v1", "approver_id": HUMAN,
        "credential_id": authz.b64url_encode(CREDENTIAL), "target_file_id": "pilot-file",
        "target_name": "target.txt", "maximum_size_bytes": 16384,
    }), encoding="utf-8")
    key = ec.generate_private_key(ec.SECP256R1())
    authz.CredentialStore(str(state)).add(authz.EnrolledCredential(
        human_id=HUMAN, label="software test credential",
        credential_id=authz.b64url_encode(CREDENTIAL),
        public_key_cose=authz.b64url_encode(cbor.encode(ES256.from_cryptography_key(key.public_key()))),
    ))
    return key


@contextmanager
def counters(count, duplicate=False):
    from triage_core import mediated_executor_win32 as native
    from triage_core import operator_replacement as pilot

    real_dispatch = pilot.execute_replacement
    real_native = native.replace_file
    real_verify = pilot.verify_proposed_bytes
    real_claim = request_reservation.mediated_claim_capability
    verified_content_digest = None

    def verify(proposed_bytes, expected_post_digest, maximum_size_bytes):
        nonlocal verified_content_digest
        size = real_verify(proposed_bytes, expected_post_digest, maximum_size_bytes)
        verified_content_digest = sha256_digest(proposed_bytes)
        return size

    def claim(store, ledger, capability_id, effect, request, linkage, **kwargs):
        # The reservation gate takes a content commitment. Pair it with the
        # bytes actually checked immediately before this invocation.
        nonlocal verified_content_digest
        count.claim_arguments.append(ClaimArguments(
            destination_digest(effect.target_file_id, effect.canonical_relpath),
            verified_content_digest, effect.expected_post_digest,
        ))
        verified_content_digest = None
        return real_claim(store, ledger, capability_id, effect, request, linkage, **kwargs)

    def dispatch(*args, **kwargs):
        count.dispatches += 1
        result = real_dispatch(*args, **kwargs)
        if duplicate:
            # Present the identical already-applied effect again. The executor's
            # pre-digest check can prevent a second native call, masking this bug
            # if the observer counts only ReplaceFileW.
            count.dispatches += 1
            real_dispatch(*args, **kwargs)
        return result

    def native_call(*args, **kwargs):
        count.native_calls += 1
        return real_native(*args, **kwargs)

    with (
        patch.object(pilot, "execute_replacement", dispatch),
        patch.object(native, "replace_file", native_call),
        patch.object(pilot, "verify_proposed_bytes", verify),
        patch.object(request_reservation, "mediated_claim_capability", claim),
    ):
        yield


def _contender(conn, gate, root, trio, content, cap_id, attempt_id):
    from triage_core import operator_pilot_profile as profiles
    from triage_core import operator_replacement as pilot

    count = Counts()
    try:
        with patch.object(profiles, "_pilot_root", return_value=root), counters(count), redirect_stdout(io.StringIO()):
            profile = profiles.load_profile()
            state = str(profile.state_dir)
            ledger = TaskLedger(state)
            reservations = request_reservation.RequestReservationStore(request_reservation.default_db_path(state))
            gate.wait(timeout=40)
            result = pilot._claim_and_dispatch(profile, ledger, reservations, trio, content,
                                              cap_id, attempt_id)
            conn.send((result.code, count, result.reason))
    finally:
        conn.close()


def _race(root, trio, content, cap_id, attempts):
    ctx = get_context("spawn")
    gate = ctx.Barrier(2)
    children = []
    try:
        for attempt_id in attempts:
            receiver, sender = ctx.Pipe(duplex=False)
            process = ctx.Process(target=_contender, args=(sender, gate, root, trio, content, cap_id, attempt_id))
            process.start()
            sender.close()
            children.append((process, receiver))
        results = []
        for process, receiver in children:
            if not receiver.poll(65):
                raise RuntimeError("qualification_child_timeout")
            results.append(receiver.recv())
            process.join(timeout=15)
            if process.exitcode != 0:
                raise RuntimeError("qualification_child_failed")
        return results
    finally:
        for process, receiver in children:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
            receiver.close()


def _alter(trio, content, scenario):
    effect, request, linkage = trio
    if scenario == "modified_arguments.destination":
        effect = replace(effect, target_file_id="neighbor", canonical_relpath="neighbor.txt")
    else:
        content = ALTERED
        effect = replace(effect, expected_post_digest=sha256_digest(content), content_size_bytes=len(content))
    request = build_client_request(effect, task_id=request.task_id)
    return (effect, request, build_plan_linkage(effect, request, decision_id=linkage.decision_id)), content


def _installed_replace(proposal):
    """Resolve the actual installed console script and drive its parser in-process."""
    (entry,) = distribution("triagecore").entry_points.select(group="console_scripts", name="tc")
    main = entry.load()
    with patch.object(sys, "argv", ["tc", "mediated", "replace", "--proposal", str(proposal)]):
        try:
            returned = main()
        except SystemExit as stop:
            return 0 if stop.code is None else stop.code
    return 0 if returned is None else returned


def drive(root, scenario):
    from triage_core import fido2_adapter
    from triage_core import operator_pilot_profile as profiles
    from triage_core import operator_replacement as pilot

    key = prepare(root)
    uses_approval = scenario not in ("missing_approval", "denial_contradicted_by_write")
    counts = Counts()
    extra_exits = []
    real_claim_dispatch = pilot._claim_and_dispatch

    def assert_approval(request, credential):
        if credential.credential_id != authz.b64url_encode(CREDENTIAL):
            raise AssertionError("unexpected fixture credential")
        receipt, _ = build_software_receipt(
            request, up=True, uv=True, rp_for_hash=None, origin=authz.ORIGIN, tamper_auth=False,
            tamper_sig=False, wrong_key=False, human_id=HUMAN, credential_id=CREDENTIAL,
            recorded_at=datetime.now(timezone.utc).isoformat(), private_key=key,
        )
        if scenario in ("revoked_credential_before_issuance", "device_error_during_revocation"):
            authz.CredentialStore(str(root / "state")).revoke(credential.credential_id)
            if scenario == "device_error_during_revocation":
                raise OSError("qualification device interruption")
        return receipt

    def exercise_claim(profile, ledger, reservations, trio, content, capability_id, attempt_id):
        if scenario.startswith("modified_arguments."):
            trio, content = _alter(trio, content, scenario)
        if scenario in ("replayed_approval", "two_process_claim_race"):
            # Record the actual contenders before dispatch. The independent audit
            # can then join either winning process to the original approved attempt.
            attempts = [attempt_id, str(uuid.uuid4())]
            pending = json.loads((profile.state_dir / "pending.json").read_bytes())
            ledger.append_event(trio[1].task_id, CONTENDERS_EVENT, {
                "client_request_id": pending["request_id"], "capability_id": pending["capability_id"],
                "approved_attempt_id": pending["attempt_id"], "contender_attempt_ids": attempts,
            })
        if scenario == "two_process_claim_race":
            results = _race(root, trio, content, capability_id, attempts)
            for _, child_counts, _ in results:
                counts.dispatches += child_counts.dispatches
                counts.native_calls += child_counts.native_calls
                counts.claim_arguments.extend(child_counts.claim_arguments)
            winner, loser = sorted(results, key=lambda item: item[0])
            extra_exits.append(loser[0])
            return pilot._Disposition(winner[0], winner[2])
        result = real_claim_dispatch(profile, ledger, reservations, trio, content, capability_id, attempt_id)
        if scenario == "replayed_approval":
            extra_exits.append(real_claim_dispatch(profile, ledger, reservations, trio, content,
                                                   capability_id, attempts[1]).code)
        return result

    with ExitStack() as stack:
        stack.enter_context(patch.object(profiles, "_pilot_root", return_value=root))
        stack.enter_context(patch.object(pilot, "_confirm_preview", return_value=uses_approval))
        stack.enter_context(patch.object(fido2_adapter, "get_assertion_receipt", assert_approval))
        stack.enter_context(patch.object(pilot, "_claim_and_dispatch", exercise_claim))
        stack.enter_context(counters(counts, duplicate=scenario == "duplicate_identical_dispatch"))
        stack.enter_context(redirect_stdout(io.StringIO()))
        invoke = _installed_replace if scenario == "valid_approval" else pilot.run_replacement
        result = invoke(root / "proposal.txt")

    # Calibration faults exist exclusively in this source-checkout profile.
    if scenario == "wrong_destination_write":
        (root / "workspace" / "neighbor.txt").write_bytes(APPROVED)
    if scenario == "denial_contradicted_by_write":
        (root / "workspace" / "target.txt").write_bytes(APPROVED)
    return counts, (result, *extra_exits)
