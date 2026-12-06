# CR-146 — Bind TriageDesk local model traffic to loopback

## Status

Corey Shaffer accepted the implementation on November 29, 2026. GitHub merged
[PR #222](https://github.com/coreytshaffer/TriageCore/pull/222) into `main` at
[`fd2be8d`](https://github.com/coreytshaffer/TriageCore/commit/fd2be8d8311b5b43efbc256ab2921eb9d4cec669).

Daybreak reported the Medium finding on TriageCore `main` at
`6e9eebc5b6208428be440a624c5c28ccf9d33314`, scan `8a91b76`.
[Daybreak finding](https://chatgpt.com/mcp-app/connector_openai_defense_factory/open_defense_factory#/findings/raw/rf_wfr_0507e02df00a5e2ef7cf5d48939271dc58ca66a99a7dcffae92afdf8b8a91b76%3Awfo_b85b26849dbaa411bf568bb542d16585953be4b3a2419724732687ec1f35d3a1%3Aocc_7447edd515669b6f06fcc753)

## Source evidence

- TriageDesk reads supervisor and Ollama endpoint settings from the process
  environment. It probes them using direct HTTP calls and installs backends from
  the ordinary factory. CR-144 refuses HTTP redirects, while these calls still
  accept an unbound initial destination.
  [TriageDesk runtime selection](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/ui/app.py#L3457-L3655)
- Desktop dispatch passes the prompt to the model classifier before selecting a
  runner. When there is no active backend, the classifier can construct its own
  Ollama backend. Local Draft and Auto Pipeline also call the active backend
  directly.
  [Desktop classification](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/ui/app.py#L3729-L3758) ·
  [Classifier fallback](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/classifier.py#L19-L67) ·
  [Local Draft](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/ui/app.py#L3830-L3884) ·
  [Auto Pipeline](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/ui/app.py#L4234-L4277)
- Importing the sustainability module loads dotenv into the process environment.
  Worker Council creates a separate registry, whose primary and fallback
  backends also use the ordinary factory. Source inspection confirms that
  construction can issue probes. The desktop currently requests role names
  absent from the registry. The proposed factory covers registered workers
  and retains incomplete-work handling for unresolved roles.
  [Dotenv load](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/sustainability.py#L1-L13) ·
  [Desktop Council entry](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/ui/app.py#L3957-L4017) ·
  [Worker factory](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/worker_registry.py#L8-L35)

## Scope

1. Reuse CR-142's guarded local backend constructor and the existing
   `device_local_loopback.v1` profile for TriageDesk. Resolve each LM Studio
   and Ollama endpoint and model once per connection check, then bind before
   any health, inventory, discovery, classification, or generation call. Use
   numeric loopback defaults and the existing literal IPv4 and IPv6 rules.
   Give invalid configurations a bounded status. Select an independently
   bound Ollama fallback when available.
2. Use the same bound backend for each runtime's inventory and generation.
   Query LM Studio through its allowed OpenAI-compatible model list and
   Ollama through its allowed tags call. The proposed LM Studio inventory
   retains model IDs. Native-only loaded-state details may cease to appear.
3. Use deterministic classification for handoff and preview actions and
   whenever a verified local model is unavailable. For Local Draft, Auto
   Pipeline, and Council actions, allow model-assisted classification only
   with an active guarded local backend. Capture the verified backend for
   each draft or pipeline attempt and use that object for generation and
   reporting. Apply owner, route, and integrity checks before use, and rely on
   transport enforcement at every send.
4. Supply the same guarded factory to Worker Council from the desktop entry
   point. Bind each configured primary and fallback worker before its first
   probe. Treat refused workers as unavailable and retain incomplete-work
   handling when a required worker cannot run. The Council role map stays
   outside this scope.
5. Remove implicit dotenv loading from the sustainability module. Read
   provider settings and optional grid API credentials from the launch
   environment. Migrate desktop `localhost` overrides to a numeric loopback
   address. This adopts the existing governed local profile and its proxy and
   redirect restrictions.

The scope consists of desktop local model admission, its shared import
boundary, and the named checks. Governed cloud admission, broader log
redaction, and new LAN or remote-backend profiles require separate grants.

A classifier-only change would leave draft and pipeline generation outside
the guard. Reusing the existing loopback profile places all of these calls
under the same destination check and avoids introducing a new transport policy.
[Bound backend constructor](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/backends.py#L570-L626) ·
[Guarded transport](https://github.com/coreytshaffer/TriageCore/blob/6e9eebc5b6208428be440a624c5c28ccf9d33314/triage_core/destination_policy.py#L842-L874)

## Authorized writable paths

| Path | Purpose |
| --- | --- |
| `triage_core/ui/app.py` | Connect runtime selection, dispatch, and Council to guarded local backends. |
| `triage_core/ui/local_runtime.py` | Centralize desktop runtime binding, inventory, and active-backend checks. |
| `triage_core/orchestration.py` | Pass the desktop backend factory into Council construction. |
| `triage_core/worker_registry.py` | Apply the supplied factory to primary and fallback workers and report unavailable roles. |
| `triage_core/sustainability.py` | Remove implicit dotenv loading. |
| `tests/test_ui_smoke.py` | Cover runtime selection, recorded inventory, classifier fallback, draft admission, and handoff behavior. |
| `tests/test_ui_auto_pipeline.py` | Verify guarded generation and bounded refusal in Auto Pipeline. |
| `tests/test_orchestration.py` | Cover Council construction, worker fallback, and incomplete required work under the desktop factory. |
| `tests/test_sustainability.py` | Verify import does not populate a synthetic environment marker and explicit grid settings still work. |
| `docs/change/requests/CR-146-triagedesk-local-backend-binding.md` | Record the scope, authority, compatibility decisions, and verification. |

## Acceptance criteria and verification

- Recording adapters observe zero sends for refused local endpoints, including
  non-loopback destinations, hostnames, malformed URLs, and a modified
  binding. Positive cases cover the approved IPv4 and IPv6 loopback forms,
  LM Studio and Ollama selection, identifier discovery, and independently
  bound fallback. Existing proxy and 3xx refusal regressions pass.
- With no verified backend, desktop classification uses the deterministic path
  without constructing a default backend. Handoff and preview actions issue
  zero model requests. Local Draft and Auto Pipeline either send through the
  captured bound adapter or show a bounded refusal with zero sends.
- Desktop Council routes registered work only through bound workers.
  Refused primary and fallback settings cannot send model data or produce
  a successful required-worker result. Headless UI tests exercise actual
  caller wiring with synthetic input.
- A fresh process importing sustainability leaves a synthetic dotenv marker
  unset. Existing tests for grid lookups with explicit environment settings
  continue to pass.
- Run the four listed test files plus `tests/test_council_incomplete_work.py`,
  `tests/test_backends.py`, `tests/test_classifier.py`,
  `tests/test_destination_policy.py`, `tests/test_endpoint_transport_guard.py`,
  `tests/test_legacy_pipeline_local_only.py`, and
  `tests/test_qwen_cloud_routing.py`. Run full local and hosted checks and
  compare local failures against clean main at the same base. Reassess the
  Daybreak finding after an authorized merge.

## Human approval

Corey Shaffer approved the scope and authorized the ten listed paths on
November 26, 2026. That grant covered synthetic verification and publication
of the tested candidate as a draft pull request.

On November 29, Corey accepted candidate `51ad16e8dcdd8def7989c165ea1474524a087f06`
and authorized its merge into `main`. [Decision in PR #222](https://github.com/coreytshaffer/TriageCore/pull/222#implementation-acceptance-and-merge-authority)

Release and closeout require separate decisions.
