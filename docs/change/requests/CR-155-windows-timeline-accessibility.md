# CR-155 — Accessible Windows item timeline selection and evidence

## Status

The operator approved the Windows-only CHE-99 scope and authorized implementation,
NVDA verification and a draft PR for review. The verification baseline is the
published CR-151 prerelease at 869dff6. Implementation acceptance, merge, release
and closeout each require a separate decision.

## Scope

- Connect a native Windows report list and read-only evidence control to the
  existing item timeline. Use event sequence, stage and actor in one primary
  event label. Use the existing detail sections and explicit absence text.
- Preserve the navigator as the owner of selection, pinned details, linked event
  history and return anchors. Reuse accessible buttons for the evidence navigation
  path. Preserve the local store and clipboard boundary.
- Limit product changes to the Windows item timeline and native controls. Add
  focused Windows verification for event selection, evidence and navigation.

## Evidence and acceptance

On the published wheel, NVDA 2026.3.1 announced an unnamed pane for the event list
and the populated evidence pane. Windows UI Automation exposed no supported
patterns on either tested widget. A synthetic native report list announced both
event identity and actor when the primary label included sequence, stage and
actor together. A native read-only text control supported NVDA current-line
reading. See [CHE-99](https://linear.app/cherryvox/issue/CHE-99) and the
[published baseline](https://github.com/coreytshaffer/TriageCore/releases/tag/cr-151-windows-checklist-prerelease).

Verify two events with the same stage and actor, populated evidence, an explicit
evidence gap and link-and-return navigation with NVDA. Retain the focused
checklist regressions, including selection, scroll position and clipboard guards.
