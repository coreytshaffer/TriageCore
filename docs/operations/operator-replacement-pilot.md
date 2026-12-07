# Operator file replacement pilot

Use this command for one pre-existing disposable UTF-8 file under the exclusive control of the operator. The terminal displays the exact old and proposed contents before a fresh WebAuthn assertion. Use the same standard Windows account for fixture preparation and the trial. The process token's default file owner must be that account so newly created private records keep the account as owner. A different default owner stops the command before it opens the profile.

## Prepare the private fixture

1. Install the package with its `authz` extra. Under the Windows **Local AppData known folder**, prepare `TriageCore/OperatorPilot` on local, unsynced NTFS. Use two real sibling directories, `workspace` and `state`. Keep both outside repositories and sync folders. Use normal files and directories with no junctions, symbolic links or hard-link aliases.
2. Give the pilot account ownership and private access to `state`. Its allow permissions must inherit to both child files and child directories, including their descendants. Inspect the resulting ACL for existing explicit grants before provisioning any credentials. Provision an empty `state/pilot.lock` with the same private access. Keep the ledger, both SQLite stores, enrollment registry, receipts and pending-attempt information under `state`. Keep this directory dedicated to the pilot.
3. From the pilot root, run `icacls .\workspace` and inspect the permissions inherited by new files (the `(OI)` entries). Include access through group membership when identifying who can read a new child file. Record those readers for the trial. The executor writes proposed text to a temporary file that inherits these permissions, and an interrupted replacement can leave that file in the workspace. If any reader falls outside the proposal’s intended audience, correct the workspace permissions and recheck before using private content.
4. Create `workspace/target.txt` with a known original UTF-8 value. Its owner must match the default owner on the running process's Windows token. Its file DACL must be present, non-null and protected against inheritance. Provision the supported ACL **on the disposable file**. The command only checks it. Keep a separate, unchanged control file for qualification.
5. Provision the existing WebAuthn public enrollment registry in `state/authz/credentials.json`. Use the current, unrevoked enrollment belonging to the operator. Maintain revocation in this active registry. In private `state/profile.json`, use the exact field set below. Replace the illustrative IDs with the authorized execution enrollment. Use a single ASCII filename of up to 127 characters beginning with a letter or digit. The opaque target ID is limited to 128 characters. A prior task-review grant or enrollment alone cannot grant this effect.

```json
{
  "schema": "triagecore.operator_replacement_profile.v1",
  "approver_id": "operator-a",
  "credential_id": "<enrolled-base64url-credential-id>",
  "target_file_id": "pilot-file",
  "target_name": "target.txt",
  "maximum_size_bytes": 16384
}
```

## Run one replacement

Prepare a separate proposal file. Both text files must fit the configured limit (maximum 65,536 bytes), decode as UTF-8 and have different digests. In a trusted, interactive terminal run:

```powershell
tc mediated replace --proposal .\proposal.txt
```

Read the complete escaped before-and-after text, line endings, byte counts, target and digests. Decline if anything differs from the intended change. Confirm the preview and complete the designated key ceremony only for the exact displayed effect. Keep the printed request ID for investigation. A new invocation generates a fresh ID and requires its own approval.

| Exit | Meaning | Next action |
|---|---|---|
| 0 | Verified effect, matching independent read, complete evidence and clean workspace | Check the attempt summary and the control file in a qualification run. |
| 1 | The command stopped or observed an unchanged target | Read the stage and reason. Address the precondition before starting any new proposal. |
| 2 | Invalid CLI syntax | Consult `tc mediated replace --help`. |
| 3 | Reconciliation or cleanup attention | Stop using this fixture and follow the investigation below. |

Two setup failures occur before reservation. For `profile_evidence_unsafe`, check the target name, target ID and approver ID for values the ledger privacy rules reject, such as phone-number patterns. For `credential_registry_unavailable`, check that the file is readable and matches the enrollment format. Check the revocation flag and timestamp together, and verify that the designated enrollment contains a valid AAGUID and the ES256 public key produced by the enrollment command. Use the authoritative enrollment record when correcting damaged data.

## Read-only investigation

Preserve the directory and private state. Record the request, capability and attempt IDs that exist, the command's stage/reason and its exit status if observed. Inspect the reservation and claim databases read-only, the separate ledger events and the receipt reference in the private state. Compute the target digest if its registered location is safe to open. Compare it with the approved before/after digests in the pre-issuance `operator_replacement_approved_effect` event. Check its receipt digest, effect scope and plan linkage against the private receipt before using those values. Inventory candidate `.tcx-bak-*` and `.tcx-tmp-*` files just in the disposable target directory. A backup can contain the previous contents. Prefixes alone do not establish which attempt created a file.

| Last established stage | Evidence and interpretation |
|---|---|
| Reserved, process lost | The owner token existed only in memory. The reservation remains inert. |
| Confirmed human refusal | A successful owner-gated denial leaves the reservation denied. |
| Device error or receipt persistence failure | An incomplete reservation or receipt may remain. Record the actual interruption. |
| Issuance or binding interrupted | An issuing row may coexist with an unbound capability in the ledger. |
| Claim event append failed | SQLite may already show a spent claim even though the command made zero dispatches. |
| Dispatched, observation unknown or contradictory | Preserve the spent claim and all available readings. A matching final digest cannot identify which invocation caused it. |
| Marker cleanup failed | The summary's disposition describes the established effect. The linked `operator_replacement_cleanup_failed` event records exit 3. Preserve the spent claim and marker. |
| Terminal evidence or summary failed | Read the actual terminal state. A completed SQLite row can coexist with a missing event. |
| Verified contents with a retained backup | Record the established content result and the separate cleanup requirement. |

Write the operator's findings in **a separate private investigation record** under the same IDs. Preserve the original evidence. v0.1 has no lifecycle-changing recovery command. This procedure grants no authority to clear pending state, delete artifacts, finalize again, repeat the write or roll it back.

## Qualification record

Record the source revision, installed command, Windows/NTFS profile, date, session account/elevation class, exit class, expected and observed digest comparisons, unchanged control file, and cleanup result. Keep private identifiers and assertion artifacts in the pilot state. Identify software-signed native trials and human-witnessed key ceremonies separately. A witnessed key use and an enrollment AAGUID do not prove a specific device model. [Authority and evidence](../change/adr/ADR-CR-154-operator-mediated-replacement.md)
