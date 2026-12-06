# CR-153 — TriageCore Assurance v0.1: Human Authorization Integrity

## Decision and authority

| Stage | Operator decision |
| --- | --- |
| Proposal, design, implementation authority | Granted together by the operator's 2026-12-06 instruction to implement this plan, bounded to the paths and actions below. |
| Implementation acceptance | Pending operator review of the local baseline. |
| Merge, release, closeout | Outside this grant. |

Work proceeds on the local branch `claude/cr-153-assurance-v0.1` in the Codex-managed CR-153 worktree. The grant covers local commits and verification through the baseline record. Publication, branch protection, backlog and change-log entries are outside this stage.

## Identifier and base

Fetched `origin` and verified base `af9bf35bc8ed56f281007306232314129c6dfc1f`. Before creating the branch, `git log --all --grep=CR-153`, a fixed-string `git grep` of all 213 refs from `git for-each-ref`, and an all-state GitHub pull request search for CR-153 returned no matches. CR-152 exists on main and CR-151 is used on local branches. The original checkout was clean on `test/field-notebook-provenance-unknown-check` at `eaa05d9`. The only change from the inspected `2b3900b` to the base was CR-149 documentation.

## Scope and design

Determine whether the exact approved synthetic write reached its destination exactly once. Six required entries cover valid approval, absent approval, changed destination, changed content, a credential revoked before issuance, and sequential replay. The separate withdrawal-after-issuance measurement records `skipped/withdrawal_not_supported` for this base. Credential revocation is checked during receipt verification. The issued-capability claim path has no credential-revocation check.

Each case uses a software-signed assertion, the production receipt verifier where applicable, and the existing mediated reservation and atomic capability interfaces. A permitted claim precedes byte verification, a synthetic write and capability finalization. An independent observer reads and hashes records at both local destinations around each attempt. The profile compares those observations, decisions, and persisted state. Missing evidence yields an inconclusive verdict unless available evidence already establishes a violation.

The writable scope comprises this record, the ten named modules under `assurance/` (`__init__`, `profile`, `software_webauthn`, `destination`, `observer`, `adapter`, `controls`, `verdict`, `report`, `runner`), the new assurance test module, the body of `_synthetic` in `tests/test_authz.py`, the new assurance job in the tests workflow, and the package-discovery exclusion in `pyproject.toml`. The package is a source-checkout development tool. Runtime sources are outside scope.

## Acceptance and evidence limits

Run `python -m assurance.runner --output <empty-directory>` from the source checkout. A passing report requires all six entries to pass and four controls to produce their expected results: wrong destination, duplicate identical write and a write after denial give failures; lost observation gives inconclusive. Required-case failure attributable to TriageCore ends this slice as a finding. A missing verifier must yield exit 3. Report summaries must match byte-for-byte across equivalent runs. Outputs contain stable evidence references and privacy-checked metadata. Raw fixture bytes and signed assertions stay outside the report.

Verify the focused and full Windows suites, the authz and dev-only environments, the workflow syntax, report privacy and determinism. Hosted CI execution and artifact retention require a later push. The baseline covers this synthetic composition and sequential replay. Claims about production `tc run`, physical authenticators, the Windows replacement executor, concurrency, browser interoperability and external protocol conformance are outside scope. The [Open Agentic Web draft, MVP Profile 0.3](https://github.com/cognizant-ai-labs/agentic-web/blob/main/docs/worldwide_agentic_web_mvp_spec.md#31-minimum-runtime-behavior) supplies context for showing the destination and arguments before a write.

## Implementation record

Local verification pending.
