# CR-154 — Operator-mediated file replacement pilot

## Decision and authority

**Status** — Software implementation accepted and merged into `main`. The witnessed physical-key trial remains deferred. Release and closeout each require a separate operator decision.

The operator chose one operator command, operator-supplied UTF-8 text for one
registered disposable target, and documentation-only recovery of spent claims.
Following the revised design and its outcome and failure tables, the operator
explicitly requested “Please implement the plan.” That request authorized
implementation. The operator later made separate software acceptance and merge
decisions, recorded below.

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
uncertainty without retry. Software qualification covers the outcome and
interruption tables, separate-process claim race, software-signed native
Windows runs, frozen synthetic baseline and full regression. The operator
deferred the separate witnessed physical-key trial on December 6, 2026.

## Software acceptance and merge

The operator accepted the software implementation at `7fef5e8` and then
separately authorized merging PR #237 at that revision. GitHub squash-merged
the PR into `main` at `09867e8`. The accepted head and the squash commit
have the same Git tree. [Software acceptance](https://github.com/coreytshaffer/TriageCore/pull/237#issuecomment-7473729858) · [PR #237](https://github.com/coreytshaffer/TriageCore/pull/237) · [Commit on main](https://github.com/coreytshaffer/TriageCore/commit/09867e8c9a7ddd4666783cbb9f5bbcfec235aa79)

- All nine PR checks passed. On Windows, Python 3.12 and 3.15 each passed all 111 mandatory pilot tests, and each software-signed assurance report matched all 12 expected outcomes. [PR CI](https://github.com/coreytshaffer/TriageCore/actions/runs/47761486915)
- The post-merge run on `main` passed all six jobs scheduled for a push. The assurance and operator-qualification jobs run only on pull requests. [Main CI](https://github.com/coreytshaffer/TriageCore/actions/runs/47763380744)
