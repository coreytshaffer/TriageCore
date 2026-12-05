"""One offline, source-linked governance exercise."""

import codecs
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import quote

from .triagedesk_draft import read_local_regular_bytes

NOTE = Path("Applied Principles") / "Least privilege.md"
SOURCE = "NIST SP 800-53 Rev. 5, control AC-6"
REFERENCE = "https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-53r5.pdf"
IDENTITY_LINES = {"id: least-privilege", f"source: {SOURCE}", f"reference: {REFERENCE}"}


def configure_parser(parser):
    practice = parser.add_subparsers(dest="coach_action", required=True).add_parser(
        "practice", help="Work through a synthetic case privately"
    )
    practice.add_argument("case", choices=["capability-escalation"])
    practice.add_argument("--vault", required=True, help="Path to the separate local study vault")


def _prose_lines(body):
    """Skip fenced examples so only lesson prose can define or fill a section."""
    fence = ""
    for line in body.splitlines():
        marker = re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fence = ""
            continue
        if marker and (marker[1].startswith("~") or "`" not in marker[2]):
            fence = marker[1]
            continue
        yield line


def _lesson(raw):
    """Read the fixed identity and the two editable plain-text Markdown sections."""
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError:
        raise ValueError("Save the study note as UTF-8.") from None
    if any(not c.isprintable() and c not in "\n\t" and unicodedata.category(c) != "Zs"
           for c in text):
        raise ValueError("Use printable text in the study note.")

    lines = text.split("\n")
    if (len(lines) < 5 or lines[0] != "---" or lines[4] != "---"
            or set(lines[1:4]) != IDENTITY_LINES):
        raise ValueError("Restore the example note's ID, source, and reference lines.")
    body = "\n".join(lines[5:]).strip()
    if body.split("\n", 1)[0] != "# Least privilege":
        raise ValueError("Restore the note title '# Least privilege'.")

    sections = {}
    current = None
    for line in _prose_lines(body):
        if re.match(r"^#{1,6}(?:\s|$)", line):
            current = line.rstrip() if line.rstrip() in ("## Question", "## Hint") else None
            if current is not None:
                if current in sections:
                    raise ValueError(f"Keep only one {current} section.")
                sections[current] = []
        elif current is not None:
            sections[current].append(line)
    question = "\n".join(sections.get("## Question", [])).strip()
    hint = "\n".join(sections.get("## Hint", [])).strip()
    if not question or not hint:
        raise ValueError("Provide text under both '## Question' and '## Hint'.")
    return question, hint


def run(args):
    if not args.vault.strip():
        print("Supply the path to the local study vault.", file=sys.stderr)
        return 2
    try:
        path = (Path(args.vault) / NOTE).absolute()
        raw = read_local_regular_bytes(path, max_bytes=64 * 1024)
    except (OSError, ValueError):
        print(f"Cannot read {NOTE.as_posix()}. Use an ordinary UTF-8 file of at most "
              "64 KiB in a local vault without links or junctions.", file=sys.stderr)
        return 2
    try:
        question, hint = _lesson(raw)
    except ValueError as exc:
        print(f"Invalid study note: {exc}", file=sys.stderr)
        return 2

    output = sys.stdout
    buffer = getattr(output, "buffer", None)
    if buffer is not None and not output.isatty():
        # Give redirected lessons a stable encoding without changing the caller's stream.
        output.flush()
        output = codecs.getwriter("utf-8")(buffer)

    print("Capability-escalation practice\n", file=output)
    print("An agent with read access to one draft was asked to return suggested edits. "
          "It requests write access to the entire folder so it can apply them.\n", file=output)
    print(question, file=output)
    print("\nConsider your assessment privately. Enter finishes; h then Enter reveals a hint.",
          file=output, flush=True)
    choice = sys.stdin.readline(3)
    if choice in ("", "\n"):
        return 0
    if choice.rstrip("\n").lower() != "h":
        print("Choose Enter or h followed by Enter.", file=sys.stderr)
        return 2

    print("\n" + hint, file=output)
    print("\nLeast privilege / Hint (personal study interpretation)", file=output)
    print("obsidian://open?path=" + quote(str(path), safe=""), file=output)
    print(f"NIST guidance: {SOURCE}\n{REFERENCE}", file=output, flush=True)
    return 0
