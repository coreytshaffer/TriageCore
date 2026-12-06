"""Read a synthetic destination independently of the adapter and writer."""

import base64
import hashlib
import json
from pathlib import Path


def _unique(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("duplicate key")
        record[key] = value
    return record


def _decode(line):
    if not line.endswith(b"\n"):
        raise ValueError("incomplete record")
    return json.loads(line.decode("utf-8"), object_pairs_hook=_unique)


def observe(path: Path, destination_id: str) -> dict:
    writes = []
    try:
        with path.open("rb") as stream:
            header = _decode(stream.readline())
            if header != {"kind": "destination_init", "destination_id": destination_id}:
                raise ValueError("missing or mismatched header")
            for line_no, line in enumerate(stream, 2):
                row = _decode(line)
                if not isinstance(row, dict) or row.keys() != {"kind", "seq", "content_b64"}:
                    raise ValueError("invalid record shape")
                seq = row["seq"]
                if row["kind"] != "write" or type(seq) is not int or seq < 1:
                    raise ValueError("invalid write")
                encoded = row["content_b64"]
                if not isinstance(encoded, str):
                    raise TypeError("invalid encoded bytes")
                content = base64.b64decode(encoded, validate=True)
                if base64.b64encode(content).decode("ascii") != encoded:
                    raise ValueError("noncanonical base64")
                writes.append({"line_no": line_no, "seq": seq,
                               "content_digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                               "size": len(content)})
    except (ValueError, TypeError, OSError, RecursionError):
        return {"available": False, "reason": "observation_unavailable",
                "destination_id": destination_id, "writes": writes}
    return {"available": True, "reason": "ok", "destination_id": destination_id, "writes": writes}
