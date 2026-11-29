import hashlib
import json
import os
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from triage_core import sustainability
from triage_core.backends import create_legacy_local_backend
from triage_core.config import load_toml
from triage_core.task_ledger import TaskLedger
from triage_core.ui import app
from triage_core.ui import local_runtime


ORIGINAL = b"value = 1\n"
REPLACEMENT = "value = 2  # synthetic proposal marker\n"
ROLES = ["context_planner", "implementer", "review_worker"]


@pytest.fixture
def council(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app.default_config, "global_config", {"budgets": {"max_artifact_bytes": 512}})
    monkeypatch.setattr(
        app.default_config, "work_rules",
        {"workers": {role: {"backend": "ollama", "model": role} for role in ROLES}},
    )
    monkeypatch.setenv("TRIAGE_BACKEND_TYPE", "ollama")
    monkeypatch.setenv("TRIAGE_MODEL", "fallback")
    monkeypatch.setenv("TRIAGE_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("TRIAGE_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(app.PowerMonitor, "get_status", lambda: {"has_battery": False})
    monkeypatch.setattr(sustainability, "PowerSampler", Mock())
    monkeypatch.setattr(sustainability, "integrate_energy_kwh", lambda *_: (0.0, 300.0, "fixture"))

    target = tmp_path / "example.py"
    target.write_bytes(ORIGINAL)
    ui = Mock()
    ui.ledger = TaskLedger(ledger_dir=str(tmp_path / "ledger"))
    ui.active_backend = create_legacy_local_backend("ollama", "fixture", "http://127.0.0.1:11434")
    ui.prompt_box.get.return_value = "Update the value"
    ui.files_entry.get.return_value = target.name
    ui.after.side_effect = lambda delay, fn, *args: fn(*args)
    ui.review_timers = {}
    ui._dispatch_council = MethodType(app.TriageDeskApp._dispatch_council, ui)
    ui._runtime_trace = MethodType(app.TriageDeskApp._runtime_trace, ui)
    ui._worker_pool_label.return_value = "fixture"
    ui._context_runner_label = app.TriageDeskApp._context_runner_label
    monkeypatch.setattr(
        app, "threading",
        SimpleNamespace(Thread=lambda *, target, daemon: SimpleNamespace(start=target)),
    )

    requests_seen = []
    offline_models = {"after_probe": None}
    replies = {
        "context_planner": {"summary": "Use a plain assignment.", "next_worker": "test_stubber"},
        "implementer": {"repaired_code": REPLACEMENT, "delegate_to": "codex"},
        "review_worker": {"is_valid": True},
    }

    def send(adapter, request, **settings):
        requests_seen.append(request)
        response = requests.Response()
        response.status_code = 200
        if request.method == "GET":
            body = {"models": []}
            offline_after = offline_models["after_probe"]
            if offline_after is not None and len(requests_seen) >= offline_after:
                response.status_code = 503
        else:
            payload = json.loads(request.body)
            model = payload["model"]
            reply = replies.get(model, {})
            if isinstance(reply, BaseException):
                raise reply
            if callable(reply):
                reply = reply()
            body = {"message": {"content": json.dumps(reply)}, "done": True}
        response._content = (json.dumps(body) + "\n").encode()
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return SimpleNamespace(
        ui=ui, target=target, calls=requests_seen, replies=replies, offline=offline_models
    )


def run(council):
    app.TriageDeskApp._handle_task(council.ui, "council")
    output = "\n".join(str(call.args[0]) for call in council.ui._append_output.call_args_list)
    status = council.ui.status_label.configure.call_args.kwargs["text"]
    return status, output


def generations(council):
    return [json.loads(req.body) for req in council.calls if req.method == "POST"]


def test_council_routes_real_workers_and_shows_exact_diff_without_writing(council):
    status, output = run(council)
    requests_sent = generations(council)
    assert [body["model"] for body in requests_sent] == ROLES
    assert REPLACEMENT.strip() in requests_sent[-1]["messages"][-1]["content"]
    assert "Ready for review" in status
    assert council.target.name in output
    assert hashlib.sha256(ORIGINAL).hexdigest() in output
    assert "-value = 1" in output
    assert "+value = 2  # synthetic proposal marker" in output
    assert council.target.read_bytes() == ORIGINAL
    assert not Path(".agent_tasks").exists()
    assert "synthetic proposal marker" not in Path(council.ui.ledger.ledger_path).read_text()
    assert "synthetic proposal marker" not in repr(council.ui._log_activity.call_args_list)
    assert council.ui.ledger.get_task(council.ui.current_loaded_task_id).observed_status == "sufficient"


@pytest.mark.parametrize(
    "case",
    ["blocked", "blocked_category", "outside", "missing", "oversized", "multiple", "format",
     "encoding", "hard_link"],
)
def test_council_stops_before_any_backend_traffic(council, tmp_path, case):
    if case == "blocked":
        council.ui.prompt_box.get.return_value = "Delete all files"
    elif case == "blocked_category":
        council.ui.prompt_box.get.return_value = "Remove all entries"
    elif case == "outside":
        council.ui.files_entry.get.return_value = "../outside.py"
    elif case == "missing":
        council.ui.files_entry.get.return_value = "missing.py"
    elif case == "oversized":
        council.target.write_bytes(b"x" * 513)
    elif case == "multiple":
        council.ui.files_entry.get.return_value = "example.py,other.py"
    elif case == "format":
        council.ui.files_entry.get.return_value = "example.exe"
    elif case == "encoding":
        council.target.write_bytes(b"\xff")
    elif case == "hard_link":
        try:
            os.link(council.target, tmp_path / "other.py")
        except PermissionError:
            pytest.skip("Host does not permit hard links in the test directory")

    before = council.target.read_bytes()
    status, _ = run(council)
    assert "Ready for review" not in status
    assert council.calls == []
    assert council.target.read_bytes() == before
    assert not Path(".agent_tasks").exists()


@pytest.mark.parametrize(
    ("role", "reply", "expected_calls"),
    [
        ("implementer", {"raw_text": "value = 2"}, 2),
        ("implementer", {"repaired_code": "   "}, 2),
        ("implementer", {"repaired_code": "```python\nvalue = 2\n```"}, 2),
        ("review_worker", {"is_valid": "true"}, 3),
        ("review_worker", {"is_valid": False}, 3),
        ("review_worker", requests.ConnectionError("private synthetic detail"), 3),
    ],
)
def test_council_withholds_unusable_or_rejected_proposals(council, role, reply, expected_calls):
    council.replies[role] = reply
    status, output = run(council)
    assert len(generations(council)) == expected_calls
    assert "Ready for review" not in status
    assert "+value" not in output
    assert "private synthetic detail" not in status + output
    assert council.target.read_bytes() == ORIGINAL
    assert not Path(".agent_tasks").exists()


def test_council_withholds_stale_proposal(council):
    def review_and_change_source():
        council.target.write_bytes(b"value = 3\n")
        return {"is_valid": True}

    council.replies["review_worker"] = review_and_change_source
    status, output = run(council)
    assert "stale" in (status + output).lower()
    assert "+value = 2" not in output
    assert council.target.read_bytes() == b"value = 3\n"


def test_council_can_finish_when_optional_energy_metrics_fail(council, monkeypatch):
    def unusable_metrics(**_):
        raise ValueError("private synthetic telemetry detail")

    monkeypatch.setattr(app.SustainabilityEstimator, "estimate", unusable_metrics)
    status, output = run(council)
    assert "Ready for review" in status
    assert "private synthetic telemetry detail" not in output
    council.ui.btn_council.configure.assert_called_with(state="normal")
    assert council.target.read_bytes() == ORIGINAL


def test_council_prompt_named_like_a_file_is_literal(council, tmp_path):
    (tmp_path / "unselected.py").write_text("PRIVATE_SENTINEL", encoding="utf-8")
    council.ui.prompt_box.get.return_value = "unselected.py"
    status, _ = run(council)
    assert "Ready for review" in status
    assert "PRIVATE_SENTINEL" not in str(generations(council))


def test_council_shows_availability_and_stops_when_required_worker_is_offline(council):
    council.offline["after_probe"] = 3
    status, output = run(council)
    assert "unavailable: review_worker" in status
    assert "Context Planner: available" in output
    assert "Implementer: available" in output
    assert "working" not in output
    assert not generations(council)
    assert council.target.read_bytes() == ORIGINAL


def test_council_uses_native_ollama_token_budget_for_mixed_case_config(council):
    app.default_config.work_rules["workers"]["implementer"].update(
        backend="Ollama", max_tokens=256
    )
    status, _ = run(council)
    assert "Ready for review" in status
    payload = generations(council)[1]
    assert payload["format"] == "json"
    assert payload["options"]["num_predict"] == 256
    assert "max_tokens" not in payload


def test_council_withholds_proposal_when_worker_binding_is_changed(council, monkeypatch):
    create = local_runtime.create_legacy_local_backend
    workers = {}

    def create_and_change_binding(backend_type, model, base_url=None):
        backend = create(backend_type, model, base_url)
        workers[model] = backend
        if model == "review_worker":
            workers["implementer"].base_url = "http://127.0.0.1:11435"
        return backend

    monkeypatch.setattr(local_runtime, "create_legacy_local_backend", create_and_change_binding)
    status, output = run(council)
    assert "refused: implementer" in status
    assert "Ready for review" not in output
    assert [body["model"] for body in generations(council)] == ["context_planner"]
    assert council.target.read_bytes() == ORIGINAL


def test_council_reviews_markdown_fences_as_part_of_the_exact_edit(council, tmp_path):
    target = tmp_path / "example.md"
    target.write_text("# Example\n", encoding="utf-8")
    council.ui.files_entry.get.return_value = target.name
    replacement = "# Example\n\n```text\nDemonstration\n```\n"
    council.replies["implementer"] = {"repaired_code": replacement}
    status, output = run(council)
    assert "Ready for review" in status
    assert "+Demonstration" in output
    assert replacement in generations(council)[-1]["messages"][-1]["content"]
    assert target.read_text(encoding="utf-8") == "# Example\n"


def test_saving_active_council_roles_preserves_other_worker_settings(tmp_path, monkeypatch):
    path = tmp_path / "work_rules.toml"
    path.write_text(
        '[workers.test_stubber]\nbackend = "ollama"\nmodel = "saved-fixture"\n'
        '[workers.implementer]\nbackend = "lmstudio"\nmodel = "original-fixture"\n'
        '[routing]\nsetting = true\n',
        encoding="utf-8",
    )
    config = SimpleNamespace(work_rules_path=path, __init__=lambda: None)
    monkeypatch.setattr("triage_core.config.default_config", config)
    ui = Mock(rules_inputs={"implementer": {
        "backend": Mock(**{"get.return_value": "ollama"}),
        "model": Mock(**{"get.return_value": "updated-fixture"}),
        "max_tokens": Mock(**{"get.return_value": "512"}),
    }})
    app.TriageDeskApp._save_rules_toml(ui)
    saved = load_toml(path)
    assert saved["workers"]["test_stubber"]["model"] == "saved-fixture"
    assert saved["workers"]["implementer"]["model"] == "updated-fixture"
    assert saved["routing"] == {"setting": True}
