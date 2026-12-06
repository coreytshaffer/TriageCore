# CR-152 — Preserve context-pack identity across writes

**Status.** Implementation merged and verified on `main`. Release and closeout remain open.

**Approval and merge.** Corey Shaffer approved the CR-152 design and all five acceptance criteria. After the design merged in PR #230, he authorized implementation, regression tests, and a PR for review. Following review of the equivalent-path and Windows directory case-sensitivity fixes, Corey explicitly approved merging PR #231 at `44356ba`. PR #231 merged into `main` as `0a5a58f`. The merge commit’s file tree exactly matched the approved commit. [Design PR #230](https://github.com/coreytshaffer/TriageCore/pull/230) · [Implementation PR #231](https://github.com/coreytshaffer/TriageCore/pull/231) · [Merge commit](https://github.com/coreytshaffer/TriageCore/commit/0a5a58f9252cd0cdb9c6a9fcacd4734a486b6b76)

**Verification.** All six post-merge CI jobs passed on `main` at `0a5a58f`. A local Windows run against the same file tree passed 200 tests, with 8 platform or desktop-session skips. All three missing-pack regressions passed. A case-only alias produced the expected diagnostic in a case-insensitive directory, while a case-sensitive directory and a different parent directory kept the paths distinct. Across four committed exports, all 29 distinct legacy task/path references returned matching content and the expected task ID through both the recorded path and its absolute spelling. [Post-merge CI run #629](https://github.com/coreytshaffer/TriageCore/actions/runs/47619817877)

## Problem

At `main@2cf4168`, the context-pack writer stores the full task ID in JSON but uses only its first eight characters in the filename. Two distinct tasks in one ledger directory can therefore record the same artifact path. A later successful write replaces the earlier pack. If that path is the latest artifact, the inspector can display its contents under the wrong task. Source review established the defect. Historical evidence loss remains unverified. [Writer](https://github.com/coreytshaffer/TriageCore/blob/2cf4168da555d5a745d6a4e24bc77a350d86f61f/triage_core/context_budget.py#L272-L315) · [Inspector read](https://github.com/coreytshaffer/TriageCore/blob/2cf4168da555d5a745d6a4e24bc77a350d86f61f/triage_core/task_ledger.py#L400-L415)

## Proposed behavior

| Area | Requirement |
|---|---|
| **V2 naming** | Write new packs under `context_packs/context_pack_v2_<digest>.json`. Compute `<digest>` as the full 64-character lowercase hexadecimal SHA-256 of the validated task ID’s exact UTF-8 bytes. Preserve case, whitespace, and Unicode representation. Keep the full task ID in the metadata. |
| **Same-task replacement** | Within one ledger directory, repeated writes for the same exact ID use the same v2 path. Retain metadata-only serialization, privacy validation before file creation, temporary-file cleanup, and atomic replacement. The last successful replacement supplies the current pack. A failed publication preserves the previous file. |
| **Ledger compatibility** | New `context_budgeted` events record the writer’s returned path in both `artifact_path` and `context_pack_path`. Historical events continue to use their recorded paths. The first post-upgrade write for a legacy task creates its v2 file. Earlier references still point to the legacy file, and later writes replace the v2 file. No bulk rename, ledger rewrite, or backfill is proposed. |
| **Inspector identity check** | When previewing an artifact referenced by a `context_budgeted` event, read its recorded path once and compare the parsed `task_id` exactly with the event’s full task ID. Display content only from that verified read. For a missing or unreadable file, invalid JSON, or a missing or mismatched ID, keep the reference visible and show a short diagnostic without displaying the file contents. Never substitute a different pack for the recorded path. This check applies to legacy and v2 context packs. |

An earlier pack already overwritten at a shared legacy path cannot be recovered from that path alone. The inspector check prevents the surviving file from being attributed to the wrong task.

## Regression and acceptance criteria

1. **Distinct tasks retain independent evidence.** Two valid IDs sharing their first eight characters produce different v2 paths. After sequential and concurrent writes, each path contains the expected full ID and its own metadata. Cover case-only differences, trailing spaces, and distinct Unicode representations.
2. **Same-task replacement remains atomic.** Repeated writes return one stable path containing the latest successful pack. Concurrent readers see a complete pack. An injected publication failure preserves the prior bytes and leaves no temporary file.
3. **Legacy references survive the transition.** Start with a legacy event and matching file, then write a v2 pack for the same task. Verify the old event still resolves to the original path and bytes, the new event records the v2 path in both fields, and a subsequent write replaces only the v2 file.
4. **The inspector refuses misattributed evidence.** Matching legacy and v2 packs display normally. A mismatched ID, missing ID, missing file, or invalid JSON produces a diagnostic with no artifact content. An unrelated artifact still uses its existing preview behavior.
5. **Normal callers and privacy checks still pass.** Exercise CLI and desktop pack creation through ledger recording. Retain the metadata-only and failed-publication checks. Replace the test that requires an eight-character filename with an assertion for the exact v2 naming rule. [Writer tests](https://github.com/coreytshaffer/TriageCore/blob/2cf4168da555d5a745d6a4e24bc77a350d86f61f/tests/test_context_budget.py#L269-L324) · [Ledger reference test](https://github.com/coreytshaffer/TriageCore/blob/2cf4168da555d5a745d6a4e24bc77a350d86f61f/tests/test_task_ledger.py#L275-L308)
