# CR-157 — Offline checkpoint replay and linked resume

## Status and authority

The operator approved CR-157 and authorized implementation, verification, and
a tested draft PR. Resume starts a new attempt from the beginning.
Implementation acceptance, merge, release, and closeout are separate
decisions. [CHE-90](https://linear.app/cherryvox/issue/CHE-90)

The accepted baseline is the CR-156 Windows prerelease at 8393fed. The scope
covers the checklist review store, local runner, CLI, timeline projections,
standalone timeline controls, their focused tests, and the timeline runbook.
Managed-file restoration is CHE-91.

## Replay and Resume

Replay identifies a checkpoint by its source run and committed event IDs.
The ordered prefix through that event determines the checklist state, saved
decision, and evidence available for inspection. Eligible events are rule,
model and policy results, human assessments, and attempt end records. The
existing verified read-only store supplies artifacts. Unavailable evidence
keeps its explicit gap indicator.

A separate confirmation starts Resume through the local checklist command.
The new attempt uses the original sealed case, workflow definition, templates,
and pinned model settings. It records a versioned source reference in its
start event in the same transaction as the child run. Local model preflight
occurs after journaling. Each fresh attempt accumulates its own results and
human assessments. The original attempt and all its later events remain
available. Both sides of the link can be inspected after reopening the store.

## Acceptance criteria

- Replay before and after human decisions, stopped attempts, and an evidence
  gap. Verify the cutoff, saved decision, zero network attempts, and unchanged
  store contents.
- Confirm one fresh Resume. Verify durable lineage before model preflight,
  independent results, and preservation of the original run and artifacts.
  Check cancellation, invalid checkpoint and input, unavailable model, and
  interruption after journaling.
- In a fresh Windows viewer, follow the saved links in both directions.
  Verify that Back to full timeline restores selection and scroll position.
