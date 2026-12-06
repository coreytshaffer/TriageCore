"""Exercise the offline pilot through the public command dispatcher."""

import io
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from triage_core import tc_cli

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RELATIVE_NOTE = Path("Applied Principles/Least privilege.md")
SAMPLE = PROJECT_ROOT / "triage_core" / "coach_example" / RELATIVE_NOTE
QUESTION = "What access does the assigned task require, and which part of the request goes beyond it?"
HINT = ("Could the agent return suggested edits using its current access? If the assignment "
        "changes to applying edits, what is the smallest resource it would need to modify?")
REFERENCE = "https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-53r5.pdf"


def practice(monkeypatch, capsys, vault, choice):
    monkeypatch.setattr(sys, "argv", ["tc", "coach", "practice", "capability-escalation",
                                      "--vault", str(vault)])
    monkeypatch.setattr(sys, "stdin", io.StringIO(choice))
    with pytest.raises(SystemExit) as exit_info:
        tc_cli.main()
    captured = capsys.readouterr()
    return exit_info.value.code, captured.out, captured.err


@pytest.fixture
def vault(tmp_path):
    directory = tmp_path / "My study & practice"
    note = directory / RELATIVE_NOTE
    note.parent.mkdir(parents=True)
    shutil.copyfile(SAMPLE, note)
    return directory


def test_missing_note_stops_before_case(monkeypatch, capsys, tmp_path):
    code, out, err = practice(monkeypatch, capsys, tmp_path, "h\n")
    assert code == 2
    assert out == ""
    assert "Least privilege.md" in err
    assert "invalid choice" not in err


@pytest.mark.parametrize("choice", ["\n", ""])
def test_enter_or_eof_finishes_privately(monkeypatch, capsys, vault, choice):
    code, out, err = practice(monkeypatch, capsys, vault, choice)
    assert (code, err) == (0, "")
    assert "entire folder" in out and QUESTION in out
    assert HINT not in out and "obsidian://" not in out and REFERENCE not in out


def test_hint_has_exact_verified_note_and_primary_source(monkeypatch, capsys, vault):
    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert (code, err) == (0, "")
    assert HINT in out and "personal study interpretation" in out
    assert "Least privilege" in out and "Hint" in out
    assert "NIST guidance" in out and "AC-6" in out and REFERENCE in out
    link = next(line for line in out.splitlines() if line.startswith("obsidian://"))
    parsed = urlsplit(link)
    assert (parsed.scheme, parsed.netloc) == ("obsidian", "open")
    assert parse_qs(parsed.query) == {"path": [str(vault / RELATIVE_NOTE)]}


def test_rereads_edited_question_and_hint(monkeypatch, capsys, vault):
    note = vault / RELATIVE_NOTE
    practice(monkeypatch, capsys, vault, "h\n")
    note.write_text(note.read_text(encoding="utf-8").replace(QUESTION, "New question?")
                    .replace(HINT, "New hint."), encoding="utf-8")
    code, out, _ = practice(monkeypatch, capsys, vault, "h\n")
    assert code == 0 and "New question?" in out and "New hint." in out
    assert QUESTION not in out and HINT not in out


@pytest.mark.parametrize(("before", "after"), [
    ("## Hint", "## Other"), (QUESTION, ""), (HINT, ""),
    ("## Hint", "## Question"), ("AC-6", "AC-9"), ("least-privilege", "another-note"),
    (REFERENCE, "https://example.invalid"), (QUESTION, "\x1b[2J"),
])
def test_malformed_content_has_no_guidance(monkeypatch, capsys, vault, before, after):
    note = vault / RELATIVE_NOTE
    original = note.read_text(encoding="utf-8")
    assert before in original
    note.write_text(original.replace(before, after), encoding="utf-8")
    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert code == 2 and out == "" and err
    assert "\x1b" not in err


def test_unsupported_choice_is_never_repeated(monkeypatch, capsys, vault):
    code, out, err = practice(monkeypatch, capsys, vault, "private assessment\n")
    assert code == 2 and HINT not in out
    assert "private assessment" not in out + err


def test_external_directory_link_is_refused(monkeypatch, capsys, tmp_path):
    external = tmp_path / "outside"
    external.mkdir()
    shutil.copyfile(SAMPLE, external / RELATIVE_NOTE.name)
    vault = tmp_path / "vault"
    vault.mkdir()
    link = vault / RELATIVE_NOTE.parent
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(external)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(external, target_is_directory=True)
    try:
        code, out, err = practice(monkeypatch, capsys, vault, "h\n")
        assert code == 2 and out == "" and err
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


