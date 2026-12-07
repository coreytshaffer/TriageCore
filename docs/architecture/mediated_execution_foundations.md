# Mediated Execution Foundations

## Status and Verification Basis

CR-154 composes the existing libraries in one local operator command. The original
foundation census at `6d585268` established the contracts independently. The pilot
builds on the CR-153 baseline at `cd6bdc9`.

## Claim supported

A designated operator can approve one proposed UTF-8 replacement of a registered
disposable NTFS file. The command obtains fresh user-verified authorization, then
uses the existing reservation, claim and Windows replacement mechanisms. A post-write
reader independently opens the registered target. The evidence attributes observations
to their source and can leave a spent claim unresolved.

```mermaid
flowchart LR
    A[Operator preview] --> B[Verified WebAuthn receipt]
    B --> C[Reserved one-use issuance]
    C --> D[Evidenced atomic claim]
    D --> E[Windows replacement]
    E --> F[Independent target reading]
    F --> G[Determinate lifecycle or unresolved claim]
    G --> H[Joined evidence summary]
```

## Foundation Responsibilities

### Exact effect contract

`build_authorized_effect` verifies UTF-8 as a gate without normalization, exact proposed
byte length, and the expected post-content digest. `AuthorizedContentEffect` retains only
metadata and digests. `build_client_request`, `build_plan_linkage`, and
`capability_binding_fields` verify that the effect, request, connection, task, and decision
describe one transition before projecting capability bindings.

### Atomic request reservation

`RequestReservationStore` owns client-request uniqueness, broker-connection binding, the
one-shot right to start issuance, and binding exactly one capability to exactly one request.
Its lifecycle is:

```text
reserved → issuing → authorized
        \→ denied
```

`mediated_issue_capability` verifies the effect/request/linkage/receipt binding, wins
`reserved → issuing`, then calls `issue_capability`, then binds the issued capability. If
issuance or binding fails, the reservation never returns to `reserved`.

`mediated_claim_capability` verifies an authorized reservation and matching capability
before delegating to the atomic claim function. It does not make direct capability callers
subject to reservation policy.

### Atomic capability lifecycle

`CapabilityClaimStore` owns atomic claim ownership and terminal state. See
[Human Authorization and Atomic Capability Lifecycle](human_authorization_lifecycle.md).

### Constrained replacement

`execute_replacement` performs an isolated, process-local, single-file Windows replacement
with strict preconditions and post-verification. It imports no authority or store module.
See [Constrained Replacement Sequence](constrained_replacement_sequence.md).

## Operator orchestration

`triage_core/operator_replacement.py` owns the claim-and-dispatch sequence. The
private profile supplies a frozen target registry, a fail-fast lock and a restart
marker. The executor and observation records are written separately before any
terminal decision. A summary joins the records and the actual capability state.
The [outcome table](../change/adr/ADR-CR-154-operator-mediated-replacement.md) and
[read-only recovery procedure](../operations/operator-replacement-pilot.md) cover
partial failures, retained backups and ambiguous results.

## Authority Separation

| Component | Owns | Does not own |
| --- | --- | --- |
| `AuthorizedContentEffect` | Pure description and digest of one exact content transition | File resolution, authority, persistence, or execution |
| `RequestReservationStore` | Request ownership, replay/reuse classification, one-shot issuance gate, capability binding | Human identity, broker authenticity, execution occurrence |
| `CapabilityClaimStore` | Atomic execution claimant and lifecycle | Effect correctness or filesystem mutation |
| `execute_replacement` | One bounded filesystem mechanism and verified result | Human authorization, request reservation, capability claim, ledger writing |

## Authoritative Sources Verified

- `triage_core/mediated_effect.py`: `AuthorizedContentEffect`,
  `build_authorized_effect`, `build_client_request`, `build_plan_linkage`,
  `assert_linkage_binds`, `capability_binding_fields`
- `triage_core/request_reservation.py`: `RequestReservationStore`,
  `mediated_issue_capability`, `mediated_claim_capability`
- `triage_core/capability_claims.py`: `CapabilityClaimStore`
- `triage_core/authz.py`: `issue_capability`, `claim_capability`,
  `finalize_capability`
- `triage_core/mediated_executor.py`: `execute_replacement`
- `triage_core/mediated_executor_win32.py`
- `tests/test_mediated_effect.py`, `tests/test_request_reservation.py`,
  `tests/test_capability_claims.py`, and `tests/test_mediated_executor.py`

## Non-Claims

- The integrated claim covers the operator command and its documented operating profile.
- No claim that `tc run` uses any mediated foundation.
- No claim that an authorized reservation automatically claims a capability.
- No claim that a claimed capability automatically invokes or finalizes an executor.
- No claim that `execute_replacement` verifies human authority or writes ledger evidence.
- No claim that process-local executor locking provides cross-process exclusion.
