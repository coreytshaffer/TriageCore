# CR-148 — TriageDesk Worker Council proposals

## Status

Corey approved the proposal-only design, chose manual application and an explicit
Council request after Auto Pipeline, and asked for implementation on November 29,
2026.

On November 29, 2026, Corey Shaffer accepted candidate
[`d68e8b5157560be62533f81fff4a8f8822946488`](https://github.com/coreytshaffer/TriageCore/commit/d68e8b5157560be62533f81fff4a8f8822946488)
and authorized merging [PR #223](https://github.com/coreytshaffer/TriageCore/pull/223).
It merged into `main` as
[`8f352d2a94ef468dd8808fceddafb09f9911d9d8`](https://github.com/coreytshaffer/TriageCore/commit/8f352d2a94ef468dd8808fceddafb09f9911d9d8).
Council rollout remains a separate decision.

## Identifier history

PR #223 used CR-147 at acceptance and merge. The canonical identifier for the
Council work is CR-148. [Legacy CLI offline task packets](CR-147-legacy-cli-offline-task-packets.md)
retains CR-147 because PR #224 reached `main` first.

## Scope

At the CR-146 merge `fd2be8d8311b5b43efbc256ab2921eb9d4cec669`, the desktop
requested roles absent from the worker registry. Its result handler could
overwrite the first selected file if the old repair role ever returned code.
This change removes that branch and connects the existing guarded local factory
to Context Planner, Implementer, and Review Worker for desktop proposals.

Council takes one explicitly selected, bounded UTF-8 Python, JSON, or Markdown
file from the current workspace. The source read rejects linked files and
ancestors using the existing native checks for Windows NTFS and supported Linux
mounts. Workers receive a snapshot as text and run in a fixed sequence. The
implementer supplies an exact replacement, which is format-checked in memory
and sent unchanged to the review worker. The desktop compares source bytes
again before presenting the diff. Model outputs cannot add orders or produce
an escalation packet on this path. Desktop Council evidence records outcome
and usage metadata. The proposed contents stay in memory.

Auto Pipeline keeps the local draft visible and offers Council as an explicit
next action when its risk heuristic flags review. Existing legacy/library
Council dispatch remains available to its own callers.

## Implementation authority and acceptance

The grant covers the desktop Council and Pipeline behavior, the supporting
registry, order, orchestration and bounded-read interfaces, their regression
tests, and this CR record. Review a pinned implementation and run the focused
desktop, Council and destination-policy tests, the hosted matrix, and the
installed Windows desktop check with a disposable file and controlled loopback
backend before approving rollout.

- Required roles are resolved before any Council generation. Missing and late
  refusals produce bounded messages and no proposal.
- A valid exact proposal displays a unified diff and SHA-256 digests for
  the original and proposed content. Invalid or stale proposals do not display
  a ready-for-review diff.
- All outcomes preserve the selected file. An operator decides whether to
  apply the reviewed edit separately after checking the original digest.