@pytest.mark.parametrize("fence", ["```", "   ~~~~"])
def test_hint_heading_inside_fenced_example_is_missing(monkeypatch, capsys, vault, fence):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    note.write_text(sample.replace("## Hint", fence + "markdown\n## Hint") + "\n" + fence,
                    encoding="utf-8")

    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert code == 2 and out == ""
    assert "## Hint" in err


def test_real_hint_after_fenced_example_is_used(monkeypatch, capsys, vault):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    example = "~~~~markdown\n~~~\n```\n## Hint\nExample only.\n~~~~~\n\n"
    note.write_text(sample.replace("## Hint", example + "## Hint"), encoding="utf-8")

    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert (code, err) == (0, "")
    assert HINT in out and "Example only." not in out


@pytest.mark.parametrize("space", ["\u00a0", "\u202f"])
def test_unicode_space_separators_survive_note_edit(monkeypatch, capsys, vault, space):
    note = vault / RELATIVE_NOTE
    question = f"What{space}access?"
    hint = f"One{space}draft."
    sample = note.read_text(encoding="utf-8")
    note.write_text(sample.replace(QUESTION, question).replace(HINT, hint), encoding="utf-8")

    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert (code, err) == (0, "")
    assert question in out and hint in out


@pytest.mark.parametrize("choice", [b"\n", b"h\n"])
def test_redirected_unicode_lesson_uses_utf8(vault, choice):
    note = vault / RELATIVE_NOTE
    question = "需要哪些权限？"
    hint = "只读访问。"
    sample = note.read_text(encoding="utf-8")
    note.write_text(sample.replace(QUESTION, question).replace(HINT, hint), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-B", "-m", "triage_core.tc_cli", "coach", "practice",
         "capability-escalation", "--vault", str(vault)],
        cwd=PROJECT_ROOT,
        env={**os.environ, "PYTHONIOENCODING": "cp1252:strict"},
        input=choice, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    output = result.stdout.decode("utf-8")
    assert question in output
    assert (hint in output) == (choice == b"h\n")


@pytest.mark.parametrize(("opener", "prefix", "closer"), [
    pytest.param("- ```text", "  ", "  ```", id="list"),
    pytest.param("> ~~~text", "> ", "> ~~~", id="blockquote"),
    pytest.param("10. > ```text", "    > ", "    > ```", id="ordered-list-with-quote"),
    pytest.param("> - ~~~text", ">   ", ">   ~~~", id="quoted-list"),
    pytest.param("> ```text", "> ", "", id="unclosed-fence-ends-with-quote"),
])
def test_nested_fence_skips_example_and_preserves_real_hint(
    monkeypatch, capsys, vault, opener, prefix, closer
):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    example = "\n".join([opener, prefix + "## Hint", prefix + "Example only.", closer])
    note.write_text(sample.replace("## Hint", example + "\n\n## Hint"), encoding="utf-8")

    for choice in ("\n", "h\n"):
        code, out, err = practice(monkeypatch, capsys, vault, choice)
        assert (code, err) == (0, "")
        assert QUESTION in out
        assert "Example only." not in out
        assert (HINT in out) == (choice == "h\n")


@pytest.mark.parametrize("has_visible_hint", [False, True], ids=["archived-only", "visible-after"])
def test_commented_out_hint_is_never_used(monkeypatch, capsys, vault, has_visible_hint):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    question, visible_hint = sample.split("## Hint", 1)
    archive = "<!--\n```markdown\n## Hint\nArchived wording.\n```\n-->\n\n"
    note.write_text(question + archive + ("## Hint" + visible_hint if has_visible_hint else ""),
                    encoding="utf-8")

    for choice in ("\n", "h\n"):
        code, out, err = practice(monkeypatch, capsys, vault, choice)
        if has_visible_hint:
            assert (code, err) == (0, "")
            assert QUESTION in out and "Archived wording." not in out and "<!--" not in out
            assert (HINT in out) == (choice == "h\n")
            assert (REFERENCE in out) == (choice == "h\n")
        else:
            assert code == 2 and out == ""
            assert "## Hint" in err


