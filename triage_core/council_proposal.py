"""A bounded source snapshot and review display for desktop Council."""

from dataclasses import dataclass
from difflib import unified_diff
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path

from .triagedesk_draft import read_local_regular_bytes
from .validators import _reject_json_constant


COUNCIL_ROLES = ("context_planner", "implementer", "review_worker")
_SUPPORTED_SUFFIXES = {".py", ".json", ".md", ".markdown"}


@dataclass(frozen=True)
class CouncilSource:
    path: Path
    relative_path: str
    raw: bytes
    text: str
    max_bytes: int

    def is_current(self) -> bool:
        try:
            current = read_local_regular_bytes(self.path, max_bytes=self.max_bytes)
        except (OSError, ValueError):
            return False
        return current == self.raw

    def review_text(self, replacement: str) -> str:
        diff = unified_diff(
            StringIO(self.text, newline="\n").readlines(),
            StringIO(replacement, newline="\n").readlines(),
            fromfile=f"a/{self.relative_path}",
            tofile=f"b/{self.relative_path}",
        )
        # Make missing final newlines visible, and leave the original line endings intact.
        display = "".join(
            line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
            for line in diff
        )
        return (
            f"\nReady for review\nTarget: {self.relative_path}\n"
            f"Original SHA-256: {sha256(self.raw).hexdigest()}\n"
            f"Proposed SHA-256: {sha256(replacement.encode('utf-8')).hexdigest()}\n"
            "Check the original digest and review the exact edit before applying it separately.\n\n"
            f"{display}"
        )


@dataclass(frozen=True)
class CouncilProposal:
    reason: str
    replacement: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0


def capture_council_source(workspace: Path, files: list[str], max_bytes: int) -> CouncilSource:
    if len(files) != 1:
        raise ValueError("Select exactly one target file.")
    requested = Path(files[0])
    path = workspace / requested
    if (
        (requested.anchor and not requested.is_absolute())
        or not path.is_relative_to(workspace)
        or ".." in path.parts
    ):
        raise ValueError("Select a target inside the workspace.")
    relative = path.relative_to(workspace).as_posix()
    if not relative.isprintable() or path.suffix.lower() not in _SUPPORTED_SUFFIXES:
        raise ValueError("Select a Python, JSON, or Markdown file.")
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("Council has an invalid artifact-size limit.")
    try:
        raw = read_local_regular_bytes(path, max_bytes=max_bytes)
        source = raw.decode("utf-8")
    except (OSError, ValueError):
        raise ValueError(
            "Select a regular UTF-8 file within the workspace size limit on a supported local filesystem."
        ) from None
    if "\x00" in source:
        raise ValueError("Select a UTF-8 text file.")
    return CouncilSource(path, relative, raw, source, max_bytes)


def validate_replacement(source: CouncilSource, candidate: object) -> str | None:
    if not isinstance(candidate, str) or not candidate.strip() or "\x00" in candidate:
        return None
    try:
        data = candidate.encode("utf-8")
        if data == source.raw or len(data) > source.max_bytes:
            return None
        suffix = source.path.suffix.lower()
        if suffix == ".py":
            compile(data, "<Council proposal>", "exec", dont_inherit=True)
        elif suffix == ".json":
            json.loads(candidate, parse_int=str, parse_constant=_reject_json_constant)
    except (SyntaxError, ValueError, RecursionError):
        return None
    return candidate
