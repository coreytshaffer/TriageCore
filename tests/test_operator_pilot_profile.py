"""CR-154 checks for one Windows target and its private pilot state."""
import json
import os
import subprocess
import sys

import pytest

from triage_core import operator_pilot_profile as pilot

PROFILE = {
    "schema": "triagecore.operator_replacement_profile.v1",
    "approver_id": "operator-a",
    "credential_id": "cGlsb3Q",
    "target_file_id": "pilot-file",
    "target_name": "target.txt",
    "maximum_size_bytes": 512,
}


@pytest.mark.parametrize("changes", [
    {"invented": True}, {"maximum_size_bytes": True}, {"maximum_size_bytes": 65537},
    {"target_name": "../other"}, {"target_name": ".tcx-bak-other"},
    {"target_file_id": "id\u202efile"}, {"approver_id": "X\n"},
    {"credential_id": "not==base64"}, {"target_name": "a.txt:stream"},
])
def test_profile_rejects_invalid_or_ambiguous_fields(changes):
    with pytest.raises(pilot.PilotProfileError, match="profile_invalid"):
        pilot._decode_profile(json.dumps({**PROFILE, **changes}).encode())


def test_profile_rejects_duplicate_member():
    blob = json.dumps(PROFILE).replace('"operator-a"', '"operator-a","approver_id":"operator-a"')
    with pytest.raises(pilot.PilotProfileError, match="profile_invalid"):
        pilot._decode_profile(blob.encode())


@pytest.fixture
def installation(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("native Windows fixture")
    from triage_core import public_export_staging as native

    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    state.mkdir()
    workspace.mkdir()
    sid = "*" + native._win_user_sid().decode("ascii")
    subprocess.run(["icacls", str(state), "/setowner", sid], check=True, capture_output=True)
    subprocess.run(["icacls", str(state), "/inheritance:r", "/grant:r", sid + ":(OI)(CI)F"],
                   check=True, capture_output=True)
    subprocess.run(["icacls", str(state), "/remove:g", "*S-1-5-18", "*S-1-5-32-544"],
                   check=True, capture_output=True)
    (state / "profile.json").write_text(json.dumps(PROFILE), encoding="utf-8")
    (state / "pilot.lock").touch()
    target = workspace / "target.txt"
    target.write_bytes(b"before\r\n")
    subprocess.run(["icacls", str(target), "/inheritance:d"], check=True, capture_output=True)
    monkeypatch.setattr(pilot, "_pilot_root", lambda: tmp_path)
    return tmp_path


def test_true_reader_and_marker(installation):
    from uuid import uuid4

    try:
        p = pilot.load_profile()
    except pilot.PilotProfileError as exc:
        # Show the bounded native preflight reason for this disposable fixture.
        if isinstance(exc.__context__, pilot.storage.StorageError):
            raise exc from exc.__context__
        raise
    assert p.state_dir == installation / "state"
    with p.lock():
        seen = p.snapshot()
        assert seen.content == b"before\r\n" and seen.identity and not seen.residue
        assert not p.pending()
        req, att, cap = (str(uuid4()) for _ in range(3))
        p.set_pending(req, att)
        p.set_pending(req, att, cap)
        assert p.pending()
        payload = json.loads((p.state_dir / "pending.json").read_bytes())
        assert payload["request_id"] == req and payload["capability_id"] == cap
        with pytest.raises(pilot.PilotProfileError):
            p.set_pending(str(uuid4()), str(uuid4()))
        p.clear_pending()
        assert not p.pending()
    (installation / "workspace" / ".tcx-tmp-sample.tmp").touch()
    assert p.snapshot().residue == (".tcx-tmp-sample.tmp",)


def test_group_default_owner_refused_before_creating_state(installation, monkeypatch):
    state = installation / "state"
    initial = set(state.iterdir())
    monkeypatch.setattr(pilot, "process_default_owner_sid", lambda: b"S-1-5-32-544")
    with pytest.raises(pilot.PilotProfileError, match="state_default_owner_unsupported"):
        pilot.load_profile()
    assert set(state.iterdir()) == initial


def test_state_hardlink_is_refused(installation):
    foreign = installation / "elsewhere"
    foreign.write_bytes(b"do not touch")
    os.link(foreign, installation / "state" / "ledger.jsonl")
    with pytest.raises(pilot.PilotProfileError), pilot.load_profile().lock():
        pytest.fail("exposed a redirected state store")
    assert foreign.read_bytes() == b"do not touch"


def test_lock_excludes_a_second_process_and_releases(installation):
    p = pilot.load_profile()
    script = """from pathlib import Path
import sys
from triage_core import operator_pilot_profile as p
p._pilot_root = lambda: Path(sys.argv[1])
try:
    with p.load_profile().lock():
        pass
except p.PilotProfileError as exc:
    print(exc.reason)
    sys.exit(1)
"""
    def child():
        return subprocess.run([sys.executable, "-c", script, str(installation)],
                              capture_output=True, text=True, timeout=20, check=False)
    with p.lock():
        result = child()
        assert result.returncode == 1 and result.stdout.strip() == "pilot_busy", result.stderr
    assert child().returncode == 0


@pytest.mark.parametrize("content, reason", [(b"\xff", "target_not_utf8"), (b"x"*513, "target_size_exceeded")])
def test_target_refusal_before_ceremony(installation, content, reason):
    target = installation / "workspace" / "target.txt"
    target.write_bytes(content)
    with pytest.raises(pilot.PilotProfileError, match=reason):
        pilot.load_profile().snapshot()


def test_dacl_inheritance_rejected_on_target(installation):
    target = installation / "workspace" / "target.txt"
    subprocess.run(["icacls", str(target), "/inheritance:e"], capture_output=True, check=True)
    with pytest.raises(pilot.PilotProfileError, match="target_metadata_unsupported"):
        pilot.load_profile().snapshot()


def test_state_reader_permission_does_not_count_as_private(installation):
    state = installation / "state"
    subprocess.run(["icacls", str(state), "/grant", "*S-1-1-0:(OI)(CI)R"],
                   capture_output=True, check=True)
    with pytest.raises(pilot.PilotProfileError):
        pilot.load_profile()


def test_target_hardlink_and_crashed_process_lock(installation):
    p = pilot.load_profile()
    script = """import os, sys
from pathlib import Path
from triage_core import operator_pilot_profile as p
p._pilot_root = lambda: Path(sys.argv[1])
with p.load_profile().lock():
    os._exit(19)
"""
    child = subprocess.run([sys.executable, "-c", script, str(installation)],
                           capture_output=True, timeout=20, check=False)
    assert child.returncode == 19
    with p.lock():
        os.link(installation / "workspace" / "target.txt", installation / "foreign.txt")
        with pytest.raises(pilot.PilotProfileError, match="target_alias"):
            p.snapshot()


def test_unreadable_marker_is_never_interpreted_as_absent(installation):
    p = pilot.load_profile()
    with p.lock():
        (p.state_dir / "pending.json").write_bytes(b"{")
        assert p.pending()
        with pytest.raises(pilot.PilotProfileError) as error:
            p.set_pending("new-request", "attempt")
        assert error.value.attention
        assert (p.state_dir / "pending.json").read_bytes() == b"{"
