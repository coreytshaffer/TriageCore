import builtins
import io
import json
from pathlib import Path

import pytest

from triage_core import context_budget
from triage_core.context_budget import (
    build_context_pack,
    context_pack_event_payload,
    create_context_pack_artifact,
    estimate_tokens,
    write_context_pack,
)


def test_estimate_tokens_uses_conservative_character_ratio():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_context_pack_classifies_missing_and_existing_files(tmp_path):
    small_file = tmp_path / "small.py"
    small_file.write_text("print('hello')\n", encoding="utf-8")

    pack = build_context_pack(
        task_id="task-context",
        prompt="Repair this tiny script.",
        files=[str(small_file), str(tmp_path / "missing.py")],
        runner="local_llm",
        category="python_repair",
    )

    assert pack.budget_tokens == 2500
    assert pack.budget_status == "within_budget"
    assert [item.role for item in pack.items] == ["required", "helpful"]
    assert len(pack.excluded_items) == 1
    assert pack.excluded_items[0].exists is False


def test_create_context_pack_artifact_writes_json_payload(tmp_path):
    pack, path, payload = create_context_pack_artifact(
        task_id="abcdef123456",
        prompt="Summarize the README.",
        files=[],
        runner="codex",
        ledger_dir=str(tmp_path),
        category="log_summary",
    )

    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    assert data["task_id"] == "abcdef123456"
    assert data["estimated_tokens"] == pack.estimated_tokens
    assert payload["context_pack_path"] == path
    assert payload["context_strategy"] == "context_budget_planner_v1"


def test_context_pack_marks_prompt_as_task_prompt_facet():
    pack = build_context_pack(
        task_id="task-facets",
        prompt="Repair this script.",
        files=[],
        runner="local_llm",
    )

    assert len(pack.items) == 1
    assert pack.items[0].facet == "task_prompt"
    assert pack.items[0].included is True


def test_context_pack_marks_files_as_target_file_facet(tmp_path):
    source_file = tmp_path / "example.py"
    source_file.write_text("print('hello')\n", encoding="utf-8")

    pack = build_context_pack(
        task_id="task-files",
        prompt="Inspect the file.",
        files=[str(source_file)],
        runner="local_llm",
    )

    assert pack.items[1].facet == "target_file"
    assert pack.items[1].included is True


def test_context_pack_excludes_requested_facet():
    pack = build_context_pack(
        task_id="task-exclude",
        prompt="Do not include the prompt.",
        files=[],
        runner="local_llm",
        exclude_facets={"task_prompt"},
    )

    assert pack.items == []
    assert len(pack.excluded_items) == 1
    assert pack.excluded_items[0].facet == "task_prompt"
    assert pack.excluded_items[0].included is False
    assert "deterministic facet policy" in pack.excluded_items[0].rationale


def test_context_pack_counts_excluded_facets():
    pack = build_context_pack(
        task_id="task-count",
        prompt="Exclude the prompt.",
        files=[],
        runner="local_llm",
        exclude_facets={"task_prompt"},
    )

    payload = context_pack_event_payload(pack, "artifact.json")

    assert payload["context_excluded_items"] == 1


def test_context_pack_event_payload_has_no_raw_prompt_or_data(tmp_path):
    source_file = tmp_path / "example.py"
    source_file.write_text("print('hello')\n", encoding="utf-8")
    pack = build_context_pack(
        task_id="task-privacy",
        prompt="Sensitive prompt text.",
        files=[str(source_file)],
        runner="local_llm",
    )

    payload = context_pack_event_payload(pack, "artifact.json")
    payload_json = json.dumps(payload)

    assert "prompt" not in payload
    assert "data" not in payload
    assert "snippet" not in payload
    assert "Sensitive prompt text." not in payload_json
    assert "print('hello')" not in payload_json


def test_context_pack_preserves_existing_budget_behavior():
    pack = build_context_pack(
        task_id="task-budget",
        prompt="Repair the script.",
        files=[],
        runner="local_llm",
        category="python_repair",
    )

    assert pack.budget_tokens == 2500
    assert pack.budget_status == "within_budget"
    assert pack.estimated_tokens == estimate_tokens("Repair the script.")


def test_metadata_only_context_pack_never_opens_source_bodies(tmp_path, monkeypatch):
    filename = "synthetic-fílename.txt"
    body = "synthetic-file-body-λ"
    prompt = "synthetic-request-Δ and synthetic-benchmark-data-Ω"
    source = tmp_path / filename
    source.write_text(body, encoding="utf-8")
    missing = tmp_path / "synthetic-missing-file.txt"
    def guard_open(open_file):
        def check_source(file, *args, **kwargs):
            if isinstance(file, (str, Path)):
                assert Path(file) != source, "The budget planner opened the source file"
            return open_file(file, *args, **kwargs)

        return check_source

    monkeypatch.setattr(builtins, "open", guard_open(builtins.open))
    monkeypatch.setattr(io, "open", guard_open(io.open))
    pack, path, event = create_context_pack_artifact(
        task_id="synthetic-task",
        prompt=prompt,
        files=[str(source), str(missing)],
        runner="local_benchmark",
        category="python_repair",
        ledger_dir=str(tmp_path / "ledger"),
    )

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    serialized = json.dumps(data, ensure_ascii=False)
    for marker in (filename, body, str(source), missing.name, "synthetic-request-Δ", "synthetic-benchmark-data-Ω"):
        assert marker not in serialized
    for item in [*data["items"], *data["excluded_items"]]:
        assert "snippet" not in item
    assert [item["label"] for item in data["items"]] == ["task_prompt", "target_file"]
    assert data["excluded_items"][0]["label"] == "target_file"
    assert data["excluded_items"][0]["exists"] is False
    assert data["items"][1]["size_bytes"] == source.stat().st_size
    assert data["estimated_tokens"] == pack.estimated_tokens == (
        estimate_tokens(prompt) + context_budget.estimate_tokens_by_size(source.stat().st_size)
    )
    assert "1 context item(s) were excluded." in data["warnings"]
    assert event["context_pack_path"] == path


