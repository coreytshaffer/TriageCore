# `tc checklist-review timeline`: action timeline (CR-139)

`tc checklist-review timeline` opens a read-only window over a CR-138 review
store. From a saved decision or a stopped run, you can open the checklist
item, step through every saved event of that run in order, open one event's
details and evidence, follow links between events, and return to the same
place. A `--list` mode prints the same rows as metadata only, without a
window.

For the saved-run checks, the operator does not need PowerShell. Double-click
**Open TriageCore Review** to open the native operator guide, which shows one
instruction at a time and brings the same timeline into its own window. See
[Open TriageCore Review](#open-triagecore-review-the-operator-guide).

## Replay a saved checkpoint and resume locally

In the standalone timeline, select a saved result, human assessment, or
attempt end and choose **Replay checkpoint**. The checkpoint view includes
the events through the selected row, the decision recorded at that point,
and verified evidence or its gap. Use **Back to full timeline** to restore
the previous selection and scroll position.

```text
tc checklist-review --store <store> timeline --run <run-id> --checkpoint <event-id>
tc checklist-review --store <store> timeline --run <run-id> --checkpoint <event-id> --list
```

**Resume…** shows the source checkpoint, frozen workflow and case, and
pinned model. Verify that Ollama is local and cloud-disabled and that the
pinned model is installed before confirming. The confirmation launches the
separate local Resume command.

```text
tc checklist-review --store <store> resume --run <run-id> --checkpoint <event-id> --confirm-local-runtime
```

Resume starts the same saved procedure at the beginning. The new attempt
records its own outcomes and links back to the selected checkpoint. After
reopening, **From checkpoint** on the new run opens the historical view,
and **Resumed attempt** on the checkpoint opens the new run. A stop after
journaling remains visible as a linked attempt. An interrupted attempt
retains the stages it saved.

## Boundary

- **Read-only.** The store is opened only with `ReviewStore.open_readonly()`
  (SQLite `mode=ro` and `PRAGMA query_only = ON`). Every run is read once when
  the command starts, and the database is closed before the window opens. The
  window shows the store as it was when opened. Reopen it to see later events.
- **Verified evidence reads.** A read-only store opens the store folder as a
  checked object and requires its database entry to be a plain file. Every
  nested artifact the window, the run list, `--list`, or a fresh viewer shows
  (definitions, templates, the case, model output, and notes) is then read
  through that opened folder: each folder and the file are opened from the
  entry their opened parent listed, their file ID and volume must match that
  entry, and each must be a plain local entry with no link, redirection, cloud
  recall, or unrecognized attribute. The artifact's digest is checked over the
  bytes read from that file, and the same bytes are shown. An artifact that is
  refused, cannot be checked, is interrupted, or changes while it is read is
  not shown and reads `evidence_missing`. These reads happen only while the
  store is open. Once a read-only store is closed, explicitly or by leaving its
  `with` block, an artifact request fails with the fixed code `store_closed`
  and opens, lists, or reads nothing.
- **Browsing and replay.** The viewer saves no settings, cache, log, export,
  or ledger entry. Inspection works with Ollama stopped.
- **Confirmed Resume.** The standalone viewer launches the separate local
  command only after explicit confirmation. That command writes the linked
  attempt into the selected review store and uses the existing loopback
  model endpoints.
- **No decisions.** The viewer has no review action. Decisions are still
  recorded only by `tc checklist-review review`. Rule, model, and policy rows
  are labelled advisory.
- **Private evidence stays in the details pane.** Case lines, the model's
  reason text, and notes appear only in the details pane, in sections marked
  "(private evidence)". Copy and cut gestures are disabled there, and its
  selection is not exported, so that text stays off the clipboard. The window
  title shows the run ID only. The preview strip, run list, run view, `--list`,
  and error messages carry metadata only.

## Open TriageCore Review: the operator guide

The operator guide (`triage_core/checklist_review_guide_tk.py`) walks through
the two saved-run checks in one native window. A local launcher, kept outside
Git next to the shortcut, supplies everything machine-specific: the candidate
pin, the case instructions, the clean-worktree check, the passive port-11434
check, and local-drive and database validation. The integrity readings use the
repository's verified reader (see
[Pause, close, and integrity](#pause-close-and-integrity)).

### Starting it

Double-click **Open TriageCore Review**. The shortcut runs, with no console:

| Field | Value |
| --- | --- |
| Target | `<staging-dir>\CR-138-merge-review\venv\Scripts\pythonw.exe -E -s -B "<staging-dir>\CR-139-read-only-checks.py"` |
| Start in | `<candidate-checkout>` |

The shortcut carries no store path, run ID, or credentials. The launcher
imports `triage_core` only from the pinned checkout and stops with a fixed
message if it cannot confirm that origin. If Tk cannot open a window, a fixed
Windows message box says so (`timeline_display_unavailable`). Nothing is
printed, because `pythonw` has no console.

The first screen shows the candidate's short ID, **Choose review folder**, and
**Close**. It opens after the candidate pin and clean-worktree check passes.

### Choosing the review folder

**Choose review folder** opens a folder list inside the same window. It lists
the home folder and every local fixed, removable, or RAM drive; network drives
are left out. A folder that holds `checklist_review.sqlite3` reads
`review folder (checklist_review.sqlite3)`. Hidden folders, such as those
under `AppData`, are listed with `hidden` and can be chosen.

The guide never follows a symbolic link, junction, or other Windows reparse
point. It reads each entry's own directory-entry metadata (on Windows, with
`FindFirstFileExW`), which reports the entry's attributes and reparse tag
without opening or resolving its target. Python's `os.lstat` is not used for
this, because on Windows it lets the system resolve some kinds of reparse
point. An entry is refused if it is a reparse point of any kind, is offline or
a recall-on-access cloud file, carries an attribute the guide does not
recognize, or its metadata cannot be read. The guide checks the drive, every
parent folder, and the folder itself before it opens, marks, or chooses the
folder, and the review database file's own entry before calling it a review
folder. A linked folder is listed with `link: unavailable`, a folder refused
for its other attributes with `not a plain local folder: unavailable`, one
whose entry cannot be read with `cannot be checked: unavailable`, and a
starting folder that is a link or not on a local drive with
`not a local folder or a link: unavailable`. None of them can be opened or
chosen; choosing one shows
`Select a folder on a local drive that is not a link, junction, or shortcut.`

A folder with more than 500 sub-folders shows the first 500 and then a
**Show more folders** row. Its label gives the next rows' positions in the
whole folder and the folder's total, for example
`Show more folders (501 to 1000 of 1001)` and then
`Show more folders (1001 to 1001 of 1001)`. After the last page there is no
such row. Enter, Space, or a click on that row shows the next folders in the
same order and moves focus to the first of them. Showing more folders never
chooses one. Before a later page is shown, the guide checks the parent folder
and each of that page's entries again; a row that changed in the meantime is
shown as unavailable and its database file is never read, and if the parent
folder itself changed, the list reads `(this folder can no longer be opened)`.

| Key | Action |
| --- | --- |
| Up, Down | Move between folders |
| Home, End, Page Up, Page Down | Move to the first or last row shown, or by a page |
| Right | Open the focused folder, or move into it |
| Left | Close the folder, or move to its parent |
| Enter (or keypad Enter) | Choose the focused folder (same as **Use this folder**); on **Show more folders**, show the next folders |
| Space | On **Show more folders**, show the next folders |
| Escape | Cancel (same as **Cancel**) |

A folder that is not on a local drive or has no review database stays in the
list with `Select the local folder containing checklist_review.sqlite3.`
**Cancel** before a folder is chosen pauses: nothing is opened and no check
starts. The list is forgotten when you leave it. The guide keeps no
recent-folder list, and once a folder is chosen the window does not show its
path.

The chosen folder is checked the same way again before every store read:
before the launcher's own validation when a check starts, before the action
timeline, the run list, or a fresh viewer opens, inside the fresh viewer
immediately before it loads the store, and during both integrity readings
(see [Pause, close, and integrity](#pause-close-and-integrity)). If a parent
folder or the review database file has changed in the meantime, the check
stops with the fixed reason and nothing reads the store.

A fresh viewer repeats the check itself before it loads the store. If the
folder is an ordinary local folder with no review database file, the viewer
reports `store_missing`. If the folder or its database entry is refused (a
link, a redirected or cloud file, or an unrecognized attribute) or cannot be
checked, it reports `store_unreadable`. In both cases its whole answer is
`{"ready": false, "error": "<code>"}`, with no path, and it exits with code
`1` without loading the store. The guide shows that the launch did not open,
and the restart step stays unverified.

### Running a check

**Select a check** offers the DC-02 correction check and the DC-03
preflight-stop check. Starting a check, opening the action timeline, opening
the run list, and opening a fresh viewer each first run, in the background:

1. the candidate pin and clean-worktree check,
2. the passive check that nothing listens on port 11434 (it never connects
   to Ollama or stops it), and
3. the local-drive and database validation of the chosen folder.

If any of them does not pass, the window shows the fixed reason, for example
`Port 11434 is listening. Quit Ollama, then check again.`, with **Check
again** and **Pause**. Nothing opens until the checks pass. Starting a check
then takes its **before** reading of the folder.

Each step shows `Step n of N`, the instruction, the saved run ID, your recorded
result, and **Your progress** for every step. The buttons are:

| Button | Action |
| --- | --- |
| **Open action timeline** | Shows the saved run in this window, at the run view. Returning later keeps your place. |
| **Open run list** | (DC-03 later run) Shows the separate, unfiltered run list in this window. |
| **Reopen in a fresh process** | (Restart steps) Opens the run in a new viewer process. See [Restart check](#restart-check). |
| **Record observation** | Records this step's result. |
| **Previous step**, **Next step** | Move between steps. On the last step, **Finish check** ends the check. |
| **Pause check** | Ends this attempt now and completes the integrity comparison. |

While the timeline is shown, the toolbar offers **Back to guide**, which
returns to the same check, step, recorded results, and the button that opened
the timeline, and **Record observation**. Everything in
[Using the window](#using-the-window) applies to the timeline shown here.

### Recording results

Each step has three explicit choices, **Passed**, **Failed**, and **Not
tested**. None is preselected, and **Save result** without a choice shows
`Choose one result before saving.` A step that was never saved reads
`Not recorded (unverified)` in the handback. Results are held in memory only.
They never append a checklist decision.

- **Restart** steps offer **Passed** only after the latest fresh viewer launch
  opened and closed during this attempt. See [Restart check](#restart-check).
- The **Later DC-03** step adds **Verified absent**. **Passed** (present and
  separate) and **Verified absent** become available only after **Open run
  list** has shown the run list.

### Restart check

**Reopen in a fresh process** is the only restart check. A recreated window
does not count. The guide starts a new viewer process from the same candidate
checkout on the same store and run, at the text size you chose. The store,
run, and size travel on the viewer's standard input, not its command line.
The guide hides while the new viewer is the one visible window. Inspect the
run there, then close that viewer; the guide returns to the same step and
**Reopen in a fresh process** has focus.

The step records the launch as opened only if the new viewer reported a process
ID different from the guide's and from any earlier viewer, the carried size,
the same run, and an import from the candidate checkout, and then closed
normally. If the guide accepts the open viewer and its shutdown then fails,
the step reads `Fresh viewer launch n opened but did not close cleanly`.
A launch that fails before the guide accepts it reads `did not open`.
In either case, **Passed** stays unavailable for that launch.

Launches are numbered from 1 within each check. Each **Reopen in a fresh
process** starts a new launch and makes **Passed** unavailable at once, even if
an earlier launch succeeded and even if the launch is then stopped by a check
that does not pass. Only that latest launch, opening and closing normally with
a new process ID, makes **Passed** available again, and you still choose it
yourself. Messages from an earlier viewer are ignored. A **Passed** you saved
before a retry is kept and reads, in the step, the progress list, and the
handback, for example `Passed (fresh viewer launch 1)`, naming the launch it
was based on. When a later launch opens and closes, **Record observation**
starts with no choice selected for that launch and notes the saved result.
**Save result** without a choice, **Back to step**, and Escape keep the saved
result and its launch. Only choosing a result and saving it records it for
the later launch, for example `Passed (fresh viewer launch 2)`.

### Pause, close, and integrity

Each check compares the review folder's files before and after: relative
names, sizes, modification times, and SHA-256 digests, all in memory. The
comparison runs once when the check finishes, when you pause it, or when you
close the window during it. The result reads `no differences`,
`differences found`, or `incomplete (the after reading did not complete)`, and
anything other than `no differences` is shown as an error.

Both readings use the repository's verified reader
(`checklist_review_readonly.read_manifest`). The launcher still supplies its
`read_integrity` callback, but the guide no longer calls it. Before each
reading, the guide checks the folder and its database file as it does before
every store read.

Each reading has two passes. The hashing pass reads every file. The inventory
pass then lists every file in the folder and its sub-folders again, from newly
opened folders, and fixes the relative names the reading must account for.
Each pass records the volume and file ID of the review folder it opened, and
the two must be the same folder. If the passes opened different folders, or
the folder's identity cannot be established, the reading fails. Both passes
must find the database file that the read-only store opens, as a plain file,
under the same stored spelling, and the hashing pass must have a complete row
for it.

File names are the names Windows stores and lists, kept exactly. Two files
whose names differ only in a way that a case or Unicode folding would merge,
such as `Maße.txt` and `Masse.txt`, stay two rows, each with its own SHA-256.
The database file is found the way the store finds it. If the folder lists
`checklist_review.sqlite3` exactly, that is the file. Otherwise Windows
resolves the name by its own case-insensitive rules, and the result must be
one file of the same listing. A database stored as `CHECKLIST_REVIEW.SQLITE3`
is therefore the database the store opens, and its row keeps that spelling.

The reader opens the review folder, each folder below it, and each file as an
object whose identity is checked. Each child is opened from the entry its
opened parent listed, and its file ID and volume must match that entry. Its
final path must match, and it must be a plain local entry with no link,
redirection, cloud recall, or unrecognized attribute. A refused entry, or one
whose identity cannot be checked, stops the reading before that entry is
listed or its contents are read. A folder listing that names the same file
twice, with an identical name, is refused before any file in it is read, so a
repeated name cannot be read twice and counted once. The size, modification time, and SHA-256 come
from the opened file itself. The reading fails if the bytes read do not match
the file's size or the file changes while it is read.

The reading must return exactly the listed relative names, each with a
whole-number size and modification time and a complete lowercase SHA-256. A
missing, extra, or renamed row, or an unfinished digest, fails the reading, so
two incomplete readings never compare as `no differences`. A file added or
removed after the reading passed its folder but before that listing also
fails the reading.

A failed **before** reading stops the check from starting and shows its reason
with **Check again** and **Pause**. A failed **after** reading reports
`incomplete (the after reading did not complete)` and keeps your recorded
results. The handback page shows the same reason after that result. The shared
handback block keeps the single `Store integrity:` line. Each reason is fixed
text with no path, and it says how far the reading got:

| Reason shown | When |
| --- | --- |
| `The integrity reading met a link, a redirected or cloud file, or an entry that could not be checked, and stopped before reading it.` | The hashing pass refused an entry before reading any of its content. The entry was a link, a redirection, a cloud file, or an entry whose identity could not be checked, its folder listing repeated a name, or the database file could not be tied to one plain file of the listing. |
| `The integrity reading was interrupted part way through reading a file, so the reading is incomplete.` | A read failed after the reader began reading a verified file's content, whether or not any bytes had been delivered. |
| `The integrity reading read a file but could not confirm that it stayed the same while it was read, so the reading is incomplete.` | A file was read to the end, but the final consistency check failed. The byte count, size, modification time, or file ID did not match afterwards, or could not be read again. |
| `The integrity reading read the review folder but could not confirm the result with a second listing of the same folder, so the reading is incomplete.` | The inventory pass could not list the folder, met a refused entry or a repeated name, could not tie the database file to one plain file, or opened a different folder. This reason also applies when the reading did not record which folder it read, or when the two passes found the database file under different spellings. |
| `The integrity reading did not return one complete result for every file in the review folder.` | A row was missing, extra, or renamed, or a digest was unfinished. The reading may also have stopped part way for another reason. |
| `The integrity reading did not find checklist_review.sqlite3 in the review folder.` | One or both passes did not find the database file that the store opens, under any stored spelling, as a plain file in its listing of the folder. |

While the after reading runs, **Pause** is unavailable and closing the window
does not close it: the page says the guide closes only after you see the
result. Your recorded results are kept. When the handback appears, close the
window or select **Close** to close the guide.

### Handback

The handback page shows a read-only block like this. It contains only the
candidate and run IDs, explicitly confirmed event IDs, per-step results, and
integrity. It never contains the folder path, case text, model text, or notes.

```text
--- CR-139 handback ---
Candidate <full candidate SHA>
DC-02 requested run 62866263-2842-4e85-acd2-2e681fadb0fa (attempt 1, finished)
Step 1 Saved human decision: Passed
...
Step 1 confirmed ID 59430e1f-50e2-4c8f-8d5f-54c9088d73ff
Store integrity: no differences
--- End handback ---
```

An event ID is listed as confirmed only when its step was recorded **Passed**.
Each attempt of a check is listed. The guide never touches the clipboard
itself; you may select the block and copy it.

## Text size, targets, and keyboard

Both the guide and the standalone timeline start every independent session at
**Larger** and offer **Text size**: **Large**, **Larger**, or **Largest**, with
22, 26, and 30 logical pixels of body text at 100% display scale. The size is
shared in memory between the guide and the timeline in its window, and a fresh
viewer opened by the restart check carries it. It is not saved.

The windows are DPI-aware, so they scale with the Windows display setting. List
rows, buttons, and choices are at least `max(56, 2.7 x body size)` logical
pixels high (about 59, 70, and 81). Keyboard focus is a 4-logical-pixel blue
ring. At the 900 x 560 minimum window size, button rows wrap and the page
scrolls, so every control and the complete evidence stay reachable at Largest.
Changing the size keeps the focused row, the preview, and any pinned details.

| Key | Action |
| --- | --- |
| Tab, Shift+Tab | Move through the size selector, the guide's controls or folder list, the timeline list, the details links, **Back**, and **Close details** in order. Disabled controls are skipped. |
| Enter, keypad Enter, Space | Activate the focused button or choice once |
| Down on **Text size** | Open the size list; then Up, Down, and Enter choose, and Escape keeps the current size |
| Escape | Close details in the timeline; leave the folder list or the result choices |
| Alt+Left | Back, in the timeline |

The mouse wheel scrolls a list or text pane under the pointer, and the page
elsewhere. A pointer that has not moved never takes the preview from the
keyboard, even when scrolling, a resize, or a size change moves another row
under it.

## Commands

The installed `tc` command and `python -m triage_core.tc_cli` are equivalent.
On Windows, use the second form when `tc` is not on `PATH`.

```text
tc checklist-review --store <private-dir> timeline [--run <run-id>] [--item <item-id>] [--event <event-id>] [--list]
```

```powershell
python -m triage_core.tc_cli checklist-review --store <private-dir> timeline
python -m triage_core.tc_cli checklist-review --store <private-dir> timeline --run <run-id>
python -m triage_core.tc_cli checklist-review --store <private-dir> timeline --run <run-id> --item revision-approval
python -m triage_core.tc_cli checklist-review --store <private-dir> timeline --run <run-id> --item revision-approval --event <event-id>
python -m triage_core.tc_cli checklist-review --store <private-dir> timeline --run <run-id> --item revision-approval --list
```

| Options | Opens |
| --- | --- |
| none | The run list, with the first run focused |
| `--run` | The run view: the saved decision and the item list |
| `--run --item` | The item's timeline, focused on the effective human event, else the policy result, else the last event before the attempt ended |
| `--run --item --event` | The item's timeline with that event focused and previewed. Details stay closed until you open them. |
| `--list` with any of the above | No window. Prints run summaries, or one run's facts, saved decision, items, and every row with links, using metadata only |

`--item` requires `--run`, and `--event` requires `--run` and `--item`.
Otherwise the command prints a usage error and exits with `2`.

### Exit codes and errors

| Code | Meaning |
| --- | --- |
| `0` | The window closed normally, or `--list` printed. |
| `1` | Error, printed on stderr as `tc: error: checklist-review timeline: <code>`. Nothing was written. |
| `2` | Command-line usage error. |

| Code | Cause |
| --- | --- |
| `store_missing` | The directory has no review store. None is created. |
| `store_unreadable` | The database cannot be read, or `--run` names a run whose saved events cannot be read as a run, for example one whose first event is not its attempt start. |
| `store_schema_unsupported` | The store is not a schema `1` `triagecore.checklist_review` store. |
| `run_unknown` | `--run` names no run in this store. |
| `item_unknown` | `--item` names no item of this run. |
| `timeline_event_unknown` | `--event` names no event of this run, including an event from another run. |
| `timeline_display_unavailable` | `tkinter` cannot be imported, or Tk cannot open a display. `--list` still works. |

Each error is one line on stderr with an empty stdout. For example, `--run`
naming a run that cannot be read prints, in both window and `--list` modes:

```text
tc: error: checklist-review timeline: store_unreadable
```

One unreadable run does not block the others. The run list, with or without
`--list`, marks only that run as `unreadable (store_unreadable)`, exits `0`,
and every other run still opens.

If an action fails while the window is open, the window prints a single line,
`tc: error: checklist-review timeline: <code>`, and stays open. A recognized
error keeps its code from the table above. Any other failure reads
`timeline_display_unavailable`. The line never includes the error's type,
message, a path, or a traceback.

## Using the window

### Run list and run view

The run list shows each run's ID, creation time, origin and label, case ID,
attempt status, reason, and stage, and the saved decision's source and
finding. Live runs, recorded runs, and repeat attempts on one case are
separate rows. Press Enter or double-click to open the focused run, or select
**Open run**. A run whose saved events cannot be read as a run shows
`unreadable (store_unreadable)` in the list. Opening it keeps you on the run
list and shows `Cannot open: store_unreadable` below it.

The run view shows the run's facts and its saved decision from
`project_run().overall`:

- a human decision, with its finding, disposition, revision, assessments, and
  event ID. **Based on** opens the timeline at the event the decision targets,
  with its details open.
- a policy result, with review available. **Policy result** opens that row's
  details, which link to the rule and model rows.
- `none`, with the attempt's status, reason, and stage.

An interrupted run, whose attempt never saved an attempt end, reads
`Attempt: incomplete  reason none  stage none` and `Stages reached: unknown`.
Its decision reads `none (attempt incomplete, reason none, stage none)`. Every
event it did save, such as the attempt start, rule result, and model
preflight, keeps its ID and order in the timeline and can be inspected.
`--list` prints the same summary.

Open the item (`revision-approval`) with Enter, a double-click, or
**Open item timeline**.

### Timeline

Every saved event of the run is a row, in `seq` order. Run-level events
(attempt start, model preflight, model request, attempt end) have their own
rows and event IDs. Each row shows its sequence number, time, scope, category,
stage, actor, outcome, and full event ID as text. The row whose details are
open is marked `▶` and shown in bold.

| Input | Preview | Open details | Close details |
| --- | --- | --- | --- |
| Pointer | Hover over a row. Focus does not move. Leaving the list returns the preview to the focused row. A pointer that has not moved does not change the preview. | Click | **Close details** |
| Keyboard | Tab into the list to preview the focused row. Up, Down, Home, End, Page Up, and Page Down move focus and the preview. | Enter or keypad Enter | Escape |
| Touch | The focused row is previewed. | Tap (Windows click binding, unverified, see D5) | Tap **Close details** |

While details are open, hovering or moving focus changes only the preview
strip. The details pane keeps the event you opened until you open another row
or follow a link.

Links in the details pane (**Based on**, **Supersedes**, **Superseded by**,
**Rule result**, **Model result**) focus the linked row, scroll it into view,
and show its details. **Back (previous details)** returns along that chain.
**Close details** or Escape ends the chain and returns focus and scroll to the
row where the details were first opened.

The standalone window has the same **Text size** selector as the operator
guide and starts at **Larger**. See
[Text size, targets, and keyboard](#text-size-targets-and-keyboard).

**Back to run** (or Alt+Left) returns to the run view with the same item
focused. **Back to runs** (or Alt+Left again) returns to the run list with the
same run focused. Entering through `--item`, `--event`, or **Based on** gives
the same Back path.

### Details and evidence gaps

Every details pane shows the run ID, event ID, sequence number, time, and the
command that reopens the timeline on this row, with the `<store>`
placeholder.

| Event | Shows |
| --- | --- |
| Attempt start | Origin, label, `refers_to`, definition, runtime confirmation, case digest, size, and status |
| Rule result | Finding, reason code, deciding step, citations, gaps; the work-product header and the whole controlling register from the recorded case, with cited lines marked `[cited]` |
| Model preflight | Status, saved reason, identity source; expected tag and digest; observed tag and digest, or `none observed` |
| Model request | Settings sent, message count, request and case digests, request artifact status |
| Model result | Finding, parse result, citations; the work-product header and whole register in source order, independent of the model's citations; rows matching the Document ID; register rows the model did not cite; the model's reason labelled as model text |
| Policy result | Rule and model findings, agreement, evidence status, and links to the rule and model rows |
| Attempt end | Status, reason, stage, and each stage as `reached` or `not reached` |
| Human assessment | Finding, disposition, assessments, reason code, record kind, `current` or `superseded`, cited lines, the private note, and links to the target and any superseded or superseding events |

A missing or altered artifact shows `evidence_missing` or
`evidence_digest_mismatch`. A case that was never stored shows `not_stored`,
and a stored case that cannot be parsed shows `verified, unparsed (<code>)`.
Event IDs, statuses, links, and the saved decision stay visible. These
statuses come from the same `_load_case` and `_artifact_status` checks that
`show --evidence` uses. A record key that is absent reads `unknown`, and the
run still opens with every saved row and link. For example, a policy result
saved without its evidence assessment shows `evidence unknown` in its row, its
details, and the saved decision. An attempt end saved without its stage history
shows `Stages reached: unknown`, and each stage reads `unknown` rather than
`reached` or `not reached`. An event kind this viewer does not recognize
appears as a generic row with its raw step, kind, status, and reason code.

## Offline verification

These checks use disposable fixture stores built from the pinned CR-138 case
and recorded-reply fixtures with a model stub that performs no I/O. They never
open a private store.

```powershell
python -m pytest -q -rs tests/test_checklist_review_guide_tk.py tests/test_checklist_review_timeline_tk.py tests/test_checklist_review_timeline.py
python -m pytest -q tests/test_checklist_review.py tests/test_checklist_review_store.py tests/test_checklist_review_local.py tests/test_checklist_review_cli.py
python -m pytest -q
```

The window tests in `tests/test_checklist_review_guide_tk.py` and
`tests/test_checklist_review_timeline_tk.py` skip with a recorded reason when
`tkinter` cannot be imported or Tk cannot open a display, as on the Ubuntu CI
job. The keyboard checks also skip if the test window cannot take keyboard
focus from the desktop. `-rs` prints skip reasons. Record the Windows display
resolution and scale with the results, because target sizes are checked in
physical pixels at that scale.

The guide tests drive the real guide, folder list, mounted timeline, and fresh
viewer process through an injected fixture plan. Its review folder is one
disposable store holding TL-02S, TL-03S, and TL-03OK, and its guards are test
doubles that can be made to block. They cover the cold start at Larger, a
blocked start and blocked case guards with **Check again** and **Pause**, Tk
being unavailable, the keyboard-only folder list, the pointer route and the
keyboard-only route through both checks, size changes in both directions, the
stationary pointer, Largest at the minimum window, two genuine restarts with
new process IDs, four kinds of failed viewer launch, and the integrity
comparison on finish, pause, and close, including a mismatch and an incomplete
reading. Keypad Enter is checked as Tk 8.6 on Windows delivers it: `Return`
with the extended-key state.

The read-path fixtures run both integrity readings with the launcher's
`OperatorHooks` shape, through the verified reader. Some replace the low-level
open, identity, listing, and read calls with test doubles. These show that a
changed, linked, cloud, or unverifiable folder or file is never listed or
read. They also show that an omitted row, a wrong name, or an unfinished
digest fails the reading before or after a check, and that the guide, the run
list, `--list`, and a fresh viewer read nested evidence only through verified
files. A fresh viewer given a folder with no database file reports
`store_missing`, and one given a refused entry reports `store_unreadable`.

Further fixtures, also run with the launcher's hook shape, record which folder
each pass of each reading opened. On an ordinary disposable store, both passes
of every reading open the same folder. An unchanged store reads
`no differences`, and a deliberate benign change reads `differences found`.
The following conditions block a before reading with the reason in the table
above, and make an after reading `incomplete` with that reason and the
recorded results kept:

- the database file missing from both passes;
- a repeated file name in either pass;
- an inventory of a different folder, or of a folder whose identity cannot be
  read;
- a reading that records no folder;
- a file refused before any byte is read;
- a read that fails after 2 bytes;
- a file that changes while it is read.

Two Windows filename fixtures use the same disposable store. In the first,
`Maße.txt` and `Masse.txt` hold different bytes, and Windows lists two files
with distinct file IDs. The read-only store opens, and each pass of each
reading keeps both names, with one row and its own SHA-256 for each file.
An unchanged store reads `no differences`, and a benign edit to one of the
two files reads `differences found`. A genuinely repeated `Maße.txt` entry in
the hashing pass or the inventory pass still fails that pass. In the second,
the database is stored as `CHECKLIST_REVIEW.SQLITE3`, and
`checklist_review.sqlite3` names the same file. The read-only store opens it,
and both passes find it and keep its stored spelling. With either spelling, a
database missing from the hashing pass, the inventory pass, or both, a
database entry that cannot be verified or looked up, and passes that opened
different folders still block a before reading and make an after reading
`incomplete` with the recorded results kept.

A closed read-only store, closed explicitly or by leaving its `with` block,
refuses an artifact request with `store_closed`. That request makes no
pathname or verified artifact I/O. Open read-only and writable stores still
read normally.

The clipboard check is isolated from the system clipboard. Inside the test's
own Tk interpreter, it replaces Tk's `clipboard` command with a test-owned
store and restores the command before the interpreter closes. Setup, the copy
and cut gestures, the assertions, and teardown all use that store. The check
first confirms that an ordinary Tk text widget copies fixture text into it,
then that the viewer's copy and cut gestures leave a fixture sentinel there
unchanged. It never reads or writes the operator's system clipboard.

## Operator checks on the saved runs

Corey runs these checks on the candidate build, against the private store
Corey selected. No agent receives the store path or opens the store. Record
only the run and event IDs, pass or fail for each step, and the integrity
comparison result. Never record paths, case text, model text, or notes.

The usual route is the operator guide: double-click **Open TriageCore
Review**, choose the review folder, and select DC-02 or DC-03. The guide shows
the steps below one at a time, runs the port-11434 and pin checks before each
opening, takes the before and after readings, and shows the handback. Its
restart steps use **Reopen in a fresh process**, and the later DC-03 step uses
**Open run list**. The PowerShell procedure that follows remains available
and checks the same things.

### Before each check

1. Quit Ollama. Then confirm that nothing listens on port 11434. This prints
   nothing when the port is free:

   ```powershell
   Get-NetTCPConnection -LocalPort 11434 -State Listen -ErrorAction SilentlyContinue
   ```

2. Set the store path in this PowerShell session only, then record its listing
   in memory:

   ```powershell
   $store = "<private-dir>"
   $before = Get-ChildItem -LiteralPath $store -Recurse -File | Sort-Object FullName | ForEach-Object { "{0}|{1}|{2}|{3}" -f $_.FullName.Substring($store.Length), $_.Length, $_.LastWriteTimeUtc.Ticks, (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash }
   ```

### DC-02: original result and correction

```powershell
python -m triage_core.tc_cli checklist-review --store $store timeline --run 62866263-2842-4e85-acd2-2e681fadb0fa
```

1. In the run view, verify the saved human decision from
   `59430e1f-50e2-4c8f-8d5f-54c9088d73ff`: finding `insufficient evidence`,
   explanation revised, label `correct`, evidence `unsupported`.
2. Select **Based on** and verify that the details show model event
   `9f6d72ff-c281-40ee-9e33-2e5e4dcf3a79`. Close the details, then select
   **Back to run**. Confirm that `revision-approval` is focused, then open it.
3. Preview the model row by hovering and by keyboard focus. Open its details
   by click and, in a separate pass, by Enter. Verify `WP.L02` and `WP.L03` in
   the work-product header, the whole controlling register with no
   `EQ-INV-07` row in `S1.L03` to `S1.L05`, and the original explanation
   labelled as model text. Rule, model, and policy rows each show
   `insufficient evidence`.
4. With the model details open, preview the human row. The pane stays on the
   model event. Close once with **Close** and once with Escape. Each time,
   focus and scroll return to the model row.
5. Open human review `59430e1f-…`. Verify that it keeps the finding, marks the
   evidence `unsupported`, links to `9f6d72ff-…` through **Based on**, and
   shows the note. Close the details and select **Back to run**. Confirm that
   `revision-approval` is focused.
6. Close the window and run the command again. Open the item and verify the
   same rows, IDs, and human-to-model link. To compare the rows as text
   without writing a file:

   ```powershell
   $first = python -m triage_core.tc_cli checklist-review --store $store timeline --run 62866263-2842-4e85-acd2-2e681fadb0fa --item revision-approval --list
   $second = python -m triage_core.tc_cli checklist-review --store $store timeline --run 62866263-2842-4e85-acd2-2e681fadb0fa --item revision-approval --list
   Compare-Object $first $second
   ```

7. On Windows touch hardware, repeat open and **Close** with taps and verify
   focus and scroll restoration. Record the result under D5.

### DC-03: preflight stop

```powershell
python -m triage_core.tc_cli checklist-review --store $store timeline --run a64e0a30-08ba-43e6-acc1-658575f309c9
```

1. The saved decision reads `none`. The attempt stopped at `preflight` with
   `tags_invalid_response`, and no human review was saved.
2. Open `revision-approval`. The timeline shows attempt start, rule result,
   model preflight `fb285f67-2399-496c-8784-351a742292e5`, and attempt end,
   with the preflight row focused. Open the rule row and inspect its `match`
   and its `WP.L02`, `WP.L03`, and `S1.L04` evidence.
3. Open the preflight row. Verify the saved reason `tags_invalid_response`,
   the expected model tag and digest, and `none observed` for the observed
   tag and digest. Open the attempt end row and verify that Model request,
   Model result, and Policy result read `not reached`.
4. Close the window, run the command again, and verify the same saved event
   sequence and stop.
5. If the store contains `4d16a147-b49b-4ce4-b3ff-fd2f620f8618`, start the
   command without `--run` and verify that the later successful DC-03 run
   appears as a separate row in the run list.

### After each check

Recompute the listing and compare it with the one from before. This prints
nothing when the store is unchanged. Record only "no differences".

```powershell
$after = Get-ChildItem -LiteralPath $store -Recurse -File | Sort-Object FullName | ForEach-Object { "{0}|{1}|{2}|{3}" -f $_.FullName.Substring($store.Length), $_.Length, $_.LastWriteTimeUtc.Ticks, (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash }
Compare-Object $before $after
```

### Recording

| Check | Record |
| --- | --- |
| DC-02 steps 1–6 | Run and event IDs, pass or fail per step |
| DC-02 step 7 (touch) | Pass, fail, or unverified. Touch stays unverified until a device check or an explicit waiver from Corey, recorded separately from passed checks (D5). |
| DC-03 steps 1–5 | Run and event IDs, pass or fail per step, and whether `4d16a147-…` was present |
| Integrity | "no differences" for each check, or the fact that differences appeared |

## Limitations

- The store records no reviewer identity, so human rows read "Human
  reviewer".
- Tk exposes limited UI Automation on Windows, so screen-reader support is not
  claimed. Touch activation, closing details by tap, and touch scrolling are
  unverified pending D5. The scrollbars and the Page keys are the scrolling
  controls.
- The windows are system-DPI-aware. They size themselves for the display that
  is primary when they start; moving one to a monitor with a different scale
  lets Windows scale it.
- Buttons and result choices are drawn as Tk labels, because Tk 8.6 on Windows
  does not paint a classic button's focus ring. They follow Tk's keyboard
  traversal and activation rules described above.
- The window shows the store as it was when opened. Reopen it to see events
  appended later. In the operator guide, **Open run list** and **Reopen in a
  fresh process** each read the store again.
- The operator guide's results, size, and folder choice last only until it
  closes.
- The integrity readings and every nested artifact read go through opened,
  identity-checked folders and files, as described above. Three limits remain.
  SQLite opens the database file by pathname, using the stored name of the
  database entry, after the store folder has been opened and that entry
  checked as a plain file. The folder chooser and
  the folder check before each store read still use each entry's own metadata
  by pathname; they decide whether to proceed and never read contents. On
  POSIX systems, which these checks do not target, folders above the store
  folder are not bound and there is no final-path check. On Windows, a store
  path given in 8.3 short-name form does not match its final path and is
  refused. The two passes of an integrity reading open the review folder
  separately. They are bound to each other by the folder's volume and file
  ID, not by one handle held across both passes.
- `tkinter` is an optional, default-on component of the Windows CPython
  installer. Without it, the window fails closed with
  `timeline_display_unavailable`, and `--list` still works.

## Restore a managed workspace

For eligible Windows checkpoints, Roll back previews and restores registered
review outputs after confirmation. Use Working review on the reopened run to
inspect the restored state. The full timeline retains managed-file outcomes
and the original review history. [Managed workspace setup and recovery](checklist-managed-workspace.md)
