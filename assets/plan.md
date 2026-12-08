<!-- autonomous-relaunch: blank template. Replace this whole file; the runner refuses to start while this line is here. -->
# Plan

Source of truth for the unattended sessions. Only the human edits this file.
The agent reports progress in AUTONOMOUS_PROGRESS.md, never here.

## Goal

<One or two sentences: what the project must do when this plan is finished.>

## Out of bounds

What the sessions must not do, even if it looks helpful:

- <e.g. no change to the database schema>
- <e.g. no new paid dependency or service>
- <e.g. do not touch src/billing/>

## Check

The runner runs this after every session, on its own: `<npm test | pytest -q | make check>`

## Tasks, in order

Each task says how a machine can tell it is done. "Make it better" is not a task.
Keep the `N. **Title**` form below: progress reports count the tasks by it, and the sessions
report each one as done in the table of AUTONOMOUS_PROGRESS.md under the same number.

1. **<Task>**
   Done when: <a command passes, a file exists, a page answers 200, a test covers X>.

2. **<Task>**
   Done when: <...>

3. **<Task>**
   Done when: <...>

## Notes for the agent

<Context it cannot infer from the code: decisions already taken, conventions, where things live.>
