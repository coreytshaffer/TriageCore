# CR-154 — Operator-mediated file replacement pilot

## Decision and authority

Status: implementation requested; qualification and human acceptance pending.
The operator chose one operator command, operator-supplied UTF-8 text for one
registered disposable target, and documentation-only recovery of spent claims.
Following the revised design and its outcome and failure tables, the operator
explicitly requested “Please implement the plan.” This is the implementation
grant for this pilot. Implementation acceptance, merge, release, and closeout
each require a further human decision.

The baseline is `cd6bdc96e2edd6129b6553eb3f2353c535d4742d`. Inspection of the
request namespace and repo references at that revision, local branch names,
and GitHub issue/PR searches found no existing CR-154. CR-153 is a separate
development-only baseline. CR-OC-001D and E retain their separate scope.

## Scope and acceptance

The grant covers the exact-effect local context, operator profile and Windows
file inspection, one CLI command and orchestrator, evidence and recovery
handling, a sibling Windows assurance profile, boundary and regression tests,
CI qualification, architecture and operator documentation. Only a disposable
preconfigured Windows/NTFS target is eligible in this pilot. Tests use private
disposable fixtures. A human-present physical-key trial requires an operator,
a designated execution credential, and an eligible private pilot fixture.

Acceptance requires the installed command to enforce the displayed effect
and credential grant, support only direct approval, bind a newly reserved
request to one claim, independently observe the registered target, and report
uncertainty without retry. Verify the full outcome and interruption tables,
separate-process claim race, software-signed native Windows qualification,
the frozen synthetic baseline, full regression, and a separate witnessed
hardware run. The operator explicitly deferred physical-key qualification on
December 6. Local software-signed native results and any future hosted result
are recorded separately. Human implementation acceptance remains pending.
