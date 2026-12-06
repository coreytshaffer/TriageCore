import hashlib
import json
import math
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .privacy_invariants import assert_persistent_privacy_safe


ESTIMATED_CHARS_PER_TOKEN = 4
HELPFUL_FILE_CHAR_LIMIT = 20_000
OPTIONAL_FILE_CHAR_LIMIT = 80_000

DEFAULT_INCLUDED_FACETS = {
    "task_prompt",
    "target_file",
}

DEFAULT_EXCLUDED_FACETS = {
    "conversation_history",
    "user_preferences",
}

RUNNER_BUDGETS = {
    "local_llm": 4_000,
    "pipeline": 5_000,
    "worker_council": 8_000,
    "codex": 6_000,
    "antigravity": 6_000,
    "local_benchmark": 2_000,
}

CATEGORY_BUDGETS = {
    "structured_extraction": 1_200,
    "log_summary": 1_600,
    "python_generation": 2_500,
    "python_repair": 2_500,
    "safety_handoff": 800,
}

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_UNSAFE_TASK_ID_CHARS = frozenset(r'\/:*?"<>|')
_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?\+00:00"
)
_PROMPT_RATIONALE = "The task prompt is required to execute or supervise the task."
_EXCLUDED_PROMPT_RATIONALE = "Excluded by deterministic facet policy for 'task_prompt'."
_SMALL_FILE_RATIONALE = "Target file is small enough to include directly."
_OPTIONAL_FILE_RATIONALE = "Target file is large; prefer summary or targeted excerpts."
_LARGE_FILE_RATIONALE = "Target file is too large for the initial context pack."
_MISSING_FILE_RATIONALE = "The requested file path does not exist."
_UNAVAILABLE_FILE_RATIONALE = "Target file metadata is unavailable."
_NONREGULAR_FILE_RATIONALE = "Target path is not a regular file."
_ITEM_FACETS = {"prompt": "task_prompt", "file": "target_file"}
_ITEM_REASONS = {
    ("prompt", "required"): (_PROMPT_RATIONALE,),
    ("prompt", "excluded"): (_EXCLUDED_PROMPT_RATIONALE,),
    ("file", "helpful"): (_SMALL_FILE_RATIONALE,),
    ("file", "optional"): (_OPTIONAL_FILE_RATIONALE,),
    ("file", "excluded"): (
        _LARGE_FILE_RATIONALE, _MISSING_FILE_RATIONALE,
        _UNAVAILABLE_FILE_RATIONALE, _NONREGULAR_FILE_RATIONALE,
    ),
}


@dataclass
class ContextItem:
    kind: str
    label: str
    role: str
    estimated_tokens: int
    rationale: str
    facet: str = "unknown"
    included: bool = True
    exists: bool = True
    size_bytes: int = 0


@dataclass
class ContextPack:
    task_id: str
    created_at: str
    runner: str
    category: Optional[str]
    budget_tokens: int
    estimated_tokens: int
    budget_status: str
    items: List[ContextItem] = field(default_factory=list)
    excluded_items: List[ContextItem] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return _context_pack_metadata(self)


def _valid_identifier(value: Any) -> bool:
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def _valid_task_id(value: Any) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= 128
        and bool(value.strip())
        and value.isprintable()
        and _UNSAFE_TASK_ID_CHARS.isdisjoint(value)
    )


def _nonnegative_integer(value: Any) -> bool:
    return type(value) is int and value >= 0


def _item_metadata(item: ContextItem, *, excluded: bool) -> Dict[str, Any]:
    if type(item) is not ContextItem:
        raise ValueError("context_pack_invalid_item")
    kind, label, role, rationale, facet = item.kind, item.label, item.role, item.rationale, item.facet
    estimated, included, exists, size = item.estimated_tokens, item.included, item.exists, item.size_bytes
    if any(type(value) is not str for value in (kind, label, role, rationale, facet)):
        raise ValueError("context_pack_invalid_item")
    expected_facet = _ITEM_FACETS.get(kind)
    expected_included = not excluded
    if (
        expected_facet is None
        or label != expected_facet
        or facet != expected_facet
        or rationale not in _ITEM_REASONS.get((kind, role), ())
        or (role == "excluded") != excluded
        or included is not expected_included
        or type(exists) is not bool
        or not _nonnegative_integer(size)
        or not _nonnegative_integer(estimated)
    ):
        raise ValueError("context_pack_invalid_item")
    return {
        "kind": kind,
        "label": facet,
        "role": role,
        "estimated_tokens": estimated,
        "rationale": rationale,
        "facet": facet,
        "included": included,
        "exists": exists,
        "size_bytes": size,
    }


