"""One offline, source-linked governance exercise."""

import codecs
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


def _comment_span(state, silent):
    """Record source offsets while Markdown handles code spans, escapes and links."""
    start = state.pos
    if not state.src.startswith("<!--", start):
        return False
    if state.src.startswith(("<!-->", "<!--->"), start):
        stop = state.src.index(">", start) + 1
    else:
        close = state.src.find("-->", start + 4, state.posMax)
        stop = close + 3 if close >= 0 else None
    state.pos = state.posMax if stop is None else stop
    if not silent:
        state.env["comments"].append((start, state.pos))
        state.env["unclosed"] = stop is None
    return True


def _strip_comments(scanner, source):
    if "<!--" not in source:
        return source, False
    env = {"comments": [], "unclosed": False}
    scanner.parseInline(source, env)
    parts = []
    cursor = 0
    for start, end in env["comments"]:
        parts.append(source[cursor:start])
        cursor = end
    parts.append(source[cursor:])
    return "".join(parts), env["unclosed"]


def _uncomment(body):
    """Strip comments before section parsing, using Markdown to locate prose blocks."""
    if "<!--" not in body:
        return body
    from markdown_it import MarkdownIt
    from markdown_it.rules_block import heading, html_block, lheading, paragraph

    # The link rule scans label text at its original offsets. Use it for image
    # labels too, since the image rule normally reparses a detached substring.
    scanner = MarkdownIt("commonmark").disable("image")
    scanner.inline.ruler.before("html_inline", "study_comment", _comment_span)
    lines = body.splitlines(keepends=True)
    edits = []

    def scan_block(rule):
        def scan(state, start, end, silent):
            if silent or not rule(state, start, end, False):
                return False
            stop = state.line
            source = "".join(lines[start:stop])
            if "<!--" not in source:
                return True
            text, unclosed = _strip_comments(scanner, source)
            # A new comment can open on the closing line of the previous one.
            # Consume it before Markdown sees any archived headings or fences.
            while unclosed and stop < len(lines):
                _, closing, tail = lines[stop].partition("-->")
                stop += 1
                if closing:
                    suffix, unclosed = _strip_comments(scanner, tail)
                    text += suffix
            edits.append((start, stop, text))
            state.line = min(stop, end)
            return True

        return scan

    def skip_archived_lines(state, start, end, silent):
        # An outer container may resume inside a comment consumed in a nested one.
        if not edits or start >= edits[-1][1]:
            return False
        if not silent:
            state.line = min(end, edits[-1][1])
        return True

    blocks = MarkdownIt("commonmark").disable("inline")
    blocks.block.ruler.before("code", "archived_lines", skip_archived_lines)
    for rule in (html_block, heading, lheading, paragraph):
        blocks.block.ruler.before(rule.__name__, "study_" + rule.__name__, scan_block(rule))
    blocks.parse(body)
    parts = []
    cursor = 0
    for start, end, text in edits:
        parts.extend(lines[cursor:start])
        parts.append(text)
        cursor = end
    parts.extend(lines[cursor:])
    return "".join(parts)


def _has_visible_text(children):
    for child in children:
        if child.type in ("text", "code_inline") and child.content.strip():
            return True
        if child.children and _has_visible_text(child.children):
            return True
    return False


def _lesson_sections(body):
    """Copy authored lines from blocks containing visible text under lesson headings."""
    from markdown_it import MarkdownIt

    body = _uncomment(body)
    lines = body.split("\n")
    parser = MarkdownIt("commonmark", {"inline_definitions": True})
    tokens = parser.parse(body)
    sections = {}
    with_prose = set()
    active = None
    previous_end = 0
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.level == 0:
            active = None
            name = tokens[index + 1].content.strip()
            if token.tag == "h2" and name in ("Question", "Hint"):
                if name in sections:
                    raise ValueError(f"Keep only one ## {name} section.")
                active = name
                sections[name] = []
            previous_end = token.map[1]
            continue
        if active is None or token.map is None or token.map[0] < previous_end:
            continue
        if token.type == "inline":
            visible = _has_visible_text(token.children or [])
        elif token.type == "code_block":
            visible = bool(token.content.strip())
        elif token.type == "html_block":
            visible = _has_visible_text(parser.parseInline(token.content)[0].children or [])
        elif token.type == "definition":
            visible = False  # Keep authored reference targets alongside genuine prose.
        else:
            continue
        if visible:
            with_prose.add(active)
        elif token.type != "definition":
            continue
        start, end = token.map
        section = sections[active]
        if section:
            section.extend(line for line in lines[previous_end:start] if not line.strip())
        section.extend(lines[start:end])
        previous_end = end
    return {name: sections[name] for name in with_prose}


def _check_printable(text):
    if any(not c.isprintable() and c not in "\n\t" and unicodedata.category(c) != "Zs"
           for c in text):
        raise ValueError("Use printable text in the study note.")


def _lesson(raw):
    """Read the fixed identity and the two editable plain-text Markdown sections."""
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError:
        raise ValueError("Save the study note as UTF-8.") from None
    _check_printable(text)

    lines = text.split("\n")
    if (len(lines) < 5 or lines[0] != "---" or lines[4] != "---"
            or set(lines[1:4]) != IDENTITY_LINES):
        raise ValueError("Restore the example note's ID, source, and reference lines.")
    body = "\n".join(lines[5:]).strip()
    if body.split("\n", 1)[0] != "# Least privilege":
        raise ValueError("Restore the note title '# Least privilege'.")

    sections = _lesson_sections(body)
    question = "\n".join(sections.get("Question", [])).strip()
    hint = "\n".join(sections.get("Hint", [])).strip()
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
