import csv
import dataclasses
import json
import os
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from triage_core.agent_identity import (
    AgentIdentityRegistry,
    RevokedAgentError,
    UnauthorizedCapabilityError,
    UnknownAgentError,
    UnsupportedKeyAlgorithmError,
)
from triage_core.evaluation_json import EvaluationJSONDecodeError, decode_evaluation_json
from triage_core.privacy_invariants import assert_persistent_privacy_safe

if TYPE_CHECKING:
    from triage_core.task_review_service import ReviewService, ReviewState

LEDGER_SCHEMA_VERSION = "0.2.0"
ROLE_TAXONOMY_VERSION = "2026-06-worker-council-v2"
ROUTE_AUDIT_SIGN_CAPABILITY = "route_audit:sign"
VALIDATION_RESULT_SIGN_CAPABILITY = "validation_result:sign"
ROUTE_DECISION_SIGN_CAPABILITY = "route_decision:sign"
LEGACY_REVIEW_HISTORY_LIMIT = 20


def _unpaired_review() -> "ReviewState":
    from triage_core.task_review_service import ReviewState

    return ReviewState(status="unpaired")


@dataclass(frozen=True)
class LegacyReviewObservation:
    event_id: str
    timestamp: str
    event_type: str
    decision: Optional[str]
    accepted: Optional[bool]
    reported_outcome: Optional[str] = None


