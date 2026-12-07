# ADR-CR-154 — Direct operator approval for one file replacement

**Status** — Implementation decision for the CR-154 pilot. Operational acceptance requires the qualification record and a separate human decision.

## Decision

The operator supplies a proposal file to `tc mediated replace`. A per-account execution profile maps one target ID to one pre-existing UTF-8 file on local NTFS and grants one credential to one approver. The trusted terminal presents both exact contents and digests before the key ceremony. The challenge binds the profile digest, fresh local invocation nonce, request, decision and exact effect. The v1 local context occupies its own hash domain. The legacy connection-binding field carries the local nonce; the command supplies no authenticated broker identity. A new reservation owner token is required for every ceremony. The token stays in memory.

CR-140 established private per-account configuration, credential grants and a recheck after display. CR-154 uses a separate execution grant. The signed user-verification flag, enrolled identity, credential ID and current grant all matter. Credential and grant checks immediately preceding claim detect withdrawal visible at that point. Later withdrawal remains outside the pilot's guarantee.

## Enforcement and evidence

The operator controls the account, terminal, authenticator choice and workspace. The host, clock and terminal are trusted. The operator is the sole writer to the target and its ancestors during a trial. A holder of the same OS account can modify files outside this command. The display is where the operator reviews the bytes. The key signs the request digest. The independent reader runs as separate code in the same process and can detect disagreements with the executor. Hardware model identification requires separate evidence; qualification reports physical use as witnessed and may record the enrollment AAGUID privately.

Private state requires account-owned files. The pilot checks that the process token would assign that same owner to newly created records before opening the profile. A nonblocking Windows handle serializes pilot commands using this profile. SQLite owns single-use claim state. A private pending-attempt record survives normal process termination so starting another command cannot resume or repeat an unresolved effect. The reservation, claim database, file replacement and JSONL writes use separate commits. The JSONL writer appends without an explicit fsync. Power-loss atomicity across those media is outside the evidence. No recovery token is written to disk.

Before issuance, the approved-effect event preserves the registered relative target, pre/post digests and the signed context/linkage needed to investigate a crash before readback. The executor report, independent observation and terminal state retain their own meanings. An attempt summary joins their IDs. File contents, proposal paths, native artifact names and assertion material stay out of ledger payloads. The full assertion is confined to the existing private receipt store.

| Executor and observer | Lifecycle decision | CLI status |
|---|---|---|
| Verified replacement and observed post-digest, all evidence complete | Completed | 0 |
| Refusal or no attempt and observed pre-digest, all evidence complete | Failed if claimed | 1 |
| Possible replacement, missing observation, or contradictory observations | Keep the spent claim | 3 |
| Established outcome with retained backup or temporary artifact | Record the established effect | 3, cleanup attention |
| Claim, terminal or evidence persistence fails | Preserve the actual stored state | 3, evidence incomplete |

Pre-dispatch validation and a busy lock stop the command with status 1. Parser errors use 2. A terminated process supplies no exit status. Independent observation alone cannot establish causation or count identical writes. The assurance profile counts both dispatches and native calls.

## Alternatives and limits

A broker and restricted agent account would establish an OS boundary for an untrusted caller. CR-OC-001D owns that future work. A fixed scripted demonstration would omit the main operator decision, which is reviewing supplied text. The chosen pilot accepts bounded text for one preconfigured disposable file. A future live shadow reviewer could evaluate proposals in memory while retaining verdicts only. This pilot grants no model execution authority.

[Change request](../requests/CR-154-operator-mediated-replacement.md) · [Operator procedure](../../operations/operator-replacement-pilot.md) · [CR-140 authority design](ADR-CR-140-task-review-authority.md)
