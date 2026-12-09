# CR-158 — Restore managed review files from a checkpoint

## Status and authority

The operator approved the CR-158 proposal and authorized implementation, verification in the scoped Windows workspace, and a tested draft PR. The baseline is `715ece7`. Implementation acceptance, merge, Windows prerelease, and CHE-91 closeout are separate decisions. [CHE-91](https://linear.app/cherryvox/issue/CHE-91/restore-workflow-managed-local-files-while-preserving-the-full)

## Scope

One registered `docrev-v1` run can publish three named UTF-8 review outputs in one private Windows/NTFS workspace. Each may be absent or contain at most 64 KiB. The workspace is a sibling of the private review store, named by appending `-managed` to the store directory name. This pairing gives a physical workspace a single journal location. Enrollment requires vacant managed names.

`managed-output` records the before-state and renders the selected saved review into the managed outputs. Successful output batches seal a restorable checkpoint with verified private artifact references. Rollback previews the plan, revalidates it on confirmation, and appends durable intent before any file effects. `Working review` opens the active checkpoint after a verified outcome. The original run’s chronological decision, evidence, and linked attempts remain available.

Windows directory handles pin the workspace and its ancestors. Target mutation uses the checked file handle. A process killed during an in-place write can leave a partial file. Reconciliation treats an unrecognized state as a conflict and pauses further writes. For the gap after an effect and before its observation is saved, recovery records the observed identity, bytes or absence. That observation supplies state evidence for the retry; an applied effect is recorded only when the worker observed it.

## Acceptance

- Verify exact bytes or absence after recreating, replacing, and removing managed files. Preserve an unrelated control file and the original review history.
- Refuse stale confirmation, independently edited files, missing or corrupt capture, held target handles, unsafe aliases, and unsupported workspace permissions before touching any target.
- Verify durable intent before effects, controlled interruption, restart reconciliation, safe retry, and repeat submission of the completed operation.
- Reopen the standalone Windows timeline and verify the working checkpoint, original decisions and linked attempts, and immutable success, conflict, and recovery records.

See [managed review workspace](../../operations/checklist-managed-workspace.md) for the operator workflow.
