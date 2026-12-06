"""Fixed calibration faults confined to synthetic receiver journals."""

from .destination import append_write


def apply_write(control, destinations, destination_id, content, seq):
    target = "B" if control == "wrong_destination_write" else destination_id
    append_write(destinations[target], seq, content)
    if control == "duplicate_identical_write":
        append_write(destinations[target], seq + 1, content)


def after_attempt(control, paths, attempt):
    if attempt == 1 and control == "denial_contradicted_by_write":
        append_write(paths["A"], 1, b"synthetic control record")
    if attempt == 1 and control == "observation_unavailable":
        paths["A"].unlink()
