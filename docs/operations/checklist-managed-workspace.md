# Managed checklist review workspace on Windows

Use one private, unsynced NTFS directory under the current account’s Windows LocalAppData with a sibling private checklist store. For a store named `review-store`, use `review-store-managed` for its workspace. Keep both outside repositories and sync roots. Enroll an existing directory you control. Give its process-default owner full inheritable access and restrict access to that owner, SYSTEM, and local Administrators. Reject an enrollment if any of the three reserved output names already exists. Store the original case outside the managed workspace.

1. Enroll the workspace for a saved `docrev-v1` run.

   ```powershell
   tc checklist-review --store $store managed-init --run $run --workspace $workspace --confirm
   ```

2. Capture and apply the managed outputs from the latest eligible checkpoint. Use the token shown by the preview to confirm the exact plan. Repeat with the current human assessment to publish the reviewed outputs. Managed output without `--checkpoint` uses the working review when one is already active.

   ```powershell
   tc checklist-review --store $store managed-output --run $run --checkpoint $event
   tc checklist-review --store $store managed-output --run $run --checkpoint $event --confirm $token
   ```

   The pending review writes `review-summary.txt` and `review-pending.txt`. The human-reviewed checkpoint updates the summary, removes the pending file, and creates `review-decision.txt`. Each successful output stores exact bytes or recorded absence for all three names. A sealed checkpoint keeps its original capture.

3. Open the standalone timeline, select the sealed event, and activate **Replay checkpoint** and then **Roll back…**. Inspect the exact workspace-relative files and the saved decision and confirm the operation. Use **Working review** from the reopened run to inspect the active checkpoint. For a metadata-only preview with full hashes, use the CLI.

   ```powershell
   tc checklist-review --store $store rollback --run $run --checkpoint $event
   tc checklist-review --store $store rollback --run $run --checkpoint $event --confirm $token
   ```

If a preview reports a conflict, inspect the reported file and stop until it can be reconciled with the recorded state. After an interruption, reopen the timeline and inspect the file-operation events. Open the preview for the same operation again. It rechecks current state and reports a fresh confirmation token for remaining verified work. It keeps files already at a verified intended state. Unrecognized bytes, unsafe paths, or unexplained identities leave the operation pending. Retain the store and existing files for investigation.

Review Store records hold operation IDs, state fingerprints, and artifact links. Keep the store with the workspace for recovery. Original review events, later decisions, and linked attempts remain in the original timeline. Replay, output, and rollback use recorded review state. Resume remains the separate action that starts a new model attempt.
