# CR-156 — Keep Windows timeline evidence visible on first focus

## Status

The operator authorized the Windows CHE-100 implementation, verification, and a
draft pull request for review. Implementation acceptance, merge, release, and
closeout each require a separate decision.

## Scope and implementation authority

- Route native focus on the Windows item timeline's evidence edit to the
  existing page scroll helper. Use the deferred native message handling so the
  scroll runs in Tk while the edit has focus.
- Cover the first-Tab behavior in the Windows timeline regression tests.

## Evidence and acceptance

The published CR-155 Windows wheel at 0e8f56b reproduced the issue in three
trials at Largest text and the 900 × 560 logical minimum window size. The first
Tab focused the evidence edit, which began 743 pixels below the viewport.
Windows focus arrived without the Tk focus event used by the outer scroll page.
The same scroll helper revealed the pane when called for the focused evidence
host in the disposable test harness. See [CHE-100](https://linear.app/cherryvox/issue/CHE-100).

At the same text and window settings, use Tab from Back to run to select an
event, Enter to open its details, and Tab once to reach evidence. The pane and
focus ring must be visible on that first Tab. Use the keyboard to reach the final
line, then Escape to confirm the original row still holds selection and focus.