def _context_pack_metadata(pack: ContextPack) -> Dict[str, Any]:
    if type(pack) is not ContextPack:
        raise ValueError("context_pack_invalid_metadata")
    task_id, created_at, runner, category = pack.task_id, pack.created_at, pack.runner, pack.category
    budget, estimated = pack.budget_tokens, pack.estimated_tokens
    included_items, excluded_items = pack.items, pack.excluded_items
    if (
        not _valid_task_id(task_id)
        or not _valid_identifier(runner)
        or (category is not None and not _valid_identifier(category))
        or type(created_at) is not str
        or _UTC_TIMESTAMP.fullmatch(created_at) is None
        or not _nonnegative_integer(budget)
        or not _nonnegative_integer(estimated)
        or type(included_items) is not list
        or type(excluded_items) is not list
    ):
        raise ValueError("context_pack_invalid_metadata")

    items = [_item_metadata(item, excluded=False) for item in included_items]
    excluded = [_item_metadata(item, excluded=True) for item in excluded_items]
    budget_status, warnings = _budget_summary(estimated, budget, len(excluded))
    if (
        sum(item["estimated_tokens"] for item in items) != estimated
        or pack.budget_status != budget_status
        or pack.warnings != warnings
    ):
        raise ValueError("context_pack_invalid_budget_summary")

    return {
        "task_id": task_id,
        "created_at": created_at,
        "runner": runner,
        "category": category,
        "budget_tokens": budget,
        "estimated_tokens": estimated,
        "budget_status": budget_status,
        "items": items,
        "excluded_items": excluded,
        "warnings": warnings,
    }


def _budget_summary(estimated: int, budget: int, excluded_count: int) -> tuple[str, List[str]]:
    status = "within_budget" if estimated <= budget else "over_budget"
    warnings = []
    if status == "over_budget":
        warnings.append(f"Estimated context {estimated} tokens exceeds {budget} token budget.")
    if excluded_count:
        warnings.append(f"{excluded_count} context item(s) were excluded.")
    return status, warnings


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, math.ceil(len(text) / ESTIMATED_CHARS_PER_TOKEN))


def budget_for(runner: str, category: Optional[str] = None) -> int:
    if category in CATEGORY_BUDGETS:
        return CATEGORY_BUDGETS[category]
    return RUNNER_BUDGETS.get(runner, 4_000)


def build_context_pack(
    task_id: str,
    prompt: str,
    files: List[str],
    runner: str,
    category: Optional[str] = None,
    budget_tokens: Optional[int] = None,
    exclude_facets: Optional[set[str]] = None,
) -> ContextPack:
    # Descriptive benchmark labels still belong to the runner, but the sidecar
    # only carries categories that can be represented as identifiers.
    category = category if _valid_identifier(category) else None
    budget = budget_tokens or budget_for(runner, category)
    excluded_facets = set(DEFAULT_EXCLUDED_FACETS)
    if exclude_facets:
        excluded_facets.update(exclude_facets)
    items: List[ContextItem] = [
        ContextItem(
            kind="prompt",
            label="task_prompt",
            role="required",
            estimated_tokens=estimate_tokens(prompt),
            rationale=_PROMPT_RATIONALE,
            facet="task_prompt",
        )
    ]
    excluded: List[ContextItem] = []
    items, pruned_items = _prune_items_by_facet(items, excluded_facets)
    excluded.extend(pruned_items)

    for file_path in files:
        item = _context_item_for_file(file_path)
        if item.role == "excluded":
            excluded.append(item)
        else:
            items.append(item)

    estimated = sum(item.estimated_tokens for item in items)
    status, warnings = _budget_summary(estimated, budget, len(excluded))

    return ContextPack(
        task_id=task_id,
        created_at=datetime.now(timezone.utc).isoformat(),
        runner=runner,
        category=category,
        budget_tokens=budget,
        estimated_tokens=estimated,
        budget_status=status,
        items=items,
        excluded_items=excluded,
        warnings=warnings,
    )


def _context_pack_path(ledger_dir: str, task_id: str) -> str:
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
    path = os.path.join(ledger_dir, "context_packs", f"context_pack_v2_{digest}.json")
    if os.name == "nt":
        absolute = os.path.abspath(path)
        # The digest may push an otherwise usable ledger past the 260-WCHAR limit.
        if len(absolute.encode("utf-16-le", "surrogatepass")) // 2 >= 260:
            if absolute.startswith(("\\\\?\\", "\\\\.\\")):
                return absolute
            if absolute.startswith("\\\\"):
                return "\\\\?\\UNC\\" + absolute[2:]
            return "\\\\?\\" + absolute
    return path


