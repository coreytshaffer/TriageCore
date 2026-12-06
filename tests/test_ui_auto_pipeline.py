import json
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from triage_core import sustainability
from triage_core.backends import create_legacy_local_backend
from triage_core.task_ledger import TaskLedger
from triage_core.ui import app


class InlineThread:
    def __init__(self, *, target, daemon):
        self.target = target

    def start(self):
        self.target()


def test_inspector_shows_recorded_path_and_diagnostic_for_unreadable_pack(tmp_path, monkeypatch):
    ledger = TaskLedger(ledger_dir=str(tmp_path))
    # A directory cannot be opened as a sidecar on Windows or POSIX.
    path = str(tmp_path)
    ledger.append_event("inspect", "context_budgeted", {"context_pack_path": path})
    ctx = ledger.get_task_context("inspect")
    widgets = Mock()
    monkeypatch.setattr(app, "ctk", widgets, raising=False)
    monkeypatch.setattr(app, "_SectionLabel", Mock(), raising=False)
    app.TriageDeskApp._render_inspector_artifacts(Mock(), ctx)

    labels = [call.kwargs["text"] for call in widgets.CTkLabel.call_args_list]
    assert labels == [path, "Context pack unavailable."]
    widgets.CTkTextbox.assert_not_called()


@pytest.mark.parametrize("runner", ["local", "pipeline"])
def test_triagedesk_draft_refuses_a_backend_without_a_guard(monkeypatch, runner):
    monkeypatch.setattr(app, "threading", SimpleNamespace(Thread=InlineThread))
    monkeypatch.setattr(sustainability, "PowerSampler", Mock())
    backend = Mock(name="synthetic backend")
    backend.generate.side_effect = RuntimeError("Synthetic test tripwire")
    ui = Mock(active_backend=backend)

    getattr(app.TriageDeskApp, f"_dispatch_{runner}")(
        ui, "synthetic-id", "Synthetic draft", [], SimpleNamespace(risk_level="low")
    )

    backend.generate.assert_not_called()
    ui.ledger.append_event.assert_not_called()
    assert "verified local engine" in ui.status_label.configure.call_args.kwargs["text"]


@pytest.mark.parametrize("runner", ["local", "pipeline"])
def test_triagedesk_draft_refuses_a_changed_bound_endpoint(monkeypatch, runner):
    from triage_core.ui.local_runtime import capture_local_model

    backend = create_legacy_local_backend("ollama", "fixture", "http://127.0.0.1:11434")
    assert capture_local_model(backend) is not None
    backend.base_url = "http://127.0.0.1:11435"
    adapter = Mock(side_effect=AssertionError("Unexpected adapter send"))
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", adapter)
    ui = Mock(active_backend=backend)

    getattr(app.TriageDeskApp, f"_dispatch_{runner}")(
        ui, "synthetic-id", "Synthetic draft", [], SimpleNamespace(risk_level="low")
    )

    adapter.assert_not_called()
    assert not backend.transport.sends
    assert backend.transport.refusal == "destination_binding_mismatch"
    ui.ledger.append_event.assert_not_called()


