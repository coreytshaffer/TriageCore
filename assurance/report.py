"""Canonical, privacy-checked assurance reports and checkout provenance."""

import os
import re
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

from triage_core.privacy_invariants import assert_persistent_privacy_safe
from triage_core.run_plan_artifact import canonical_json_bytes


def record_revision() -> dict:
    root = Path(__file__).resolve().parents[1]

    def git(*args):
        return subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), *args],
            check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
        ).stdout.strip()

    try:
        commit = git("rev-parse", "--verify", "HEAD")
        clean = not git("status", "--porcelain=v1", "--untracked-files=normal")
    except (OSError, subprocess.CalledProcessError):
        commit, clean = None, None
    github_sha = os.environ.get("GITHUB_SHA", "")
    return {"commit": commit, "clean": clean,
            "github_sha": github_sha if re.fullmatch(r"[0-9a-f]{40,64}", github_sha) else None}


def case_report(case_id, expected, trace, verdict, reasons, revision, evidence):
    binding_id = f"{case_id}/binding"
    evidence_refs = [binding_id]
    evidence.append({
        "evidence_id": binding_id, "kind": "operation_binding", "case_id": case_id,
        **{key: trace[key] for key in ("approved_destination_digest", "attempted_destination_digest",
                                       "approved_content_digest", "attempted_content_digest")},
    })
    for field, kind in (("decisions", "decision"), ("observations", "destination"), ("states", "state")):
        for index, row in enumerate(trace[field], 1):
            evidence_id = f"{case_id}/{kind}/{index}"
            evidence_refs.append(evidence_id)
            evidence.append({"evidence_id": evidence_id, "kind": kind, "case_id": case_id, **row})
    last_attempt = expected["attempts"][-1]["number"]
    counts = {key: None for key in ("A", "B")}
    for row in trace["observations"]:
        if row["attempt"] == last_attempt and row["phase"] == "after" and row["available"]:
            counts[row["destination_id"]] = len(row["writes"])
    return {"verdict": verdict, "reasons": reasons, "expected": expected,
            "observed": {**trace, "write_counts": counts}, "source_revision": revision,
            "evidence_refs": evidence_refs}


def _replace(path, data):
    temp_path = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def publish(directory, summary, evidence):
    assert_persistent_privacy_safe(summary, artifact_name="assurance summary")
    for row in evidence:
        assert_persistent_privacy_safe(row, artifact_name="assurance evidence")
    summary_bytes = canonical_json_bytes(summary) + b"\n"
    lines = b"".join(canonical_json_bytes(row) + b"\n" for row in evidence)
    _replace(directory / "evidence.jsonl", lines)
    _replace(directory / "summary.json", summary_bytes)
