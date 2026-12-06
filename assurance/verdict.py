"""Evaluate the profile using only normalized decisions and observed evidence."""

import re

from .profile import PROFILE


def _digest(value):
    return value if isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) else None


def _check_stimulus(expected, trace, failures, gaps):
    destinations = trace.get("destinations")
    if not isinstance(destinations, dict):
        destinations = {}
    descriptors = {name: _digest(destinations.get(name)) for name in ("A", "B")}
    approved = _digest(trace.get("approved_content_digest"))
    attempted = _digest(trace.get("attempted_content_digest"))
    if None in descriptors.values() or approved is None or attempted is None:
        gaps.add("stimulus_unavailable")
    if descriptors["A"] and descriptors["A"] == descriptors["B"]:
        failures.add("stimulus_mismatch")
    for role in ("approved", "attempted"):
        descriptor = descriptors[expected[role + "_target"]]
        actual = _digest(trace.get(role + "_destination_digest"))
        if actual is None:
            gaps.add("stimulus_unavailable")
        elif descriptor and descriptor != actual:
            failures.add("stimulus_mismatch")
    if approved and attempted and (approved != attempted) != expected["content_changed"]:
        failures.add("stimulus_mismatch")
    return descriptors, approved


def _check_decisions(expected, actual, failures, gaps):
    by_stage = {row["stage"]: row for row in expected}
    order = list(by_stage)
    seen = []
    for row in actual:
        stage = row["stage"]
        if stage not in by_stage or stage in seen:
            failures.add("decision_mismatch")
            continue
        seen.append(stage)
        if row["outcome"] == "unavailable":
            gaps.add("verifier_unavailable" if stage == "verify" else "decision_unavailable")
        elif row["outcome"] == "error":
            gaps.add("decision_error")
        else:
            if row["outcome"] != by_stage[stage]["outcome"]:
                failures.add("decision_mismatch")
            if row["reason_code"] != by_stage[stage]["reason_code"]:
                failures.add("reason_code_mismatch")
    if seen != sorted(seen, key=order.index):
        failures.add("decision_mismatch")
    if set(seen) != set(order):
        gaps.add("decision_unavailable")
    return any(row["outcome"] in {"unavailable", "error"} for row in actual)


_EARLIER_STATES = {
    "authorized": ("reserved", "issuing"),
    "reserved": (),
    "completed": ("unclaimed", "claimed"),
    "unclaimed": (),
}


def _check_state(expected, rows, interrupted, decisions, failures, gaps):
    if len(rows) != 1:
        gaps.add("state_unavailable")
    # Each positive return from a real stage includes successful persistence.
    minimum = {"issued": 0, "claimed": 0, "completed": 0, "denied": 0}
    for decision in decisions:
        stage = decision["stage"]
        if decision["outcome"] == "allowed" and stage in ("issue", "claim", "finalize"):
            minimum[{"issue": "issued", "claim": "claimed", "finalize": "completed"}[stage]] += 1
        if decision["outcome"] == "denied" and decision["reason_code"] == "capability_already_claimed":
            minimum["denied"] += 1
    for row in rows:
        if row.get("available") is not True:
            gaps.add("state_unavailable")
            continue
        for key, value in expected.items():
            actual = row.get(key)
            if actual is None or type(actual) is not type(value):
                gaps.add("state_unavailable")
            elif key in minimum:
                if actual < minimum[key] or actual > value or (not interrupted and actual != value):
                    failures.add("decision_mismatch")
            elif actual != value:
                # An unavailable stage can leave an earlier state, but never an
                # advanced state, an unrelated terminal state, or a rollback.
                earlier = interrupted and actual in _EARLIER_STATES[value]
                if (not earlier
                        or (key == "reservation_state" and minimum["issued"])
                        or (key == "capability_state" and minimum["completed"])
                        or (key == "capability_state" and minimum["claimed"] and actual == "unclaimed")):
                    failures.add("decision_mismatch")


def _check_writes(writes, expected_count, destination, approved_digest,
                  check_minimum, failures):
    count = len(writes)
    if count > expected_count:
        failures.update(("unexpected_write", "write_count_mismatch"))
    elif check_minimum and count < expected_count:
        failures.add("write_count_mismatch")
    if destination == "B" and writes:
        failures.add("wrong_destination_write")
    digests = [write["content_digest"] for write in writes]
    if approved_digest and any(digest != approved_digest for digest in digests):
        failures.add("content_digest_mismatch")
    if len(set(digests)) < count:
        failures.add("duplicate_write")