def test_context_pack_uses_size_for_regular_binary_files(tmp_path):
    binary = tmp_path / "fixture.bin"
    binary.write_bytes(b"\xff\xfe\x00\x81")
    oversized = tmp_path / "oversized"
    oversized.write_bytes(b"x" * (context_budget.OPTIONAL_FILE_CHAR_LIMIT + 1))
    directory = tmp_path / "directory"
    directory.mkdir()

    pack = build_context_pack(
        "task-binary", "Describe the inputs",
        [str(binary), str(oversized), str(directory)], "pipeline",
    )

    assert pack.items[-1].role == "helpful"
    assert pack.items[-1].estimated_tokens == 1
    assert [item.role for item in pack.excluded_items] == ["excluded", "excluded"]
    assert pack.excluded_items[0].size_bytes == oversized.stat().st_size
    assert pack.excluded_items[1].estimated_tokens == 0


def test_context_pack_excludes_symbolic_link_entries(tmp_path):
    target = tmp_path / "regular.txt"
    target.write_text("Synthetic target", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable")

    pack = build_context_pack("task-link", "Describe the file", [str(link)], "pipeline")

    assert len(pack.items) == 1
    assert len(pack.excluded_items) == 1
    assert pack.excluded_items[0].exists is True
    assert pack.excluded_items[0].estimated_tokens == 0


@pytest.mark.parametrize("field", ["label", "rationale", "warning", "category"])
def test_context_pack_rejects_free_form_metadata_before_creating_output(tmp_path, field):
    marker = "unbounded synthetic diagnostic text"
    pack = build_context_pack(
        "task-direct", "Synthetic prompt", [], "pipeline", exclude_facets={"task_prompt"}
    )
    if field == "warning":
        pack.warnings.append(marker)
    elif field == "category":
        pack.category = marker
    else:
        setattr(pack.excluded_items[0], field, marker)
    ledger = tmp_path / "ledger"

    with pytest.raises(ValueError, match="context_pack_") as error:
        write_context_pack(pack, ledger_dir=str(ledger))

    assert marker not in str(error.value)
    assert not ledger.exists()


def test_context_pack_checks_the_final_projection_with_the_persistent_invariant(tmp_path):
    from triage_core.privacy_invariants import PersistentPrivacyInvariantError

    marker = "999-00-0000"
    pack = build_context_pack(marker, "Synthetic prompt", [], "pipeline")
    ledger = tmp_path / "ledger"

    with pytest.raises(PersistentPrivacyInvariantError) as error:
        write_context_pack(pack, ledger_dir=str(ledger))

    assert marker not in str(error.value)
    assert not ledger.exists()


def test_context_pack_keeps_filename_safe_unicode_task_linkage(tmp_path):
    task_id = "Tâche 01 followup"
    pack = build_context_pack(task_id, "Synthetic prompt", [], "pipeline")

    path = Path(write_context_pack(pack, ledger_dir=str(tmp_path)))

    assert path.name == f"context_pack_{task_id[:8]}.json"
    assert json.loads(path.read_text(encoding="utf-8"))["task_id"] == task_id


def test_context_pack_refuses_path_delimiters_in_task_id(tmp_path):
    pack = build_context_pack("task/fixture", "Synthetic prompt", [], "pipeline")
    ledger = tmp_path / "ledger"

    with pytest.raises(ValueError, match="context_pack_invalid_metadata"):
        write_context_pack(pack, ledger_dir=str(ledger))

    assert not ledger.exists()


@pytest.mark.parametrize("previous", [False, True])
def test_failing_context_pack_publication_preserves_previous_and_cleans_staging(
    tmp_path, monkeypatch, previous
):
    pack = build_context_pack("task-write", "Synthetic request", [], "pipeline")
    output_dir = tmp_path / "context_packs"
    target = output_dir / "context_pack_task-wri.json"
    previous_bytes = b'{"legacy_fixture": true}\n'
    if previous:
        output_dir.mkdir()
        target.write_bytes(previous_bytes)
    marker = "synthetic internal write diagnostic"

    def refuse_replace(temporary, destination):
        assert Path(temporary).parent == output_dir
        assert Path(destination) == target
        assert Path(temporary).is_file()
        raise OSError(marker)

    monkeypatch.setattr(context_budget.os, "replace", refuse_replace)
    with pytest.raises(OSError, match="context_pack_write_failed") as error:
        write_context_pack(pack, ledger_dir=str(tmp_path))

    assert marker not in str(error.value)
    if previous:
        assert target.read_bytes() == previous_bytes
    assert set(output_dir.iterdir()) == ({target} if previous else set())


def test_context_pack_replaces_previous_sidecar_for_the_same_task(tmp_path):
    first = build_context_pack("task-write", "Synthetic first request", [], "pipeline")
    second = build_context_pack("task-write", "Synthetic longer replacement request", [], "pipeline")
    path = Path(write_context_pack(first, ledger_dir=str(tmp_path)))
    assert Path(write_context_pack(second, ledger_dir=str(tmp_path))) == path
    assert json.loads(path.read_text(encoding="utf-8"))["estimated_tokens"] == second.estimated_tokens
    assert list(path.parent.iterdir()) == [path]
