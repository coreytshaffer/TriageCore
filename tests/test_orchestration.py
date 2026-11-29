import json

import pytest
import requests
from unittest.mock import MagicMock, patch
from triage_core.orchestration import ProjectManager
from triage_core.work_orders import WorkOrder
from triage_core.validator_tools import ValidationResult

class DummyWorker:
    def __init__(self, role, outputs):
        self.role = role
        self.outputs = outputs
        self.call_count = 0
        self.model = "dummy-model"

    def process(self, order, stream_callback=None):
        out = self.outputs[min(self.call_count, len(self.outputs) - 1)]
        self.call_count += 1
        return out


def test_unavailable_desktop_workers_leave_required_work_incomplete(monkeypatch, tmp_path):
    import triage_core.worker_registry as worker_registry
    from triage_core.config import default_config

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(default_config, "get_ledger_dir", lambda: str(tmp_path))
    monkeypatch.setattr(default_config, "get_tasks_dir", lambda: str(tmp_path / "tasks"))
    ordinary_factory = MagicMock(side_effect=AssertionError("Unexpected default factory"))
    monkeypatch.setattr(worker_registry, "create_backend", ordinary_factory)
    desktop_factory = MagicMock(return_value=None)

    pm = ProjectManager(backend_factory=desktop_factory)
    result = pm.dispatch_task("Synthetic work", [], ["implementer"])

    assert desktop_factory.called
    ordinary_factory.assert_not_called()
    assert result["evaluation"]["local_result_status"] == "insufficient"


@pytest.mark.parametrize("fallback_allowed", [True, False])
def test_desktop_worker_primary_and_fallback_require_binding(
    monkeypatch, tmp_path, fallback_allowed
):
    from triage_core.config import default_config
    from triage_core.ui.local_runtime import connect_local_worker

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(default_config, "get_ledger_dir", lambda: str(tmp_path))
    monkeypatch.setattr(default_config, "get_tasks_dir", lambda: str(tmp_path / "tasks"))
    monkeypatch.setattr(default_config, "get_worker_config", lambda _role: {
        "backend": "lmstudio", "model": "primary-fixture"
    })
    monkeypatch.setattr(default_config, "get_global", lambda _section, key, default: {
        "default_type": "ollama", "default_model": "fallback-fixture"
    }.get(key, default))
    monkeypatch.setenv("TRIAGE_SUPERVISOR_BASE_URL", "http://example.invalid:1234/v1")
    monkeypatch.setenv("TRIAGE_OLLAMA_BASE_URL", (
        "http://127.0.0.1:11434" if fallback_allowed else "not-a-url"
    ))
    calls = []

    def send(adapter, request, **settings):
        assert request.url.startswith("http://127.0.0.1:11434/")
        calls.append(request)
        if request.method == "GET":
            body = {"models": [{"name": "fallback-fixture"}]}
        else:
            body = {"message": {"content": '{"repaired_code":"x = 1"}'}}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(body).encode()
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr("triage_core.orchestration.ValidatorTools.run", lambda *a, **kw: [
        ValidationResult(passed=True, validator="synthetic")
    ])

    pm = ProjectManager(backend_factory=connect_local_worker)
    result = pm.dispatch_task("Synthetic work", [], ["implementer"])

    worker = pm.registry.get_worker("implementer")
    if fallback_allowed:
        assert worker.backend_type == "ollama"
        assert worker.model == "fallback-fixture"
        assert [(r.method, r.suffix) for r in worker.backend.transport.sends] == [
            ("GET", "api/tags"), ("POST", "api/chat")
        ]
        assert any(r.method == "POST" for r in calls)
    else:
        assert calls == []
        assert worker is None
        assert result["evaluation"]["local_result_status"] == "insufficient"