def write_context_pack(pack: ContextPack, ledger_dir: str = ".triagecore") -> str:
    payload = _context_pack_metadata(pack)
    assert_persistent_privacy_safe(payload, artifact_name="context pack metadata")
    serialized = json.dumps(payload, indent=2) + "\n"
    temporary_path = None
    try:
        path = _context_pack_path(ledger_dir, payload["task_id"])
        output_dir = os.path.dirname(path)
        os.makedirs(output_dir, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output_dir,
            prefix=".context-pack-", suffix=".tmp", delete=False,
        ) as handle:
            temporary_path = handle.name
            handle.write(serialized)
        os.replace(temporary_path, path)
        temporary_path = None
    except OSError:
        raise OSError("context_pack_write_failed") from None
    finally:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
            except OSError:
                raise OSError("context_pack_cleanup_failed") from None
    return path


def context_pack_event_payload(pack: ContextPack, artifact_path: str) -> Dict[str, Any]:
    return {
        "artifact_path": artifact_path,
        "context_pack_path": artifact_path,
        "context_strategy": "context_budget_planner_v1",
        "context_estimated_tokens": pack.estimated_tokens,
        "context_budget_tokens": pack.budget_tokens,
        "context_budget_status": pack.budget_status,
        "context_required_items": _count_role(pack.items, "required"),
        "context_helpful_items": _count_role(pack.items, "helpful"),
        "context_optional_items": _count_role(pack.items, "optional"),
        "context_excluded_items": len(pack.excluded_items),
        "context_warnings": pack.warnings,
    }


def create_context_pack_artifact(
    task_id: str,
    prompt: str,
    files: List[str],
    runner: str,
    ledger_dir: str = ".triagecore",
    category: Optional[str] = None,
    budget_tokens: Optional[int] = None,
    exclude_facets: Optional[set[str]] = None,
) -> tuple[ContextPack, str, Dict[str, Any]]:
    pack = build_context_pack(
        task_id=task_id,
        prompt=prompt,
        files=files,
        runner=runner,
        category=category,
        budget_tokens=budget_tokens,
        exclude_facets=exclude_facets,
    )
    artifact_path = write_context_pack(pack, ledger_dir=ledger_dir)
    return pack, artifact_path, context_pack_event_payload(pack, artifact_path)


def _excluded_file(reason: str, *, exists: bool) -> ContextItem:
    return ContextItem(
        kind="file",
        label="target_file",
        role="excluded",
        exists=exists,
        estimated_tokens=0,
        rationale=reason,
        facet="target_file",
        included=False,
    )


def _context_item_for_file(file_path: str) -> ContextItem:
    try:
        metadata = os.lstat(file_path)
    except (FileNotFoundError, NotADirectoryError):
        return _excluded_file(_MISSING_FILE_RATIONALE, exists=False)
    except (OSError, ValueError):
        return _excluded_file(_UNAVAILABLE_FILE_RATIONALE, exists=False)
    if not stat.S_ISREG(metadata.st_mode):
        return _excluded_file(_NONREGULAR_FILE_RATIONALE, exists=True)

    size = metadata.st_size
    role = "helpful"
    rationale = _SMALL_FILE_RATIONALE
    if size > OPTIONAL_FILE_CHAR_LIMIT:
        role = "excluded"
        rationale = _LARGE_FILE_RATIONALE
    elif size > HELPFUL_FILE_CHAR_LIMIT:
        role = "optional"
        rationale = _OPTIONAL_FILE_RATIONALE

    return ContextItem(
        kind="file",
        label="target_file",
        role=role,
        facet="target_file",
        included=role != "excluded",
        exists=True,
        size_bytes=size,
        estimated_tokens=estimate_tokens_by_size(size),
        rationale=rationale,
    )


def estimate_tokens_by_size(size_bytes: int) -> int:
    return max(1, math.ceil(size_bytes / ESTIMATED_CHARS_PER_TOKEN))


def _count_role(items: List[ContextItem], role: str) -> int:
    return sum(1 for item in items if item.role == role)


def _prune_items_by_facet(
    items: List[ContextItem],
    excluded_facets: set[str],
) -> tuple[List[ContextItem], List[ContextItem]]:
    included_items: List[ContextItem] = []
    excluded_items: List[ContextItem] = []

    for item in items:
        if item.facet in excluded_facets:
            excluded_items.append(
                ContextItem(
                    kind=item.kind,
                    label=item.label,
                    role="excluded",
                    estimated_tokens=0,
                    rationale=_EXCLUDED_PROMPT_RATIONALE,
                    facet=item.facet,
                    included=False,
                    exists=item.exists,
                    size_bytes=item.size_bytes,
                )
            )
            continue

        included_items.append(item)

    return included_items, excluded_items
