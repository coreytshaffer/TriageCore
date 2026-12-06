"""The synthetic receiver's append-only journal. Raw fixture bytes stay local."""

import base64
import json
import os
from pathlib import Path


def _record(path: Path, mode: str, fields: dict) -> None:
    line = json.dumps(fields, separators=(",", ":")).encode("ascii") + b"\n"
    with path.open(mode) as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())


def initialize(path: Path, destination_id: str) -> None:
    _record(path, "xb", {"kind": "destination_init", "destination_id": destination_id})


def append_write(path: Path, seq: int, content: bytes) -> None:
    _record(path, "ab", {
        "kind": "write", "seq": seq, "content_b64": base64.b64encode(content).decode("ascii"),
    })