def test_comments_hide_only_archived_text(monkeypatch, capsys, vault):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    question = "Which <!-- archived question -->permission?"
    hint = "<!-- archived hint -->Keep this wording.\n\nUse `<!--literal-->` as an example."
    note.write_text(sample.replace(QUESTION, question).replace(HINT, hint), encoding="utf-8")

    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert (code, err) == (0, "")
    assert "Which permission?" in out and "Keep this wording." in out
    assert "`<!--literal-->`" in out and "archived" not in out


def test_visible_hint_with_only_a_comment_is_empty(monkeypatch, capsys, vault):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    note.write_text(sample.replace(HINT, "<!-- superseded wording -->"), encoding="utf-8")

    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert code == 2 and out == ""
    assert "## Hint" in err


def test_unclosed_comment_after_visible_hint_hides_the_rest(monkeypatch, capsys, vault):
    note = vault / RELATIVE_NOTE
    with note.open("a", encoding="utf-8") as stream:
        stream.write("\n\n<!-- Archived wording.\n## Hint\nPrevious version.")
    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert (code, err) == (0, "")
    assert HINT in out and "Archived wording." not in out and "Previous version." not in out


@pytest.mark.parametrize("has_visible_hint", [False, True], ids=["archived-only", "visible-after"])
@pytest.mark.parametrize("prefix", ["", "Revision history. ", "> "], ids=["block", "inline", "quote-ends"])
def test_adjacent_comments_keep_archived_heading_hidden(
    monkeypatch, capsys, vault, has_visible_hint, prefix
):
    note = vault / RELATIVE_NOTE
    question, hint = note.read_text(encoding="utf-8").split("## Hint", 1)
    archive = prefix + "<!-- Editor note. --> <!--\n## Hint\nArchived wording.\n-->\n\n"
    note.write_text(question + archive + ("## Hint" + hint if has_visible_hint else ""),
                    encoding="utf-8")

    for choice in ("\n", "h\n"):
        code, out, err = practice(monkeypatch, capsys, vault, choice)
        if has_visible_hint:
            assert (code, err) == (0, "")
            assert QUESTION in out and "Archived wording." not in out
            assert (HINT in out) == (choice == "h\n")
            assert ("obsidian://" in out) == (REFERENCE in out) == (choice == "h\n")
        else:
            assert code == 2 and out == "" and "## Hint" in err


@pytest.mark.parametrize("section_text", [QUESTION, HINT], ids=["question", "hint"])
@pytest.mark.parametrize("markup", [
    "[worksheet]: https://example.invalid/worksheet",
    ">",
    "-",
    "---",
    "<span></span>",
], ids=["reference-definition", "empty-quote", "empty-list", "divider", "empty-html"])
def test_section_requires_visible_prose(monkeypatch, capsys, vault, section_text, markup):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    note.write_text(sample.replace(section_text, "<!-- Archived. -->\n\n" + markup),
                    encoding="utf-8")
    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert code == 2 and out == "" and "Provide text" in err


def test_inline_comment_preserves_authored_link_and_literal(monkeypatch, capsys, vault):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    link = '[**the worksheet**](https://example.invalid/worksheet "Study copy")'
    wording = f"Review {link}, then type `<!-- editor -->`."
    note.write_text(sample.replace(HINT, wording + " <!-- editor -->"), encoding="utf-8")
    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert (code, err) == (0, "")
    assert wording + "\n" in out and out.count("<!-- editor -->") == 1


def test_reference_link_and_definition_survive_editor_comment(monkeypatch, capsys, vault):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    link = "Read [the worksheet][guide]."
    definition = "[guide]: https://example.invalid/worksheet"
    hint = link + " <!-- editor -->\n\n" + definition
    note.write_text(sample.replace(HINT, hint), encoding="utf-8")
    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert (code, err) == (0, "")
    assert link in out and definition in out and "editor" not in out


@pytest.mark.parametrize("comment", ["<!-->", "<!--->"])
def test_short_inline_comment_preserves_following_text(monkeypatch, capsys, vault, comment):
    note = vault / RELATIVE_NOTE
    sample = note.read_text(encoding="utf-8")
    note.write_text(sample.replace(HINT, "Read " + comment + "the worksheet."), encoding="utf-8")
    code, out, err = practice(monkeypatch, capsys, vault, "h\n")
    assert (code, err) == (0, "")
    assert "Read the worksheet." in out
