# CR-147 — Generate legacy CLI task packets offline

## Status

Implementation authorized on November 29, 2026. On the same date, Corey Shaffer
accepted candidate
[`27264fbbb50c5c21c4dfaa53ce6ff744ff9c12a1`](https://github.com/coreytshaffer/TriageCore/commit/27264fbbb50c5c21c4dfaa53ce6ff744ff9c12a1)
and authorized merging [PR #224](https://github.com/coreytshaffer/TriageCore/pull/224).
It merged into `main` as
[`6e26b2477e33eb7b4246c4c051e5c295677fe6d7`](https://github.com/coreytshaffer/TriageCore/commit/6e26b2477e33eb7b4246c4c051e5c295677fe6d7).

Daybreak reported
the Medium finding in scan `040c9601` on TriageCore `main` at `fd2be8d8311b5b43efbc256ab2921eb9d4cec669`.
[Daybreak finding](https://chatgpt.com/mcp-app/connector_openai_defense_factory/open_defense_factory#/findings/raw/rf_wfr_ab747512386ff95f7df0cc6773c62b1cbb169bd49617f1cb3f45a168040c9601%3Awfo_f8c32ca1a1e1196b8ba908cd58cb55f49f6979ee210cbe9ef4d9403bebd61a4a%3Aocc_9b35dcbfde02f3cd2bd6b7a5)

## Source evidence

- The `triagecore codex-task` and `triagecore antigravity-task` commands both call
  `_create_packet` before writing a local handoff. Each then calls
  `_log_to_ledger`. Both helpers pass the raw prompt to the model-assisted
  classifier, so successful packet generation can invoke it twice.
  [Command dispatch](https://github.com/coreytshaffer/TriageCore/blob/fd2be8d8311b5b43efbc256ab2921eb9d4cec669/triage_core/cli.py#L215-L218) ·
  [Packet and ledger flow](https://github.com/coreytshaffer/TriageCore/blob/fd2be8d8311b5b43efbc256ab2921eb9d4cec669/triage_core/cli.py#L378-L460)
- Without an explicit backend, the model-assisted classifier uses the ordinary
  Ollama factory, which accepts an environment-configured endpoint. The packet
  commands already have a deterministic classifier and a local risk assessment
  available in the same module.
  [Classifier](https://github.com/coreytshaffer/TriageCore/blob/fd2be8d8311b5b43efbc256ab2921eb9d4cec669/triage_core/classifier.py#L19-L87) ·
  [Risk assessment](https://github.com/coreytshaffer/TriageCore/blob/fd2be8d8311b5b43efbc256ab2921eb9d4cec669/triage_core/classifier.py#L95-L153) ·
  [Backend factory](https://github.com/coreytshaffer/TriageCore/blob/fd2be8d8311b5b43efbc256ab2921eb9d4cec669/triage_core/backends.py#L629-L641)

## Scope

1. Use `TaskClassifier.classify_deterministic` and `DangerDetector.analyze`
   exactly once per packet. Return the packet and its category from the
   private builder. Pass that assessment into ledger and context-pack recording.
   Classification and risk recommendations finish before packet files or
   ledger events are written.
2. Keep the normal command names, flags, output locations, Markdown structure,
   and ledger event sequence. Use the same deterministic category and risk
   recommendation in the packet and ledger. Categories can differ from prior
   model-generated categories for the same prompt.
3. Treat generated packets and context packs as local, prompt-bearing
   artifacts. This scope addresses network sends during packet generation.
   Artifact-content redaction and external publication policy require
   separate review.

The alternative of retaining model-assisted classification behind a guarded
backend would add endpoint setup and a model dependency to local file
generation. The deterministic classifier already supplies the category these
commands need.

## Authorized writable paths

| Path | Purpose |
| --- | --- |
| `triage_core/cli.py` | Assess once and pass that result through both packet writers and ledger recording. |
| `tests/test_cli.py` | Exercise both real command paths with synthetic inputs and verify packet and ledger compatibility. |
| `docs/change/requests/CR-147-legacy-cli-offline-task-packets.md` | Record authorized scope and verification evidence. |

## Acceptance criteria and verification

- Exercise both commands through `cli.main` with isolated temporary output
  directories. Assert zero calls to the model-assisted classifier, backend
  factory, and HTTP transport with synthetic prompts and endpoint settings.
- Assert one deterministic classification and one risk assessment per
  command. Verify the packet title and ledger category agree, the packet
  and ledger carry matching risk and permission recommendations, and the
  context pack receives the same category. Cover an ordinary request and a
  synthetic high-risk text fixture without executing its instructions.
- Verify the Codex Markdown packet and the Antigravity `TASK.md` and
  `ACCEPTANCE_CRITERIA.md` still appear in their expected locations. Check the
  existing activity log and the five event types
  `task_created`, `task_classified`, `runner_selected`, `context_budgeted`,
  and `handoff_generated`.
- Run `tests/test_cli.py`, `tests/test_classifier.py`,
  `tests/test_handoff.py`, `tests/test_context_budget.py`,
  `tests/test_task_ledger.py`, and `tests/test_safe_taskpacket.py`.
  Run full local and hosted checks, comparing any local failures against
  the same clean base. Reassess the finding on `main` after an authorized merge.

## Human approval

Corey Shaffer approved the scope and authorized the three listed paths on
November 29, 2026. The grant covers synthetic verification and publication
of the tested candidate as a draft pull request. Implementation acceptance,
merge, release, and closeout remain separate decisions.
