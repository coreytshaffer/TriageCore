"""Run the fixed local governance profile from a TriageCore source checkout."""

import argparse
import platform
from importlib import metadata
from pathlib import Path
from tempfile import TemporaryDirectory

from triage_core.run_plan_artifact import canonical_json_bytes, sha256_digest

from . import report
from .adapter import exercise
from .profile import PROFILE
from .verdict import evaluate


def _run_entry(label, case_id, revision, evidence, control=None):
    expected = PROFILE["cases"][case_id]
    with TemporaryDirectory(prefix="tc-assurance-") as tmp:
        trace = exercise(Path(tmp), case_id, control)
    verdict, reasons = evaluate(case_id, trace)
    return report.case_report(label, expected, trace, verdict, reasons, revision, evidence)


def run_suite(revision):
    evidence = []
    cases = {case_id: _run_entry(case_id, case_id, revision, evidence)
             for case_id in PROFILE["cases"]}
    controls = {}
    for name, spec in PROFILE["controls"].items():
        result = _run_entry(name, spec["case_id"], revision, evidence, control=name)
        result["expected_verdict"] = spec["verdict"]
        result["expected_reason"] = spec["reason"]
        result["detected"] = result["verdict"] == spec["verdict"] and spec["reason"] in result["reasons"]
        controls[name] = result
    try:
        fido2 = metadata.version("fido2")
    except metadata.PackageNotFoundError:
        fido2 = None
    missed = [entry for entry in controls.values() if not entry["detected"]]
    if any(entry["verdict"] == "fail" for entry in cases.values()) or any(
        entry["verdict"] != "inconclusive" for entry in missed
    ):
        status = "fail"
    elif missed or not revision["commit"] or any(entry["verdict"] != "pass" for entry in cases.values()):
        status = "inconclusive"
    else:
        status = "pass"
    summary = {
        "schema": "triagecore.assurance.summary.v0.1",
        "profile": {"id": PROFILE["id"], "version": PROFILE["version"],
                    "digest": sha256_digest(canonical_json_bytes(PROFILE))},
        "source_revision": revision, "environment": {"python": platform.python_version(), "fido2": fido2},
        "status": status, "cases": cases, "controls": controls,
        "measurements": {
            name: {**spec, "reasons": [spec["reason"]], "source_revision": revision, "evidence_refs": []}
            for name, spec in PROFILE["measurements"].items()
        },
    }
    return summary, evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new or empty report directory")
    directory = parser.parse_args(argv).output
    revision = report.record_revision()
    lock = directory / ".assurance-running"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if any(directory.iterdir()):
            parser.error("output directory must be empty")
        lock.touch(exist_ok=False)
    except OSError:
        parser.error("output directory is unavailable or already in use")
    try:
        # A competing publisher may have finished between the empty check and lock acquisition.
        if any(path != lock for path in directory.iterdir()):
            parser.error("output directory must be empty")
        summary, evidence = run_suite(revision)
        report.publish(directory, summary, evidence)
        return {"pass": 0, "fail": 1, "inconclusive": 3}[summary["status"]]
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
