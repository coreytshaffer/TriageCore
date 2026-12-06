# CR-149 — Write metadata-only context packs

## Status

PR #226 merged into `main` on December 5, 2026, as `631d953`. Separate pre-merge acceptance of the final candidate `ca0f151` and separate pre-merge approval to merge it remain unverified. Release and closeout remain open. [PR #226](https://github.com/coreytshaffer/TriageCore/pull/226) · [Merge commit](https://github.com/coreytshaffer/TriageCore/commit/631d953ca59bfe438231ad6d7ee06e68d3740f3c)

Daybreak reported
the Low finding in scan `52d998b6` on `8f352d2a94ef468dd8808fceddafb09f9911d9d8`.
At the time of the proposal, `main` was `03413d79b8ae3700944597cacb2b3f7db0a4aa81`. The intervening merge updated
documentation and left the affected code as scanned.
[Daybreak finding](https://chatgpt.com/mcp-app/connector_openai_defense_factory/open_defense_factory#/findings/raw/rf_wfr_69c9e11592aad1b88aa3e4af1f988a7403adea812f6650d1045d7b6e52d998b6%3Awfo_462132767b4ffe2570bfb8a6b42b2db8efa3a5b9be1db94020110df17719729d%3Aocc_42cbaa0afa9016656c2b5690)

## Source evidence

- The budget planner copies the first 500 characters of the prompt and opens
  selected files to capture excerpts. The writer serializes the complete pack
  directly to JSON.
  [Context pack builder and writer](https://github.com/coreytshaffer/TriageCore/blob/03413d79b8ae3700944597cacb2b3f7db0a4aa81/triage_core/context_budget.py#L89-L154) ·
  [File item collection](https://github.com/coreytshaffer/TriageCore/blob/03413d79b8ae3700944597cacb2b3f7db0a4aa81/triage_core/context_budget.py#L197-L243)
- Benchmark and stability runs create the sidecar before calling
  `TriageClient.run_task`. The packet commands, legacy pipeline, and TriageDesk
  use the same writer. The ledger validates its own event payload separately.
  [CLI callers](https://github.com/coreytshaffer/TriageCore/blob/03413d79b8ae3700944597cacb2b3f7db0a4aa81/triage_core/cli.py#L513-L541) ·
  [Pipeline and shared writer call](https://github.com/coreytshaffer/TriageCore/blob/03413d79b8ae3700944597cacb2b3f7db0a4aa81/triage_core/cli.py#L813-L873) ·
  [Stability caller](https://github.com/coreytshaffer/TriageCore/blob/03413d79b8ae3700944597cacb2b3f7db0a4aa81/triage_core/cli.py#L1096-L1131) ·
  [Desktop caller](https://github.com/coreytshaffer/TriageCore/blob/03413d79b8ae3700944597cacb2b3f7db0a4aa81/triage_core/ui/app.py#L3666-L3686) ·
  [Ledger invariant](https://github.com/coreytshaffer/TriageCore/blob/03413d79b8ae3700944597cacb2b3f7db0a4aa81/triage_core/task_ledger.py#L225-L239)
- The application uses the sidecar path, item counts, and budget metrics.
  The desktop attachment test also checks the current raw file-path label
  in the JSON.
  [Ledger projection](https://github.com/coreytshaffer/TriageCore/blob/03413d79b8ae3700944597cacb2b3f7db0a4aa81/triage_core/task_ledger.py#L590-L603) ·
  [Desktop attachment test](https://github.com/coreytshaffer/TriageCore/blob/03413d79b8ae3700944597cacb2b3f7db0a4aa81/tests/test_triagedesk_draft.py#L487-L501)

## Scope

1. Estimate prompt tokens from its length. Estimate file tokens from
   filesystem size for regular files without opening or decoding file
   bodies. Exclude missing paths, symbolic-link entries, and nonregular files using
   fixed reasons. Apply the existing size thresholds. Regular binary
   files will receive a size estimate because the planner will no longer
   inspect encoding.
2. Remove snippet capture and use a closed metadata projection for both
   included and excluded items. Write only task linkage, runner and
   category identifiers, budget measurements, role, facet, existence and
   size signals, and controlled labels and reasons. Use generic file labels
   in the sidecar. File names, paths, prompt or benchmark data text, and
   file excerpts stay out of the JSON. Validate structured metadata before
   serialization so free-form item labels, rationale, or warnings cannot
   carry source text through a direct writer call.
3. Run the existing persistent-privacy assertion on the finalized projection
   before creating the output directory or file. Publish the fully serialized
   JSON via a temporary sibling and atomic replace. A validation or write
   failure must leave no new sidecar and preserve any previous file.
4. Preserve the artifact location and task linkage, event sequence and strategy,
   budget warnings, and facade return shape. Actual attachments and prompts
   still reach the selected local runner or local handoff through their
   existing paths. Historical artifact cleanup, other prompt-bearing ledger
   and export fields, and external publication policy require separate review.

A persistence-time scanner alone would still collect snippets and could
miss arbitrary sensitive text. Removing content collection and projecting
only metadata protects the sidecar even when it is created before preflight.

Sidecar runner and category identifiers use 1–128 ASCII letters, digits, dots,
underscores, or hyphens and begin with a letter or digit. Descriptive categories
appear as JSON null in the sidecar and keep their original value in benchmark
execution and evaluation. Task linkage retains printable, filename-safe task IDs
up to 128 characters, including Unicode and spaces. Direct writer calls refuse
invalid metadata before creating output.

## Authorized writable paths

| Path | Purpose |
| --- | --- |
| `triage_core/context_budget.py` | Collect metadata, validate the projection, and publish the sidecar. |
| `tests/test_context_budget.py` | Cover privacy validation, file metadata, and publication failures. |
| `tests/test_cli.py` | Verify shared CLI sidecars omit source text and retain budget and ledger linkage. |
| `tests/test_ui_auto_pipeline.py` | Verify metadata-only sidecars through headless TriageDesk dispatch. |
| `tests/test_triagedesk_draft.py` | Verify the selected attachment reaches the runner while the sidecar uses a generic label. |
| `docs/change/requests/CR-149-context-pack-metadata-only.md` | Record the scope, authority, and verification evidence. |

## Acceptance criteria and verification

- With synthetic prompt, benchmark data, filename and file-body markers,
  verify the builder never opens source files and the JSON contains none
  of the markers. Check both included and excluded items, direct writer
  calls, missing and oversized files, symbolic links where supported,
  and cross-platform Unicode handling.
- Verify valid sidecars retain their existing location, context event link,
  token budgets, counts, runner and category, and warning semantics.
  Exercise both legacy handoff commands and a representative CLI run
  with a stubbed privacy refusal. Verify the preflight order leaves only
  metadata in the sidecar. Exercise desktop dispatch with a synthetic
  prompt and attachment and verify the runner receives the selected input.
- Verify invalid metadata and a synthetic failed write produce bounded
  diagnostics, publish no new sidecar, preserve any existing sidecar,
  and leave no temporary files.
- Run the five affected and adjacent suites
  `tests/test_context_budget.py`, `tests/test_cli.py`,
  `tests/test_ui_auto_pipeline.py`, `tests/test_triagedesk_draft.py`, and
  `tests/test_task_ledger.py`, plus `tests/test_privacy_invariants.py`,
  `tests/test_benchmarks.py`, and `tests/test_safe_taskpacket.py`.
  Run the full local and hosted suites and compare any local failures
  against clean main at the same base. Reassess the finding after an
  authorized merge.

## Human approval

On November 29, 2026, Corey Shaffer approved the CR-149 proposal and authorized implementation within the six named paths, synthetic verification through the proposed tests, and publication of the tested candidate in a draft pull request. The grant reserved implementation acceptance, merge approval, release, and closeout as separate decisions. [November 29 approval record](https://github.com/coreytshaffer/TriageCore/blob/2b3900beda2d5535de8338fb6e6ed859293b69bb/docs/change/requests/CR-149-context-pack-metadata-only.md#L106-L111)

On December 5, GitHub recorded `coreytshaffer` marking PR #226 ready for review at 4:23:49 p.m. PST and merging `ca0f151` at 4:23:55 p.m. PST. The implementation chat and PR history contain no separate pre-merge decision explicitly accepting that commit or authorizing its merge. [GitHub event timeline](https://api.github.com/repos/coreytshaffer/TriageCore/issues/226/timeline) · [PR metadata](https://api.github.com/repos/coreytshaffer/TriageCore/pulls/226) · [Submitted reviews](https://api.github.com/repos/coreytshaffer/TriageCore/pulls/226/reviews)