def test_desktop_council_requires_a_worker_whose_guard_refuses_late(monkeypatch, tmp_path):
    from triage_core.config import default_config
    from triage_core.ui.local_runtime import connect_local_worker

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(default_config, "get_ledger_dir", lambda: str(tmp_path))
    monkeypatch.setattr(default_config, "get_tasks_dir", lambda: str(tmp_path / "tasks"))
    monkeypatch.setattr(default_config, "get_worker_config", lambda role: {
        "backend": "ollama", "model": role
    })
    monkeypatch.setenv("TRIAGE_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    sent_models = []

    def send(adapter, request, **settings):
        if request.method == "GET":
            body = {"models": []}
        else:
            model = json.loads(request.body)["model"]
            sent_models.append(model)
            output = {"is_valid": True} if model == "review_worker" else {"repaired_code": "x = 1"}
            body = {"message": {"content": json.dumps(output)}}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(body).encode()
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr("triage_core.orchestration.ValidatorTools.run", lambda *a, **kw: [
        ValidationResult(passed=True, validator="synthetic")
    ])
    pm = ProjectManager(backend_factory=connect_local_worker)
    planner = pm.registry.get_worker("context_planner").backend
    planner.backend.base_url = "http://127.0.0.1:11435"
    (tmp_path / "example.py").write_text("x = 1\n", encoding="utf-8")

    result = pm.dispatch_task(
        "Synthetic work", ["example.py"], ["context_planner", "implementer", "review_worker"]
    )

    assert sent_models == ["implementer", "review_worker"]
    assert planner.transport.refusal == "destination_binding_mismatch"
    assert result["evaluation"]["local_result_status"] == "insufficient"
    assert result["evaluation"]["unroutable_roles"] == ["context_planner"]
    failed = [order for order in pm.board.orders.values() if order.assigned_role == "context_planner"]
    assert len(failed) == 1
    assert failed[0].status == "failed"


def test_dispatch_task_success():
    pm = ProjectManager()
    
    # Mock registry
    context_planner = DummyWorker("context_planner", [{"summary": "Repo analyzed", "files_identified": []}])
    implementer = DummyWorker("implementer", [{"repaired_code": "print('ok')"}])
    review_worker = DummyWorker("review_worker", [{"is_valid": True, "issues_found": []}])
    
    pm.registry.workers = {
        "context_planner": context_planner,
        "implementer": implementer,
        "review_worker": review_worker
    }
    
    with patch("triage_core.orchestration.ValidatorTools.run") as mock_val_run:
        mock_val_run.return_value = [ValidationResult(passed=True, validator="dummy")]
        result = pm.dispatch_task(
            prompt="Fix issues",
            target_files=["file.py"],
            required_roles=["context_planner", "implementer", "review_worker"]
        )
    
    assert result["evaluation"]["local_result_status"] == "sufficient"
    assert context_planner.call_count == 1
    assert implementer.call_count == 1
    assert review_worker.call_count == 1

def test_dispatch_task_loopback():
    pm = ProjectManager()
    pm.budgets = {"max_local_attempts": 2}
    
    # Mock registry
    context_planner = DummyWorker("context_planner", [{"summary": "Repo analyzed", "files_identified": []}])
    implementer = DummyWorker("implementer", [
        {"repaired_code": "print('bad')"},
        {"repaired_code": "print('fixed')"}
    ])
    review_worker = DummyWorker("review_worker", [{"is_valid": True, "issues_found": []}])
    
    pm.registry.workers = {
        "context_planner": context_planner,
        "implementer": implementer,
        "review_worker": review_worker
    }
    
    with patch("triage_core.orchestration.ValidatorTools.run") as mock_val_run:
        # Fails first time, passes second time
        mock_val_run.side_effect = [
            [ValidationResult(passed=False, validator="dummy", issues=["syntax error"])],
            [ValidationResult(passed=True, validator="dummy", issues=[])]
        ]
        
        result = pm.dispatch_task(
            prompt="Fix issues",
            target_files=["file.py"],
            required_roles=["context_planner", "implementer", "review_worker"]
        )
    
    # Should resolve successfully after loopback repair
    assert result["evaluation"]["local_result_status"] == "sufficient"
    assert context_planner.call_count == 1
    # implementer called twice: once initially, once on loopback
    assert implementer.call_count == 2
    # review_worker called once after it finally passes
    assert review_worker.call_count == 1

def test_dispatch_task_early_delegation():
    pm = ProjectManager()
    
    # Mock registry: implementer decides to delegate to antigravity immediately
    context_planner = DummyWorker("context_planner", [{"summary": "Repo analyzed", "files_identified": []}])
    implementer = DummyWorker("implementer", [{"delegate_to": "antigravity"}])
    review_worker = DummyWorker("review_worker", [{"is_valid": True}])
    
    pm.registry.workers = {
        "context_planner": context_planner,
        "implementer": implementer,
        "review_worker": review_worker
    }
    
    result = pm.dispatch_task(
        prompt="Extreme refactoring",
        target_files=["file.py"],
        required_roles=["context_planner", "implementer", "review_worker"]
    )
    
    assert result["evaluation"]["local_result_status"] == "insufficient"
    assert result["evaluation"]["recommended_escalation"] == "antigravity"
    assert implementer.call_count == 1
    # review_worker should NEVER be called since execution halted
    assert review_worker.call_count == 0

def test_dispatch_task_next_worker():
    pm = ProjectManager()
    
    # Mock registry: context_planner suggests running test_stubber next
    context_planner = DummyWorker("context_planner", [{"summary": "Repo analyzed", "next_worker": "test_stubber"}])
    test_stubber = DummyWorker("test_stubber", [{"test_code": "def test(): pass"}])
    
    pm.registry.workers = {
        "context_planner": context_planner,
        "test_stubber": test_stubber
    }
    
    result = pm.dispatch_task(
        prompt="Analyze and stub tests",
        target_files=["file.py"],
        required_roles=["context_planner"]
    )
    
    assert context_planner.call_count == 1
    assert test_stubber.call_count == 1
    assert len(result["work_orders"]) == 2

def test_escalation_packet_uses_configured_tasks_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "triagecore.toml").write_text(
        "\n".join(
            [
                "[paths]",
                'tasks_dir = "custom_tasks"',
                "",
                "[budgets]",
                "max_energy_kwh_per_task = 0.001",
            ]
        ),
        encoding="utf-8",
    )

    from triage_core import config as config_module
    from triage_core import orchestration as orchestration_module

    fresh_config = config_module.Config(root_dir=str(tmp_path))
    monkeypatch.setattr(orchestration_module, "default_config", fresh_config)

    pm = ProjectManager()
    context_planner = DummyWorker("context_planner", [
        {
            "summary": "Repo analyzed",
            "resource_usage": {"energy_kwh_estimate": 0.01, "duration_seconds": 1},
        }
    ])
    pm.registry.workers = {"context_planner": context_planner}

    result = pm.dispatch_task(
        prompt="Trigger energy escalation",
        target_files=["file.py"],
        required_roles=["context_planner"],
    )

    assert result["evaluation"]["local_result_status"] == "insufficient"
    assert result["escalation_packet"].startswith("custom_tasks")
    assert (tmp_path / result["escalation_packet"]).exists()


