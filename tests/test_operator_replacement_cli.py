"""Installed entry point parsing is independent of pilot provisioning."""
import sys
from pathlib import Path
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
