"""Installed entry point parsing is independent of pilot provisioning."""
import os
import sys
from pathlib import Path, PurePath
from types import ModuleType

import pytest

from triage_core import tc_cli


@pytest.mark.parametrize("outcome", [0, 1, 3])
def test_replace_dispatches_only_the_proposal(monkeypatch, outcome):
    calls = []
    module = ModuleType("triage_core.operator_replacement")

    def run(proposal):
        calls.append(proposal)
        return outcome

    module.run_replacement = run
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(sys, "argv", ["tc", "mediated", "replace", "--proposal", "draft.txt"])
    with pytest.raises(SystemExit) as result:
        tc_cli.main()
    assert result.value.code == outcome
    assert calls == [Path("draft.txt")]


@pytest.mark.parametrize("args", [[], ["replace"], ["replace", "--target", "target.txt"]])
def test_mediated_incomplete_request_has_usage_status(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["tc", "mediated", *args])
    with pytest.raises(SystemExit) as result:
        tc_cli.main()
    assert result.value.code == 2


@pytest.mark.skipif(sys.platform != "win32", reason="Windows proposal path rules")
def test_windows_reads_proposal_without_legacy_pathlib_method(tmp_path, monkeypatch):
    from triage_core import operator_replacement as pilot

    proposal = tmp_path / "proposal.txt"
    proposal.write_bytes(b"approved bytes")
    if not hasattr(os.path, "isreserved"):
        # Emulate the modern API using the legacy runtime's actual name checks.
        legacy = PurePath.is_reserved
        monkeypatch.setattr(os.path, "isreserved", lambda name: legacy(Path(name)), raising=False)
    monkeypatch.delattr(PurePath, "is_reserved", raising=False)
    assert pilot._read_proposal(proposal, 20) == b"approved bytes"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows proposal path rules")
@pytest.mark.parametrize("relative", ["NUL.txt", "COM1/child.txt", "draft.txt:stream"])
def test_windows_refuses_reserved_proposal_components(tmp_path, relative):
    from triage_core import operator_replacement as pilot

    with pytest.raises(pilot._Refusal, match="^proposal_not_local_file$"):
        pilot._read_proposal(tmp_path / relative, 20)