@dataclass
class TaskRecord:
    task_id: str
    schema_version: Optional[str] = None
    role_taxonomy_version: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""
    title: str = ""
    description: str = ""
    target_files: List[str] = field(default_factory=list)
    runner: Optional[str] = None
    status: str = "pending"
    study_id: Optional[str] = None
    run_id: Optional[str] = None
    permission_profile: Optional[str] = None
    risk_level: Optional[str] = None
    energy_kwh_estimate: float = 0.0
    emissions_gco2e_estimate: float = 0.0
    grid_intensity_gco2e_per_kwh: float = 0.0
    grid_intensity_source: str = "static_config"
    wasted_tokens: int = 0
    early_stopped: bool = False
    early_stop_reason: str = ""
    firewall_triggered: bool = False
    firewall_reason: str = ""
    credit_allowance_total: int = 0
    credit_allowance_used: int = 0
    credit_allowance_remaining: int = 0
    credit_allowance_exhausted: bool = False

    # Benchmark / model evaluation fields (Codex)
    backend_name: Optional[str] = None
    model: Optional[str] = None
    backend: Optional[str] = None          # alias used by worker_registry
    backend_uri: Optional[str] = None
    execution_node: str = "localhost"
    benchmark_task_id: Optional[str] = None
    benchmark_category: Optional[str] = None
    expected_status: Optional[str] = None
    observed_status: Optional[str] = None
    timeout_seconds: Optional[float] = None
    elapsed_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    tokens_per_second: float = 0.0
    validator_passed: Optional[bool] = None
    handoff_reason: Optional[str] = None
    human_review_required: bool = False
    accepted: Optional[bool] = None
    artifact_paths: List[str] = field(default_factory=list)
    artifact_status: Optional[str] = None
    task_outcome: Optional[str] = None
    review_decision: Optional[str] = None
    selected_route: Optional[str] = None
    route_reason: Optional[str] = None
    route_source: Optional[str] = None
    fallback_depth: Optional[int] = None
    selected_backend: Optional[str] = None
    worker_result_status: Optional[str] = None
    failure_type: Optional[str] = None
    failure_stage: Optional[str] = None
    backend_failure: Optional[bool] = None
    validation_status: Optional[str] = None
    validator_name: Optional[str] = None
    validator_version: Optional[str] = None
    validator_scope: Optional[str] = None
    checked_artifacts: List[str] = field(default_factory=list)
    checked_files: List[str] = field(default_factory=list)
    reviewer_notes: Optional[str] = None
    correction_summary: Optional[str] = None
    affected_files: List[str] = field(default_factory=list)
    remaining_risk: Optional[str] = None

    # Token balance experiment / extended sustainability fields (Antigravity)
    experiment_id: Optional[str] = None
    prompt_strategy: Optional[str] = None
    context_strategy: Optional[str] = None
    estimated_input_tokens: int = 0
    estimated_output_tokens: int = 0
    water_liters_estimate: float = 0.0
    embodied_gco2e_allocated: float = 0.0
    storage_written_mb: float = 0.0
    human_review_minutes: Optional[float] = None
    review_workload: str = ""
    supervisor_tool: str = ""
    supervisor_model: str = ""
    supervisor_profile: str = ""
    supervisor_decision: str = ""
    supervisor_notes: str = ""
    supervisor_artifact_path: str = ""
    supervisor_input_tokens_est: int = 0
    supervisor_output_tokens_est: int = 0
    supervisor_token_source: str = ""
    completed_at: str = ""
    retry_count: int = 0
    hardware_profile: Optional[str] = None
    duration_seconds: float = 0.0
    context_pack_path: str = ""
    context_strategy: str = ""
    context_estimated_tokens: int = 0
    context_budget_tokens: int = 0
    context_budget_status: str = ""
    context_required_items: int = 0
    context_helpful_items: int = 0
    context_optional_items: int = 0
    context_excluded_items: int = 0
    review: "ReviewState" = field(default_factory=_unpaired_review)
    legacy_review_observation_count: int = 0
    legacy_review_history: List[LegacyReviewObservation] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize task state for lightweight UI/API responses."""
        return dataclasses.asdict(self)


@dataclass
class TaskContext:
    record: TaskRecord
    events: List[Dict[str, Any]] = field(default_factory=list)
    artifact_paths: List[str] = field(default_factory=list)
    latest_artifact_text: Optional[str] = None
    telemetry_summary: Dict[str, Any] = field(default_factory=dict)
    review_summary: Dict[str, Any] = field(default_factory=dict)
    artifact_preview_diagnostic: Optional[str] = None


def _resolved_artifact_path(path: str) -> str:
    # Non-strict resolution also matches alternate spellings of a missing pack.
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return path


def _is_context_pack_reference(path: str, recorded_paths: set[str], fd: Optional[int] = None) -> bool:
    if path in recorded_paths:
        return True
    if not recorded_paths:
        return False
    resolved = _resolved_artifact_path(path)
    if any(_resolved_artifact_path(recorded) == resolved for recorded in recorded_paths):
        return True

    # Hard links have different names. Use the open handle's identity when available.
    try:
        selected = os.fstat(fd) if fd is not None else os.stat(path)
    except FileNotFoundError:
        if os.name == "nt" and fd is None:
            from triage_core.windows_path_case import matches_missing_name

            return matches_missing_name(resolved, (_resolved_artifact_path(p) for p in recorded_paths))
        return False
    except (OSError, ValueError):
        return False
    for recorded in recorded_paths:
        try:
            if os.path.samestat(selected, os.stat(recorded)):
                return True
        except (OSError, ValueError):
            continue
    return False


def _read_artifact_preview(
    path: str, task_id: str, pack_paths: set[str]
) -> tuple[Optional[str], Optional[str]]:
    try:
        handle = open(path, encoding="utf-8")
    except (OSError, ValueError):
        if _is_context_pack_reference(path, pack_paths):
            return None, "Context pack unavailable."
        if not os.path.exists(path):
            return None, None
        raise
    with handle:
        if not _is_context_pack_reference(path, pack_paths, handle.fileno()):
            return handle.read(), None
        try:
            text = handle.read()
        except UnicodeDecodeError:
            return None, "Context pack is not valid UTF-8."
        except OSError:
            return None, "Context pack unavailable."
    try:
        pack = decode_evaluation_json(text)
    except EvaluationJSONDecodeError:
        return None, "Context pack contains invalid JSON."
    if not isinstance(pack, dict) or pack.get("task_id") != task_id:
        return None, "Context pack task ID is missing or does not match the ledger."
    return text, None


@dataclass
class LedgerSignatureVerificationFinding:
    status: str
    event_type: str
    task_id: str
    agent_id: str = ""
    failure_reason: str = ""


@dataclass
class LedgerSignatureVerificationSummary:
    valid_signed: int = 0
    invalid_signed: int = 0
    unsigned: int = 0
    malformed: int = 0
    skipped_non_target: int = 0
    findings: List[LedgerSignatureVerificationFinding] = field(default_factory=list)

    def should_fail(self, *, strict: bool) -> bool:
        return (
            self.invalid_signed > 0
            or self.malformed > 0
            or (strict and self.unsigned > 0)
        )


class TaskLedger:
    def __init__(
        self,
        ledger_dir: str = ".triagecore",
        *,
        review_service: Optional["ReviewService"] = None,
    ):
        self.ledger_dir = ledger_dir
        self.ledger_path = os.path.join(self.ledger_dir, "ledger.jsonl")
        self._review_service = review_service
        try:
            os.makedirs(self.ledger_dir, exist_ok=True)
        except PermissionError as e:
            raise RuntimeError(
                f"Permission denied creating ledger directory at '{os.path.abspath(self.ledger_dir)}'. "
                "Ensure you are running TriageCore from within your project workspace, "
                "not a system directory."
            ) from e

    @property
    def review_service(self) -> "ReviewService":
        if self._review_service is None:
            from triage_core.task_review_service import get_review_service

            self._review_service = get_review_service(self.ledger_dir)
        return self._review_service

    def _project_review(self, record: TaskRecord, *, include_history: bool = False) -> None:
        record.review = self.review_service.project(record.task_id, include_history=include_history)
        record.accepted = record.review.binary_label
        record.review_decision = record.review.decision if record.review.status == "verified" else None

    def append_event(self, task_id: str, event_type: str, payload: Dict[str, Any]):
        assert_persistent_privacy_safe(
            payload,
            artifact_name=f"TaskLedger payload for event_type={event_type}",
        )
        event = self._build_event(task_id, event_type, payload)
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")

    def append_signed_route_audit_event(
        self,
        task_id: str,
        payload: Dict[str, Any],
        *,
        signing_registry: AgentIdentityRegistry,
        signing_agent_id: str,
        signature_algorithm: str = "ed25519",
    ) -> Dict[str, Any]:
        assert_persistent_privacy_safe(
            payload,
            artifact_name="TaskLedger payload for event_type=route_audit",
        )
        event = self._build_event(task_id, "route_audit", payload)
        event["signature_metadata"] = signing_registry.sign_payload(
            signing_agent_id,
            ROUTE_AUDIT_SIGN_CAPABILITY,
            route_audit_signature_payload(event),
            signature_algorithm=signature_algorithm,
        )
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
        return event

    def append_signed_validation_result_event(
        self,
        task_id: str,
        payload: Dict[str, Any],
        *,
        signing_registry: AgentIdentityRegistry,
        signing_agent_id: str,
        signature_algorithm: str = "ed25519",
    ) -> Dict[str, Any]:
        assert_persistent_privacy_safe(
            payload,
            artifact_name="TaskLedger payload for event_type=validation_result",
        )
        event = self._build_event(task_id, "validation_result", payload)
        event["signature_metadata"] = signing_registry.sign_payload(
            signing_agent_id,
            VALIDATION_RESULT_SIGN_CAPABILITY,
            validation_result_signature_payload(event),
            signature_algorithm=signature_algorithm,
        )
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
        return event


    def append_signed_route_decision_event(
        self,
        task_id: str,
        payload: Dict[str, Any],
        *,
        signing_registry: AgentIdentityRegistry,
        signing_agent_id: str,
        signature_algorithm: str = "ed25519",
    ) -> Dict[str, Any]:
        assert_persistent_privacy_safe(
            payload,
            artifact_name="TaskLedger payload for event_type=route_decision",
        )
        event = self._build_event(task_id, "route_decision", payload)
        event["signature_metadata"] = signing_registry.sign_payload(
            signing_agent_id,
            ROUTE_DECISION_SIGN_CAPABILITY,
            route_decision_signature_payload(event),
            signature_algorithm=signature_algorithm,
        )
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
        return event

    def _build_event(
        self,
        task_id: str,
        event_type: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        return {
            "event_id": str(uuid.uuid4()),
            "task_id": task_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "schema_version": LEDGER_SCHEMA_VERSION,
            "role_taxonomy_version": ROLE_TAXONOMY_VERSION,
            "event_type": event_type,
            "payload": payload,
        }

    def get_task(self, task_id: str, *, include_history: bool = True) -> Optional[TaskRecord]:
        if not os.path.exists(self.ledger_path):
            return None

        record = TaskRecord(task_id=task_id)
        found = False

        with open(self.ledger_path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if event.get("task_id") != task_id:
                    continue

                found = True
                self._apply_event(record, event, include_history=include_history)

        if not found:
            return None
        self._project_review(record, include_history=include_history)
        return record

    def get_all_tasks(self) -> List[TaskRecord]:
        if not os.path.exists(self.ledger_path) or os.path.getsize(self.ledger_path) == 0:
            return []

        tasks_map: Dict[str, TaskRecord] = {}
        with open(self.ledger_path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                task_id = event.get("task_id")
                if not task_id:
                    continue
                if task_id not in tasks_map:
                    tasks_map[task_id] = TaskRecord(task_id=task_id)

                self._apply_event(tasks_map[task_id], event)

        for record in tasks_map.values():
            self._project_review(record)
        return sorted(list(tasks_map.values()), key=lambda x: x.created_at, reverse=True)

    def get_events(self, task_id: str) -> List[Dict[str, Any]]:
        """Retrieve all raw events for a specific task."""
        if not os.path.exists(self.ledger_path):
            return []

        events = []
        with open(self.ledger_path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    if event.get("task_id") == task_id:
                        events.append(event)
                except json.JSONDecodeError:
                    continue
        return events

    def get_task_context(self, task_id: str) -> Optional[TaskContext]:
        """Hydrate a full TaskContext object for the UI."""
        record = self.get_task(task_id)
        if not record:
            return None

        events = self.get_events(task_id)
        
        artifact_paths = list(record.artifact_paths)
        latest_text = None
        preview_diagnostic = None
        if artifact_paths:
            pack_paths = set()
            for event in events:
                if event.get("event_type") != "context_budgeted":
                    continue
                payload = event.get("payload", {})
                for key in ("context_pack_path", "artifact_path"):
                    recorded = payload.get(key)
                    if isinstance(recorded, str) and recorded:
                        pack_paths.add(recorded)
            latest_text, preview_diagnostic = _read_artifact_preview(
                artifact_paths[-1], task_id, pack_paths
            )

        total_tok = record.total_tokens or ((record.estimated_input_tokens or 0) + (record.estimated_output_tokens or 0))
        telemetry_summary = {
            "duration_seconds": record.duration_seconds,
            "energy_kwh": record.energy_kwh_estimate,
            "emissions_gco2e": record.emissions_gco2e_estimate,
            "water_liters": record.water_liters_estimate,
            "embodied_gco2e": record.embodied_gco2e_allocated,
            "total_tokens": total_tok,
            "early_stopped": record.early_stopped,
            "early_stop_reason": record.early_stop_reason,
            "firewall_triggered": record.firewall_triggered,
            "firewall_reason": record.firewall_reason,
            "credit_allowance_total": record.credit_allowance_total,
            "credit_allowance_used": record.credit_allowance_used,
            "credit_allowance_remaining": record.credit_allowance_remaining,
            "credit_allowance_exhausted": record.credit_allowance_exhausted,
            "context_estimated_tokens": record.context_estimated_tokens,
            "context_budget_tokens": record.context_budget_tokens,
            "context_budget_status": record.context_budget_status,
        }

        review_summary = {
            "status": record.review.status,
            "task_status": record.status,
            "decision": record.review_decision,
            "reason": record.review.reason,
            "accepted": record.accepted,
            "human_review_required": record.human_review_required,
            "supervisor_tool": record.supervisor_tool,
            "supervisor_decision": record.supervisor_decision
        }

        return TaskContext(
            record=record,
            events=events,
            artifact_paths=artifact_paths,
            latest_artifact_text=latest_text,
            artifact_preview_diagnostic=preview_diagnostic,
            telemetry_summary=telemetry_summary,
            review_summary=review_summary
        )

    def get_recent_tasks(self, limit: int = 25) -> List[TaskRecord]:
        """Efficiently get the most recent tasks for list rendering."""
        return self.get_all_tasks()[:limit]

    def search_tasks(self, query: str) -> List[TaskRecord]:
        """Simple substring search across title, description, and task_id."""
        query = query.lower()
        results = []
        for task in self.get_all_tasks():
            if (query in task.task_id.lower() or 
                (task.title and query in task.title.lower()) or 
                (task.description and query in task.description.lower())):
                results.append(task)
        return results

    def _apply_event(
        self, record: TaskRecord, event: Dict[str, Any], *, include_history: bool = False
    ) -> None:
        """Single reducer used by both get_task and get_all_tasks."""
        etype = event.get("event_type")
        payload = event.get("payload", {})
        event_timestamp = event.get("timestamp", "")
        if event_timestamp:
            record.updated_at = event_timestamp

        if "schema_version" in event:
            record.schema_version = event["schema_version"]
        if "role_taxonomy_version" in event:
            record.role_taxonomy_version = event["role_taxonomy_version"]

        if etype in ("review_completed", "outcome_revised"):
            record.legacy_review_observation_count += 1
            if include_history:
                if not isinstance(payload, dict):
                    payload = {}
                accepted = payload.get("accepted")
                accepted = accepted if isinstance(accepted, bool) else None
                decision = payload.get("review_decision")
                if decision not in ("accepted", "accepted_with_minor_edits", "rejected", "needs_revision"):
                    decision = None if accepted is None else ("accepted" if accepted else "rejected")
                reported_outcome = payload.get(
                    "revised_outcome" if etype == "outcome_revised" else "task_outcome"
                )
                record.legacy_review_history.append(LegacyReviewObservation(
                    event_id=event.get("event_id", ""),
                    timestamp=event_timestamp,
                    event_type=etype,
                    decision=decision,
                    accepted=accepted,
                    reported_outcome=(
                        reported_outcome if reported_outcome in ("resolved", "unresolved") else None
                    ),
                ))
                if len(record.legacy_review_history) > LEGACY_REVIEW_HISTORY_LIMIT:
                    del record.legacy_review_history[0]
            return

        if etype == "task_created":
            record.created_at = event_timestamp
            record.title = payload.get("title", "")
            record.description = payload.get("description", "")
            record.target_files = payload.get("target_files", [])
            if "study_id" in payload:
                record.study_id = payload["study_id"]
            if "run_id" in payload:
                record.run_id = payload["run_id"]
        elif etype == "task_classified":
            record.permission_profile = payload.get("recommended_profile")
            record.risk_level = payload.get("risk_level")
            if record.risk_level in ["medium", "high"]:
                record.human_review_required = True
        elif etype == "runner_selected":
            record.runner = payload.get("runner")
        elif etype in ["handoff_generated", "local_draft_generated", "council_completed"]:
            record.status = etype
            record.completed_at = event_timestamp
            record.artifact_status = "generated"
            if record.task_outcome != "resolved":
                record.task_outcome = "unresolved"
            if "artifact_path" in payload:
                record.artifact_paths.append(payload["artifact_path"])
            self._apply_model_evaluation(record, payload)
            self._apply_story_118_signals(record, payload)
            if "reason" in payload:
                record.handoff_reason = payload["reason"]
                record.human_review_required = True
            if "wasted_tokens" in payload:
                record.wasted_tokens = payload["wasted_tokens"]
        elif etype == "model_evaluated":
            self._apply_model_evaluation(record, payload)
            self._apply_story_118_signals(record, payload)
        elif etype == "validator_completed":
            record.validator_passed = payload.get("passed")
            if "validation_status" in payload:
                record.validation_status = payload["validation_status"]
            elif payload.get("passed") is True:
                record.validation_status = "passed"
            elif payload.get("passed") is False:
                record.validation_status = "failed"
            else:
                record.validation_status = "inconclusive"

            if "validator_name" in payload:
                record.validator_name = payload["validator_name"]
            if "validator_version" in payload:
                record.validator_version = payload["validator_version"]
            if "validator_scope" in payload:
                record.validator_scope = payload["validator_scope"]
            if "checked_artifacts" in payload:
                record.checked_artifacts = payload["checked_artifacts"]
            if "checked_files" in payload:
                record.checked_files = payload["checked_files"]

            if payload.get("passed"):
                record.artifact_status = "validated"
        elif etype == "energy_estimated":
            record.energy_kwh_estimate += payload.get("energy_kwh", 0.0)
            record.emissions_gco2e_estimate += payload.get("emissions_gco2e", 0.0)
            record.grid_intensity_gco2e_per_kwh = payload.get("grid_intensity_gco2e_per_kwh", 0.0)
            record.grid_intensity_source = payload.get("grid_intensity_source", record.grid_intensity_source)
            record.water_liters_estimate += payload.get("water_liters_estimate", 0.0)
            record.embodied_gco2e_allocated += payload.get("embodied_gco2e_allocated", 0.0)
            record.duration_seconds += payload.get("duration_seconds", 0.0)
        elif etype == "supervisor_reviewed":
            record.supervisor_tool = payload.get("supervisor_tool", "")
            record.supervisor_model = payload.get("supervisor_model", "")
            record.supervisor_profile = payload.get("supervisor_profile", "")
            record.supervisor_decision = payload.get("supervisor_decision", "")
            record.supervisor_notes = payload.get("supervisor_notes", "")
            record.supervisor_artifact_path = payload.get("supervisor_artifact_path", "")
            record.supervisor_input_tokens_est = payload.get("supervisor_input_tokens_est", 0)
            record.supervisor_output_tokens_est = payload.get("supervisor_output_tokens_est", 0)
            record.supervisor_token_source = payload.get("supervisor_token_source", "")
            if record.supervisor_artifact_path:
                record.artifact_paths.append(record.supervisor_artifact_path)
        elif etype == "context_budgeted":
            record.context_pack_path = payload.get("context_pack_path", payload.get("artifact_path", ""))
            record.context_strategy = payload.get("context_strategy", "")
            record.context_estimated_tokens = payload.get("context_estimated_tokens", 0)
            record.context_budget_tokens = payload.get("context_budget_tokens", 0)
            record.context_budget_status = payload.get("context_budget_status", "")
            record.context_required_items = payload.get("context_required_items", 0)
            record.context_helpful_items = payload.get("context_helpful_items", 0)
            record.context_optional_items = payload.get("context_optional_items", 0)
            record.context_excluded_items = payload.get("context_excluded_items", 0)
            if record.context_pack_path:
                record.artifact_paths.append(record.context_pack_path)
        elif etype == "route_decision":
            record.selected_route = payload.get("selected_route", record.selected_route)
            record.route_reason = payload.get("reason", record.route_reason)
            record.route_source = payload.get("route_source", record.route_source)
            if "fallback_depth" in payload:
                record.fallback_depth = payload["fallback_depth"]
            if "selected_backend" in payload:
                record.selected_backend = payload["selected_backend"]
            if "selected_model" in payload and not record.model:
                record.model = payload["selected_model"]
            if payload.get("human_review_required"):
                record.human_review_required = True
        elif etype == "worker_result":
            if "worker_result_status" in payload:
                record.worker_result_status = payload["worker_result_status"]
            if "failure_type" in payload:
                record.failure_type = payload["failure_type"]
            if "failure_stage" in payload:
                record.failure_stage = payload["failure_stage"]
            if "backend_failure" in payload:
                record.backend_failure = bool(payload["backend_failure"])
            if "validation_status" in payload:
                record.validation_status = payload["validation_status"]
            if "elapsed_seconds" in payload:
                record.elapsed_seconds = payload["elapsed_seconds"]
            if "input_tokens" in payload:
                record.input_tokens = payload["input_tokens"]
            if "output_tokens" in payload:
                record.output_tokens = payload["output_tokens"]
            if "total_tokens" in payload:
                record.total_tokens = payload["total_tokens"]
            if "tokens_per_second" in payload:
                record.tokens_per_second = payload["tokens_per_second"]
            if "selected_route" in payload:
                record.selected_route = payload["selected_route"]
            if "selected_backend" in payload:
                record.selected_backend = payload["selected_backend"]
            if "selected_model" in payload and payload["selected_model"]:
                record.model = payload["selected_model"]
            if "backend_uri" in payload:
                record.backend_uri = payload["backend_uri"]
            if "execution_node" in payload:
                record.execution_node = payload["execution_node"]
        elif etype == "task_blocked":
            record.status = "blocked"
            record.handoff_reason = payload.get("reason", record.handoff_reason)
            record.human_review_required = True
            self._apply_story_118_signals(record, payload)
        if "observed_status" in payload:
            record.observed_status = payload["observed_status"]
        if "timeout_seconds" in payload:
            record.timeout_seconds = payload["timeout_seconds"]
        if "elapsed_seconds" in payload:
            record.elapsed_seconds = payload["elapsed_seconds"]
        if "input_tokens" in payload:
            record.input_tokens = payload["input_tokens"]
        if "output_tokens" in payload:
            record.output_tokens = payload["output_tokens"]
        if "total_tokens" in payload:
            record.total_tokens = payload["total_tokens"]
        if "tokens_per_second" in payload:
            record.tokens_per_second = payload["tokens_per_second"]
        if "validator_passed" in payload:
            record.validator_passed = payload["validator_passed"]
        if "handoff_reason" in payload:
            record.handoff_reason = payload["handoff_reason"]
            record.human_review_required = True
        if "wasted_tokens" in payload:
            record.wasted_tokens = payload["wasted_tokens"]
        if "worker_result_status" in payload:
            record.worker_result_status = payload["worker_result_status"]
        if "failure_type" in payload:
            record.failure_type = payload["failure_type"]
        if "failure_stage" in payload:
            record.failure_stage = payload["failure_stage"]
        if "backend_failure" in payload:
            record.backend_failure = bool(payload["backend_failure"])
        if "validation_status" in payload:
            record.validation_status = payload["validation_status"]
        if "validator_name" in payload:
            record.validator_name = payload["validator_name"]
        if "validator_version" in payload:
            record.validator_version = payload["validator_version"]
        if "validator_scope" in payload:
            record.validator_scope = payload["validator_scope"]


    @staticmethod
    def _apply_model_evaluation(record: TaskRecord, payload: Dict[str, Any]) -> None:
        """Apply benchmark/model evaluation fields from a payload dict."""
        if "backend_name" in payload:
            record.backend_name = payload["backend_name"]
        if "study_id" in payload:
            record.study_id = payload["study_id"]
        if "run_id" in payload:
            record.run_id = payload["run_id"]
        if "model" in payload:
            record.model = payload["model"]
        if "backend_uri" in payload:
            record.backend_uri = payload["backend_uri"]
        if "execution_node" in payload:
            record.execution_node = payload["execution_node"]
        if "benchmark_task_id" in payload:
            record.benchmark_task_id = payload["benchmark_task_id"]
        if "benchmark_category" in payload:
            record.benchmark_category = payload["benchmark_category"]
        if "expected_status" in payload:
            record.expected_status = payload["expected_status"]

    @staticmethod
    def _apply_story_118_signals(record: TaskRecord, payload: Dict[str, Any]) -> None:
        """Hydrate integrated telemetry controls from explicit payload keys or stable reasons."""
        reason = (
            payload.get("early_stop_reason")
            or payload.get("firewall_reason")
            or payload.get("handoff_reason")
            or payload.get("reason")
            or ""
        )
        reason_lower = reason.lower()

        if payload.get("early_stopped") or reason_lower.startswith("early stopping:"):
            record.early_stopped = True
            record.early_stop_reason = payload.get("early_stop_reason") or reason

        if payload.get("firewall_triggered") or "ethical firewall:" in reason_lower:
            record.firewall_triggered = True
            record.firewall_reason = payload.get("firewall_reason") or reason

        if "credit_allowance_total" in payload:
            record.credit_allowance_total = payload["credit_allowance_total"] or 0
        if "credit_allowance_used" in payload:
            record.credit_allowance_used = payload["credit_allowance_used"] or 0
        if "credit_allowance_remaining" in payload:
            record.credit_allowance_remaining = payload["credit_allowance_remaining"] or 0
        if "credit_allowance_exhausted" in payload:
            record.credit_allowance_exhausted = bool(payload["credit_allowance_exhausted"])
        elif "token credit allowance exhausted" in reason_lower:
            record.credit_allowance_exhausted = True

    def export_csv(self, export_path: str):
        """Export all task records to a research-ready CSV."""
        tasks = self.get_all_tasks()
        if not tasks:
            return

        field_names = [
            f.name for f in dataclasses.fields(TaskRecord)
            if f.name not in ("review", "legacy_review_history")
        ] + ["review_status", "review_reason"]
        with open(export_path, "w", newline="", encoding="utf-8") as csvfile:
            writer = csv.DictWriter(csvfile, fieldnames=field_names)
            writer.writeheader()
            for task in tasks:
                row = {name: getattr(task, name) for name in field_names[:-2]}
                row["review_status"] = task.review.status
                row["review_reason"] = task.review.reason
                row["target_files"] = ";".join(row["target_files"]) if row["target_files"] else ""
                row["artifact_paths"] = ";".join(row["artifact_paths"]) if row["artifact_paths"] else ""
                writer.writerow(row)


def route_audit_signature_payload(event: Dict[str, Any]) -> Dict[str, Any]:
    if event.get("event_type") != "route_audit":
        raise ValueError("route_audit_signature_payload only supports route_audit events.")
    return ledger_event_signature_payload(event)


def validation_result_signature_payload(event: Dict[str, Any]) -> Dict[str, Any]:
    if event.get("event_type") != "validation_result":
        raise ValueError(
            "validation_result_signature_payload only supports validation_result events."
        )
    return ledger_event_signature_payload(event)


def route_decision_signature_payload(event: Dict[str, Any]) -> Dict[str, Any]:
    if event.get("event_type") != "route_decision":
        raise ValueError(
            "route_decision_signature_payload only supports route_decision events."
        )
    return ledger_event_signature_payload(event)


def ledger_event_signature_payload(event: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "event_id": event["event_id"],
        "task_id": event["task_id"],
        "timestamp": event["timestamp"],
        "schema_version": event["schema_version"],
        "role_taxonomy_version": event["role_taxonomy_version"],
        "event_type": event["event_type"],
        "payload": event["payload"],
    }


def verify_route_audit_event_signature(
    event: Dict[str, Any],
    signing_registry: AgentIdentityRegistry,
) -> bool:
    signature_metadata = event.get("signature_metadata")
    if (
        not isinstance(signature_metadata, dict)
        or signature_metadata.get("capability") != ROUTE_AUDIT_SIGN_CAPABILITY
    ):
        return False
    return signing_registry.verify_signed_payload(
        route_audit_signature_payload(event),
        signature_metadata,
    )


def verify_validation_result_event_signature(
    event: Dict[str, Any],
    signing_registry: AgentIdentityRegistry,
) -> bool:
    signature_metadata = event.get("signature_metadata")
    if (
        not isinstance(signature_metadata, dict)
        or signature_metadata.get("capability") != VALIDATION_RESULT_SIGN_CAPABILITY
    ):
        return False
    return signing_registry.verify_signed_payload(
        validation_result_signature_payload(event),
        signature_metadata,
    )


def verify_route_decision_event_signature(
    event: Dict[str, Any],
    signing_registry: AgentIdentityRegistry,
) -> bool:
    signature_metadata = event.get("signature_metadata")
    if (
        not isinstance(signature_metadata, dict)
        or signature_metadata.get("capability") != ROUTE_DECISION_SIGN_CAPABILITY
    ):
        return False
    return signing_registry.verify_signed_payload(
        route_decision_signature_payload(event),
        signature_metadata,
    )


def verify_ledger_event_signatures_in_ledger(
    ledger_path: str | Path,
    *,
    event_type: str,
) -> LedgerSignatureVerificationSummary:
    supported_event_types = {
        "route_audit": verify_route_audit_event_signature,
        "validation_result": verify_validation_result_event_signature,
        "route_decision": verify_route_decision_event_signature,
    }
    if event_type not in supported_event_types:
        raise ValueError(f"Unsupported signed ledger event type: {event_type}")

    summary = LedgerSignatureVerificationSummary()
    ledger_path = Path(ledger_path)
    registry = AgentIdentityRegistry(ledger_dir=ledger_path.parent)
    registry.load()
    verifier = supported_event_types[event_type]

    with ledger_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue

            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                summary.malformed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id="unknown",
                        failure_reason="malformed_json",
                    )
                )
                continue

            if event.get("event_type") != event_type:
                summary.skipped_non_target += 1
                continue

            signature_metadata = event.get("signature_metadata")
            if not signature_metadata:
                summary.unsigned += 1
                continue

            task_id = str(event.get("task_id", "unknown"))
            agent_id = str(signature_metadata.get("agent_id", ""))
            try:
                if verifier(event, registry):
                    summary.valid_signed += 1
                    summary.findings.append(
                        LedgerSignatureVerificationFinding(
                            status="PASS",
                            event_type=event_type,
                            task_id=task_id,
                            agent_id=agent_id,
                        )
                    )
                else:
                    summary.invalid_signed += 1
                    summary.findings.append(
                        LedgerSignatureVerificationFinding(
                            status="FAIL",
                            event_type=event_type,
                            task_id=task_id,
                            agent_id=agent_id,
                            failure_reason="signature_mismatch",
                        )
                    )
            except UnknownAgentError:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=task_id,
                        agent_id=agent_id,
                        failure_reason="unknown_agent",
                    )
                )
            except RevokedAgentError:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=task_id,
                        agent_id=agent_id,
                        failure_reason="revoked_agent",
                    )
                )
            except UnauthorizedCapabilityError:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=task_id,
                        agent_id=agent_id,
                        failure_reason="unauthorized_capability",
                    )
                )
            except UnsupportedKeyAlgorithmError:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=task_id,
                        agent_id=agent_id,
                        failure_reason="unsupported_key_algorithm",
                    )
                )
            except Exception:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=task_id,
                        agent_id=agent_id,
                        failure_reason="verification_error",
                    )
                )

    return summary


def verify_task_event_signatures(
    ledger_path: str | Path,
    task_id: str,
) -> LedgerSignatureVerificationSummary:
    """Verify signatures of the signed ledger events belonging to one task.

    Task-scoped counterpart to ``verify_ledger_event_signatures_in_ledger``:
    it reuses the same per-event verifiers and the shared finding/summary
    types, but restricts attention to events whose ``task_id`` matches the
    requested task and covers all three signed event types in a single pass.

    This helper never calls ``sys.exit``; the caller decides exit behaviour
    from the returned summary (fail-closed when ``invalid_signed`` or
    ``malformed`` is greater than zero). An unparseable ledger line cannot be
    attributed to a task, so it is counted as ``malformed`` fail-closed rather
    than silently ignored. Whole-ledger audit behaviour is left unchanged.
    """
    signed_event_verifiers = {
        "route_audit": verify_route_audit_event_signature,
        "validation_result": verify_validation_result_event_signature,
        "route_decision": verify_route_decision_event_signature,
    }

    summary = LedgerSignatureVerificationSummary()
    ledger_path = Path(ledger_path)
    registry = AgentIdentityRegistry(ledger_dir=ledger_path.parent)
    registry.load()
    target_task_id = str(task_id)

    with ledger_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue

            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                summary.malformed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type="unknown",
                        task_id="unknown",
                        failure_reason="malformed_json",
                    )
                )
                continue

            if str(event.get("task_id", "")) != target_task_id:
                continue

            event_type = event.get("event_type")
            verifier = signed_event_verifiers.get(event_type)
            if verifier is None:
                summary.skipped_non_target += 1
                continue

            signature_metadata = event.get("signature_metadata")
            if not signature_metadata:
                summary.unsigned += 1
                continue

            agent_id = ""
            if isinstance(signature_metadata, dict):
                agent_id = str(signature_metadata.get("agent_id", ""))
            try:
                if verifier(event, registry):
                    summary.valid_signed += 1
                    summary.findings.append(
                        LedgerSignatureVerificationFinding(
                            status="PASS",
                            event_type=event_type,
                            task_id=target_task_id,
                            agent_id=agent_id,
                        )
                    )
                else:
                    summary.invalid_signed += 1
                    summary.findings.append(
                        LedgerSignatureVerificationFinding(
                            status="FAIL",
                            event_type=event_type,
                            task_id=target_task_id,
                            agent_id=agent_id,
                            failure_reason="signature_mismatch",
                        )
                    )
            except UnknownAgentError:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=target_task_id,
                        agent_id=agent_id,
                        failure_reason="unknown_agent",
                    )
                )
            except RevokedAgentError:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=target_task_id,
                        agent_id=agent_id,
                        failure_reason="revoked_agent",
                    )
                )
            except UnauthorizedCapabilityError:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=target_task_id,
                        agent_id=agent_id,
                        failure_reason="unauthorized_capability",
                    )
                )
            except UnsupportedKeyAlgorithmError:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=target_task_id,
                        agent_id=agent_id,
                        failure_reason="unsupported_key_algorithm",
                    )
                )
            except Exception:
                summary.invalid_signed += 1
                summary.findings.append(
                    LedgerSignatureVerificationFinding(
                        status="FAIL",
                        event_type=event_type,
                        task_id=target_task_id,
                        agent_id=agent_id,
                        failure_reason="verification_error",
                    )
                )

    return summary


def verify_route_audit_signatures_in_ledger(
    ledger_path: str | Path,
) -> LedgerSignatureVerificationSummary:
    return verify_ledger_event_signatures_in_ledger(
        ledger_path,
        event_type="route_audit",
    )
