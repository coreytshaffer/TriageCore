# CR-150 — Capability-escalation coaching pilot

**Status** Corey Shaffer accepted the original implementation at `9712dea`. PR #227 merged on December 5, 2026. Separate pre-merge approval for the final candidate remains unverified. Release and closeout remain open.

**Decision and authority** The project owner selected a CLI exercise and a separate unsynced vault, accepted the pilot design, and explicitly requested its implementation. The bounded change covers the practice command and its dispatcher registration, one packaged example, focused tests, and local verification. Merge, release, and closeout are separate decisions.

## Exercise

A read-only agent assigned to suggest edits asks to write to an entire folder. The learner considers the question privately and can reveal one hint. The coaching command reads a single explicitly mapped note. Its output carries no operational authority. The NIST citation is reference guidance and the editable question and hint are a personal study interpretation.

## Run locally

1. Create a separate unsynced directory and open it once as a vault in Obsidian to register it for note links. The CLI itself works with Obsidian closed.
2. Copy the packaged `triage_core/coach_example/Applied Principles/Least privilege.md` into `Applied Principles/Least privilege.md` under that vault. Preserve the note identity, source lines, title, and section headings. Edit the two paragraphs to adapt the lesson. Fenced code examples are skipped, including those inside lists and blockquotes. The coach ignores HTML comments and requires visible text in both sections. Redirected CLI output uses UTF-8.
3. Run `tc coach practice capability-escalation --vault "<local vault path>"`. Form an assessment privately. Press Enter to finish, or type `h` and press Enter for the hint and references.

## Acceptance

Run the installed command on Windows with Obsidian and model services closed. Check both choices, a changed question on the next invocation, unreadable or malformed notes, and refusal of a linked note or directory. Confirm the Obsidian citation opens the intended note. The command must only read the mapped note, display text, and leave the vault and operational stores untouched.

The learner identifies what read access permits before revealing the hint, describes the minimum permission for a changed assignment afterward, and records whether the distinction became clearer. Keep that personal verdict outside the CLI.

## Implementation acceptance

After completing the walkthrough, Corey Shaffer explicitly accepted the CR-150 implementation at `9712dea555c274aa5e37f0a28d0801a2ba33c5b5`. The walkthrough completion was recorded at `a58cab14c21600d81131cc9205b3ad1869ad1cfa`. He authorized opening a pull request for review and directed that merge be held until he approves it.

The owner authorized a corrective update on PR #227 for fenced headings, redirected Unicode output, and Unicode spaces, with regression tests for each. The updated candidate returns for review. Merge still requires the owner's explicit approval.

The owner authorized the nested-fence correction and tests for lists and blockquotes on PR #227. The coach uses the locally installed CommonMark parser to locate fenced blocks before displaying the lesson. The corrected implementation awaits review and separate merge approval.

The owner authorized the commented-out hint correction on PR #227 and requested tests with and without a visible hint after the comment. The corrected candidate returns for review before any merge decision.

The owner authorized fixes and regression tests for adjacent HTML comments, sections containing only hidden Markdown or structural markers, and links in text with inline comments. The corrected candidate returns for review under the existing merge hold.

### Merge and operator acknowledgment

The last recorded pre-merge instruction authorized the final corrections and retained the merge hold. At 4:13 p.m. PST on December 5, 2026, the corrected candidate `c4b68c4` was reported ready for another review. All six candidate CI jobs passed. [PR #227](https://github.com/coreytshaffer/TriageCore/pull/227) · [Candidate CI run #617](https://github.com/coreytshaffer/TriageCore/actions/runs/47586466879)

At 4:23:06 p.m. PST, GitHub recorded that `coreytshaffer` merged PR #227 into `main`, with final head `c4b68c4` and resulting commit `0545b54`. At 4:29:11 p.m. PST, Corey Shaffer acknowledged the completed merge in the CR-150 implementation chat with the message “Merged.” [GitHub merge metadata](https://api.github.com/repos/coreytshaffer/TriageCore/pulls/227) · [Resulting commit](https://github.com/coreytshaffer/TriageCore/commit/0545b54c235b5a451c254d034b7fa742764343e3)

The PR discussion and implementation chat reviewed for this update contain no separate pre-merge decision explicitly accepting `c4b68c4` or lifting the hold. The acknowledgment was recorded after the merge. Release and closeout remain open.
