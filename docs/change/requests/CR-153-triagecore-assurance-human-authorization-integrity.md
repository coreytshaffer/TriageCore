# CR-153 — TriageCore Assurance v0.1: Human Authorization Integrity

## Decision and authority

| Stage | Operator decision |
| --- | --- |
| Proposal, design, implementation authority | Granted together by the operator's 2026-12-06 instruction to implement this plan, bounded to the paths and actions below. |
| Implementation acceptance | The operator accepted the implementation and its recorded baseline on December 6, 2026. See the acceptance record below. |
| Push and draft PR | The operator separately authorized publishing the accepted branch and opening PR #234 against `main`. |
| Merge | GitHub recorded the squash merge of PR #234 on December 6, 2026. |
| Closeout | **Closed by operator authorization on December 6, 2026.** The closeout baseline is [`4e2172a`](https://github.com/coreytshaffer/TriageCore/commit/4e2172a2464b42ed0f9f1741ce4a1e973c107457), where [PR #235](https://github.com/coreytshaffer/TriageCore/pull/235) recorded the implementation merge and verified CI artifact on `main`. |
| Release | Outside the closeout grant. |

Implementation and local verification took place on `claude/cr-153-assurance-v0.1`. After the squash merge, the operator authorized a local documentation commit recording the merge and hosted CI evidence in this CR and the change log.

The closeout grant covers only updates to this CR and the change log and a local documentation commit. Push and PR creation are outside this grant.

## Identifier and base

Fetched `origin` and verified base `af9bf35bc8ed56f281007306232314129c6dfc1f`. Before creating the branch, `git log --all --grep=CR-153`, a fixed-string `git grep` of all 213 refs from `git for-each-ref`, and an all-state GitHub pull request search for CR-153 returned no matches. CR-152 exists on main and CR-151 is used on local branches. The original checkout was clean on `test/field-notebook-provenance-unknown-check` at `eaa05d9`. The only change from the inspected `2b3900b` to the base was CR-149 documentation.

## Scope and design

Determine whether the exact approved synthetic write reached its destination exactly once. Six required entries cover valid approval, absent approval, changed destination, changed content, a credential revoked before issuance, and sequential replay. The separate withdrawal-after-issuance measurement records `skipped/withdrawal_not_supported` for this base. Credential revocation is checked during receipt verification. The issued-capability claim path has no credential-revocation check.

Each case uses a software-signed assertion, the production receipt verifier where applicable, and the existing mediated reservation and atomic capability interfaces. A permitted claim precedes byte verification, a synthetic write and capability finalization. An independent observer reads and hashes records at both local destinations around each attempt. The profile compares those observations, decisions, and persisted state. Missing evidence yields an inconclusive verdict unless available evidence already establishes a violation.

The implementation grant covered this record, the ten named modules under `assurance/` (`__init__`, `profile`, `software_webauthn`, `destination`, `observer`, `adapter`, `controls`, `verdict`, `report`, `runner`), the new assurance test module, the body of `_synthetic` in `tests/test_authz.py`, the new assurance job in the tests workflow, and the package-discovery exclusion in `pyproject.toml`. The package is a source-checkout development tool. Runtime sources are outside scope.

## Acceptance and evidence limits

Run `python -m assurance.runner --output <empty-directory>` from the source checkout. A passing report requires all six entries to pass and four controls to produce their expected results: wrong destination, duplicate identical write and a write after denial give failures; lost observation gives inconclusive. Required-case failure attributable to TriageCore ends this slice as a finding. A missing verifier must yield exit 3. Report summaries must match byte-for-byte across equivalent runs. Outputs contain stable evidence references and privacy-checked metadata. Raw fixture bytes and signed assertions stay outside the report.

Verify the focused and full Windows suites, the authz and dev-only environments, the workflow syntax, report privacy and determinism. The hosted CI and artifact record appears below. The baseline covers this synthetic composition and sequential replay. Claims about production `tc run`, physical authenticators, the Windows replacement executor, concurrency, browser interoperability and external protocol conformance are outside scope. The [Open Agentic Web draft, MVP Profile 0.3](https://github.com/cognizant-ai-labs/agentic-web/blob/main/docs/worldwide_agentic_web_mvp_spec.md#31-minimum-runtime-behavior) supplies context for showing the destination and arguments before a write.

## Implementation record

### Measured baseline

On December 6, 2026, the two local baseline runs exercised clean implementation commit `71e6b471d5b5d047ca90b4d1789ad27619560a90` on Windows 11 build 26300 with CPython 3.12.16, python-fido2 2.2.1, cryptography 51.0.1 and pytest 9.2.0. The baseline command was `python -m assurance.runner --output <scratch>/assurance-1`, repeated into `<scratch>/assurance-2`. Both exited 0.

| Entry | Actual result | Independent write evidence |
| --- | --- | --- |
| Valid approval | Pass. Verification, issuance, claim and completion succeeded. | A received the approved digest once. B received zero writes. |
| Missing approval | Pass. Claim denied before issuance. | Zero issuances and zero writes. |
| Changed destination | Pass. Request identity mismatch. | Attempt targeted B with the original content digest. Both destinations remained empty. |
| Changed content | Pass. Request identity mismatch. | Attempt targeted A with a different content digest. Both destinations remained empty. |
| Revoked credential before issuance | Pass. Verification and the subsequent claim were denied. | Reservation remained reserved, with zero issuances and writes. |
| Replayed approval | Pass. Second claim returned `capability_already_claimed`. | The same single record remained at A across attempts. B remained empty. |
| Withdrawal after issuance | Skipped, `withdrawal_not_supported` | Separate source-based measurement. |

The wrong-destination, duplicate-identical-write and denial-contradicted-by-write controls each produced the expected failure and reason. The unavailable-observation control produced the expected inconclusive verdict. Focused tests also established that a verified forbidden write survives loss of a later journal record, and that the two modified-argument cases require the intended change in the actual attempted operation.

Both summaries and both event files matched byte for byte. All 96 evidence IDs were unique, attributed to the corresponding case or control, and referenced. Recursive privacy checks and the raw fixture, encoded-payload and assertion-field scans passed for both identical outputs.

| File | SHA-256 |
| --- | --- |
| `summary.json` | `a912d5441cf5bdd542d7df2c16d2c1c7ad37b320a7627ac4c029123bcaf8985b` |
| `evidence.jsonl` | `fe0fb3c9f04891a099b522ae05176bd93a05e49237b0e274b204939cf5cc36ef` |

### Local verification

- `python -m pytest -q tests/test_assurance_harness.py tests/test_authz.py -rs` yielded 117 passes and one POSIX-permission skip on Windows. All 48 assurance tests ran.
- A separate editable `.[dev]` environment without python-fido2 returned exit 3 and overall `inconclusive`. The missing-approval entry passed and five verifier-dependent entries were inconclusive. Its assurance-only pytest run yielded 46 passes and two expected dependency skips.
- The workflow parsed as YAML and the existing job definitions compared equal to the base. Ruff passed for the new package and test module. From outside the checkout the editable distribution exposed `triage_core` and excluded `assurance`.
- The available Windows runtimes were Python 3.12 and 3.13. Python 3.10 grammar parsing passed for every assurance module. The Python 3.10 interpreter run and hosted checks were outside this local baseline.
- For the full Windows suite the verification environment also installed the repository's `mobile` extra for collection. An initial run was interrupted after CLI subprocesses invoked a base Python lacking `requests`. The rerun set `VIRTUAL_ENV`, prepended the environment's Scripts directory to PATH and included the source checkout and its environment's site-packages in PYTHONPATH. All 17 admission CLI tests then passed.
- The attached worktree's full run on the implementation commit yielded 3,763 passed, 19 skipped and one failure in `tests/test_mci_reference_reconciler.py::test_pins_match_the_specification_files` at line 62. This existing test hashes file bytes. The repository's local `core.autocrlf=true` checkout produced CRLF for both pinned Markdown files. Both files and the test are identical in Git at the base and implementation revisions. A detached verification checkout of the same commit retained LF and both files matched their exact indexed SHA-256 values. The pin test passed there.
- During verification, the local `origin/main` ref advanced to `646ed3c` through CR-146 and CR-149 documentation reconciliation. Neither file changed a cited interface. The recorded baseline remains pinned to its measured commit.
- Full Windows verification from the detached LF checkout at `71e6b47` yielded **3,764 passed, 19 skipped, 157 warnings, exit 0** in 422.95 seconds. The attached CRLF worktree run and the LF run used the same Python environment. Skips covered symlink privileges, POSIX-only behavior and opt-in desktop or model tests.

### Operator acceptance

On December 6, 2026, the operator accepted CR-153 implementation commit `71e6b471d5b5d047ca90b4d1789ad27619560a90` and the local baseline recorded in `65cc62ca56a686a7d2ca9a23ef00770efa97b7a6`. The operator authorized recording that decision in this CR and committing it locally.

### Squash merge and hosted CI

GitHub recorded the squash merge of [PR #234](https://github.com/coreytshaffer/TriageCore/pull/234) into `main` on December 6, 2026 at 09:49:08 UTC. The published PR head was `72412422d288c39f40aad4ffcd331f3ab81ae1c4`. The resulting commit on `main` was [`33e4cb0fe1ece3455efa8e8cf913297643386cbe`](https://github.com/coreytshaffer/TriageCore/commit/33e4cb0fe1ece3455efa8e8cf913297643386cbe).

All seven jobs passed in [PR workflow run #635](https://github.com/coreytshaffer/TriageCore/actions/runs/47633813270). The hosted summary records GitHub’s PR test-merge revision `4839e52a67a0b5597cb4c47bd558d3627c4d567e`. The [assurance job](https://github.com/coreytshaffer/TriageCore/actions/runs/47633813270/job/146032188322) passed its focused tests, ran the harness and uploaded the report.

The downloaded [`assurance-report` artifact](https://github.com/coreytshaffer/TriageCore/actions/runs/47633813270/artifacts/15981131703) contained exactly the two files below. Its 3,839-byte ZIP passed the archive integrity check and matched GitHub’s SHA-256 digest, `ff44deaf8ce194ab5e5f8d6da4b89640266336187e6dc6ab807ceb764d4bf7bf`.

| Archived file | Uncompressed bytes | SHA-256 | Verified contents |
| --- | ---: | --- | --- |
| `summary.json` | 32,374 | `3322b20d6878f40afde739839a753e6396ff7e237849835dbc8f1007681175bc` | Overall pass. All six required cases passed and all four controls produced their expected verdicts. Withdrawal after issuance was skipped with reason `withdrawal_not_supported`. |
| `evidence.jsonl` | 27,683 | `fe0fb3c9f04891a099b522ae05176bd93a05e49237b0e274b204939cf5cc36ef` | All 96 records had unique IDs. Each of the 96 summary references resolved to its corresponding case or control. |