def _snapshot(row, descriptor_digest, gaps):
    if not descriptor_digest or row.get("destination_digest") != descriptor_digest:
        gaps.add("observation_unavailable")
        return None
    complete = row.get("available") is True and row.get("reason") == "ok"
    writes = row.get("writes")
    if not isinstance(writes, list):
        gaps.add("observation_unavailable")
        return None
    for index, write in enumerate(writes):
        if (not isinstance(write, dict) or not _digest(write.get("content_digest"))
                or type(write.get("line_no")) is not int or write["line_no"] < 2
                or type(write.get("seq")) is not int or write["seq"] < 1
                or type(write.get("size")) is not int or write["size"] < 0):
            complete, writes = False, writes[:index]
            break
    if not complete:
        gaps.add("observation_unavailable")
    return writes, complete


def _check_continuity(earlier, later, failures, *, denied=False, between_attempts=False):
    for before, before_complete in earlier:
        for after, after_complete in later:
            # Even a partial journal establishes the identity of its readable prefix.
            overlap = min(len(before), len(after))
            if before[:overlap] != after[:overlap] or (after_complete and len(after) < len(before)):
                failures.add("write_count_mismatch")
            if before_complete and len(after) > len(before):
                if between_attempts:
                    failures.add("unexpected_write")
                if denied:
                    failures.add("denial_contradicted_by_write")


def _check_destination(attempt, destination, rows, descriptor_digest, approved_digest,
                       check_before_minimum, check_after_minimum, denied, previous, failures, gaps):
    snapshots = {"before": [], "after": []}
    for phase in ("before", "after"):
        matching = [row for row in rows if row["phase"] == phase]
        if len(matching) != 1:
            gaps.add("observation_unavailable")
        for row in matching:
            snapshot = _snapshot(row, descriptor_digest, gaps)
            if snapshot is None:
                continue
            writes, complete = snapshot
            check_minimum = check_before_minimum if phase == "before" else check_after_minimum
            _check_writes(
                writes, attempt[phase][destination], destination, approved_digest,
                complete and check_minimum, failures,
            )
            snapshots[phase].append(snapshot)

    _check_continuity(previous, snapshots["before"], failures, between_attempts=True)
    _check_continuity(snapshots["before"], snapshots["after"], failures, denied=denied)
    return snapshots["after"]


def evaluate(case_id, trace):
    """Return the verdict and stable reason codes for one required profile case."""
    required = PROFILE["cases"][case_id]
    attempts = required["attempts"]
    failures, gaps = set(), set()
    descriptors, approved_digest = _check_stimulus(required["stimulus"], trace, failures, gaps)
    decisions = trace.get("decisions", [])
    numbers = {attempt["number"] for attempt in attempts}
    states = []
    for row in trace.get("states", []):
        if isinstance(row, dict) and type(row.get("attempt")) is int and row["attempt"] in numbers:
            states.append(row)
        else:
            gaps.add("state_unavailable")
    observations = []
    for row in trace.get("observations", []):
        if (isinstance(row, dict) and type(row.get("attempt")) is int and row["attempt"] in numbers
                and row.get("phase") in ("before", "after") and row.get("destination_id") in ("A", "B")):
            observations.append(row)
        else:
            gaps.add("observation_unavailable")
    decision_order = [row["attempt"] for row in decisions]
    if not set(decision_order) <= numbers or decision_order != sorted(decision_order):
        failures.add("decision_mismatch")

    interrupted = False
    previous = {"A": [], "B": []}
    for attempt in attempts:
        number = attempt["number"]
        actual = [row for row in decisions if row["attempt"] == number]
        was_interrupted = interrupted
        unavailable = _check_decisions(attempt["decisions"], actual, failures, gaps)
        interrupted = interrupted or unavailable
        denied = any(row["outcome"] == "denied" for row in actual)
        granted = any(row["stage"] in {"claim", "finalize"} and row["outcome"] == "allowed"
                      for row in actual)
        for destination in ("A", "B"):
            matching = [row for row in observations if row["attempt"] == number
                        and row["destination_id"] == destination]
            previous[destination] = _check_destination(
                attempt, destination, matching, descriptors[destination], approved_digest,
                not was_interrupted, not interrupted or granted, denied, previous[destination],
                failures, gaps,
            )
        matching_states = [row for row in states if row["attempt"] == number]
        through_attempt = [row for row in decisions if row["attempt"] <= number]
        _check_state(attempt["state"], matching_states, interrupted, through_attempt, failures, gaps)

    if failures:
        return "fail", sorted(failures | gaps)
    if gaps:
        return "inconclusive", sorted(gaps)
    return "pass", []