def test_dispatch_task_early_stopping_by_kwh():
    from triage_core.project_steward import ProjectSteward
    pm = ProjectManager()
    pm.budgets = {"max_energy_kwh_per_task": 0.005}
    pm.steward = ProjectSteward(budgets=pm.budgets)

    # We have context_planner and implementer.
    # The context_planner exceeds the budget.
    # The implementer should never be run (its work order cancelled).
    context_planner = DummyWorker("context_planner", [{
        "summary": "Analysing structural files...",
        "resource_usage": {"energy_kwh_estimate": 0.01}
    }])
    implementer = DummyWorker("implementer", [{"repaired_code": "print('ok')"}])

    pm.registry.workers = {
        "context_planner": context_planner,
        "implementer": implementer
    }

    result = pm.dispatch_task(
        prompt="Test early stopping",
        target_files=["file.py"],
        required_roles=["context_planner", "implementer"]
    )

    assert result["evaluation"]["local_result_status"] == "insufficient"
    assert "Early stopping: Exceeded energy budget" in result["evaluation"]["reason"]
    assert result["evaluation"]["recommended_escalation"] == "antigravity"
    assert result["evaluation"]["early_stopped"] is True
    assert "Exceeded energy budget" in result["evaluation"]["early_stop_reason"]
    assert context_planner.call_count == 1
    assert implementer.call_count == 0

    # Ensure the implementer order exists on the board but is marked as cancelled
    cancelled_orders = [o for o in pm.board.orders.values() if o.status == "cancelled"]
    assert len(cancelled_orders) == 1
    assert cancelled_orders[0].assigned_role == "implementer"


def test_dispatch_task_early_stopping_joules_fallback():
    from triage_core.project_steward import ProjectSteward
    pm = ProjectManager()
    pm.budgets = {"max_energy_kwh_per_task": 0.001}
    pm.steward = ProjectSteward(budgets=pm.budgets)

    # Let's say energy_kwh_estimate is 0, but energy_estimated is 7200 Joules (= 0.002 kWh)
    context_planner = DummyWorker("context_planner", [{
        "summary": "Analysing structural files...",
        "resource_usage": {"energy_estimated": 7200.0}
    }])
    implementer = DummyWorker("implementer", [{"repaired_code": "print('ok')"}])

    pm.registry.workers = {
        "context_planner": context_planner,
        "implementer": implementer
    }

    result = pm.dispatch_task(
        prompt="Test early stopping fallback",
        target_files=["file.py"],
        required_roles=["context_planner", "implementer"]
    )

    assert result["evaluation"]["local_result_status"] == "insufficient"
    assert "Early stopping: Exceeded energy budget" in result["evaluation"]["reason"]
    assert result["evaluation"]["recommended_escalation"] == "antigravity"
    assert result["evaluation"]["early_stopped"] is True
    assert "Exceeded energy budget" in result["evaluation"]["early_stop_reason"]
    assert context_planner.call_count == 1
    assert implementer.call_count == 0