@pytest.mark.parametrize(
    ("runner", "prompt", "risk", "raw", "metrics_model"),
    [
        ("pipeline", "Read the draft notes", "low", {"model": "served-model"}, "served-model"),
        ("pipeline", "Review deployment notes", "medium", {}, "configured-model"),
        ("local", "Read the draft notes", "low", {"model": "served-model"}, "served-model"),
    ],
    ids=["pipeline-low-risk", "pipeline-medium-risk", "local-draft"],
)
def test_triagedesk_records_draft_and_reaches_next_step(
    tmp_path, monkeypatch, runner, prompt, risk, raw, metrics_model
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app.default_config, "get_ledger_dir", lambda: "ledger")
    monkeypatch.setattr(app.PowerMonitor, "get_status", lambda: {"has_battery": False})
    monkeypatch.setattr(sustainability, "PowerSampler", Mock())
    monkeypatch.setattr(sustainability, "integrate_energy_kwh", lambda *_: (0.001, 300.0, "fixture"))
    monkeypatch.setattr(
        app.SustainabilityEstimator,
        "estimate",
        lambda **_: {
            "emissions_gco2e": 0.0,
            "water_liters_estimate": 0.0,
            "embodied_gco2e_allocated": 0.0,
        },
    )

    ui = Mock()
    ui.ledger = TaskLedger(ledger_dir="ledger")
    ui.prompt_box.get.return_value = prompt
    attachment = Path("synthetic-attachment.txt")
    attachment_body = "Synthetic desktop attachment excerpt"
    attachment.write_text(attachment_body, encoding="utf-8")
    ui.files_entry.get.return_value = str(attachment)
    ui.review_timers = {}
    ui._context_runner_label = app.TriageDeskApp._context_runner_label
    ui._model_label = MethodType(app.TriageDeskApp._model_label, ui)
    ui._backend_label = MethodType(app.TriageDeskApp._backend_label, ui)
    ui._runtime_trace = MethodType(app.TriageDeskApp._runtime_trace, ui)
    ui._worker_pool_label.return_value = "fixture"
    dispatch_name = f"_dispatch_{runner}"
    setattr(ui, dispatch_name, MethodType(getattr(app.TriageDeskApp, dispatch_name), ui))
    original_backend = create_legacy_local_backend(
        "ollama", "configured-model", "http://127.0.0.1:11434"
    )
    ui.active_backend = original_backend
    replacement = Mock()
    calls = []

    def send(adapter, request, **settings):
        calls.append(request)
        if settings["stream"]:
            body = {
                "message": {"content": "Example draft text"}, "done": True,
                "prompt_eval_count": 9, "eval_count": 4, **raw,
            }
        else:
            body = {"message": {"content": "docs_update"}}
        response = requests.Response()
        response.status_code = 200
        response._content = (json.dumps(body) + "\n").encode()
        response._content_consumed = True
        return response

    class RuntimeChangingThread(InlineThread):
        def start(self):
            ui.active_backend = replacement
            super().start()

    monkeypatch.setattr(app, "threading", SimpleNamespace(Thread=RuntimeChangingThread))
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    app.TriageDeskApp._handle_task(ui, runner)

    assert [(r.method, r.path_url) for r in calls] == [("POST", "/api/chat")] * 2
    assert [r.method for r in original_backend.transport.sends] == ["POST", "POST"]
    draft_prompt = json.loads(calls[1].body)["messages"][-1]["content"]
    assert prompt in draft_prompt
    assert attachment.name in draft_prompt
    replacement.generate.assert_not_called()
    status = ui.status_label.configure.call_args.kwargs["text"]
    if runner == "local":
        expected_status = "✓ Draft in"
    else:
        expected_status = (
            "✓ Pipeline completed" if risk == "low" else "Local draft ready. Task risk"
        )
    assert status.startswith(expected_status)
    ui._show_result_metrics.assert_called_once()
    assert ui._show_result_metrics.call_args.args[:4] == (metrics_model, "ollama", 9, 4)
    getattr(ui, f"btn_{runner}").configure.assert_called_with(state="normal")

    ledger_text = Path(ui.ledger.ledger_path).read_text(encoding="utf-8")
    events = [json.loads(line) for line in ledger_text.splitlines()]
    assert [event["event_type"] for event in events] == [
        "task_created",
        "task_classified",
        "context_budgeted",
        "runner_selected",
        "local_draft_generated",
        "energy_estimated",
    ]
    task_id = events[0]["task_id"]
    assert all(event["task_id"] == task_id for event in events)
    assert events[1]["payload"]["risk_level"] == risk
    payload = events[2]["payload"]
    assert payload["artifact_path"] == payload["context_pack_path"]
    context_path = Path(payload["context_pack_path"])
    assert context_path.name.startswith("context_pack_v2_")
    context = context_path.read_text(encoding="utf-8")
    assert json.loads(context)["task_id"] == task_id
    assert all(marker not in context for marker in (prompt, attachment.name, attachment_body))
    assert [item["label"] for item in json.loads(context)["items"]] == ["task_prompt", "target_file"]
    assert events[3]["payload"]["runner"] == ("local_llm" if runner == "local" else "pipeline")
    draft = events[4]["payload"]
    assert draft["status"] == "success"
    assert draft["backend"] == "ollama"
    if runner == "local":
        assert draft["model"] == metrics_model
        assert draft["requested_model"] == "configured-model"
    else:
        assert draft["model"] == "configured-model"
        assert draft["validator_passed"] is (risk == "low")
    assert (draft["input_tokens"], draft["output_tokens"]) == (9, 4)
    assert events[5]["payload"]["energy_kwh"] == draft["energy_kwh"] == 0.001

    handoffs = [call.args[1] for call in ui.after.call_args_list if call.args[0] == 1000]
    ui._dispatch_council.assert_not_called()
    assert handoffs == []
    if risk == "medium":
        assert "choose Worker Council" in status
        assert any("Example draft text" in call.args for call in ui.after.call_args_list)
