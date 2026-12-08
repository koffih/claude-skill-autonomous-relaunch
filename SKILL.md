---
name: autonomous-relaunch
description: "Make a project move forward on its own across several Claude Code sessions, for example every night: a runner relaunches /autonomous-mode in a dedicated git worktree and branch, from a plan.md written with the user, judges each session itself (commits, plan untouched, no test deleted, clean tree, the project's check still green) and stops the night on anything wrong. Nothing is pushed or merged. Use when the user wants work to continue while they sleep or are away for more than one session, to set up, run, check or stop such a nightly run, or to read what it did. French triggers (fais avancer ce projet tout seul la nuit, relance automatique, relanceur, travailler pendant que je dors, plusieurs sessions d affilee, boucle autonome sur un projet, qu a fait le relanceur cette nuit, arrete le relanceur)."
argument-hint: "[project path, or: status | run <name> | stop <name>]"
---

# Autonomous relaunch: several sessions, one plan, a judge that is not the agent

`/autonomous-mode` keeps one session working. This skill keeps a project moving across
many sessions: a small runner (`scripts/relaunch.py`, standard library Python) starts
`claude -p "/autonomous-mode ..."` up to N times a night, and after each session it judges
the result itself instead of trusting the agent's own report.

**Request:** $ARGUMENTS

## How a night works

1. Before the first session the runner refuses to start if the worktree is dirty, on the
   wrong branch, has no `plan.md`, or the plan is still the blank template. It runs the
   project's check once to know the starting point.
2. Each session runs `/autonomous-mode` in the project's own worktree
   (`~/autonomous-relaunch/projects/<name>/worktree`, branch `autonomous/<name>`), with
   rules appended: `plan.md` is the source of truth and is never edited by the agent, never
   push or switch branches, commit everything, report in `AUTONOMOUS_PROGRESS.md`.
3. After each session the runner checks, on its own: still on the branch, history not
   rewritten, `plan.md` unchanged (by diff and by hash on disk), no test file deleted, tree
   clean with nothing untracked or hidden from `git status`, no other branch or tag touched,
   its own `config.json` untouched, and the check command. Any violation, or a check that was
   green and is now red, **stops the night** with a non-zero exit (systemd shows it failed).
   Lines removed from an existing test, and changes to check configuration (`package.json`,
   `pytest.ini`, `Makefile`...), are reported as warnings for the morning review.
4. The night also stops on: plan complete (`Plan status: complete` in the progress file; a
   completion claimed without any work commit that night is treated as a failure), two
   sessions in a row without a work commit (a commit touching only the progress file does
   not count), a session over its time limit, a session that ends in error or Claude
   unavailable (usage limit, quota, login), or N sessions done. A night with no work commit
   at all is never reported ok.
5. Everything is written to `projects/<name>/last-night.json` (first as "unfinished", so a
   crash or a systemd kill never leaves last night's result in place), `history.jsonl` and `logs/`.

The human merges. The runner never pushes, merges or deploys, and the branch lives in a
separate worktree, so the user's own working copy is never touched.

## Setting up a project

Follow these steps in order. Do not skip step 2: a loop on a project without a check only
amplifies its mistakes.

1. **Prerequisites.** `/autonomous-mode` must be installed (`ls ~/.claude/skills/autonomous-mode`),
   the project must be a git repository, and `systemctl --user` must work with lingering on
   (`loginctl show-user $USER -p Linger`) for the timer to run while logged out.
2. **A check the runner can run.** Find the project's test or build command (`npm test`,
   `pytest -q`, `make check`, `cargo test`...) and run it once. If there is none, or it takes
   more than a few minutes, say so: the first plan task is then to create a fast check, and
   the run should not be scheduled before it exists.
3. **Write `plan.md` with the user.** Start from `assets/plan.md`. Every task needs a
   *Done when* a machine can decide (a command passes, a file exists, a route answers 200),
   and the plan needs an *Out of bounds* list (what the sessions must not do). Ask every
   clarifying question now: an unattended session will guess instead of asking. Put the
   plan at the project root, then show it and get the user's agreement.
4. **Set up:**

   ```bash
   python3 ~/.claude/skills/autonomous-relaunch/scripts/relaunch.py setup /path/to/project \
     --check "npm test" --sessions 3 --at 01:30 [--share .env --share node_modules] [--model sonnet]
   ```

   This creates the worktree and branch, copies `plan.md` there and commits it, writes the
   config and a systemd user timer **without enabling it**. Untracked things the project
   needs to run (`.env`, `.venv`, `node_modules`) are not in a fresh worktree: link them
   with `--share`, or let the first task install them.
5. **First night by hand, one session:** `relaunch.py run <name> --sessions 1`. Then read
   `relaunch.py status <name>`, the branch log (`git -C <worktree> log --stat`) and
   `AUTONOMOUS_PROGRESS.md` with the user.
6. **Enable the timer only on the user's explicit yes:** `relaunch.py enable <name>`.

## Commands

| Command | Does |
|---|---|
| `relaunch.py setup <dir> [options]` | worktree, branch, plan, config, timer written but off |
| `relaunch.py run <name> [--sessions N]` | one night now (a lock prevents two at once) |
| `relaunch.py status [<name>] [--json]` | last night, its age, stop reason, warnings, commits waiting for review, timer state; exits 1 when a night stopped or the timer is on but nothing ran for 36 h |
| `relaunch.py enable <name>` / `disable <name>` | nightly timer on or off |
| `relaunch.py remove <name>` | drop the timer and config; the branch and worktree are kept |

Hooks: after `setup` writes the config, every executable in
`$AUTONOMOUS_RELAUNCH_HOME/hooks/after-setup/` runs (sorted, `RELAUNCH_PROJECT` set), so a fleet
report such as a progress page includes the new project with no other step; a failing hook is
printed as a warning and does not undo the setup.

Setup options: `--sessions` (3), `--session-minutes` (90), `--at` (01:30), `--check`,
`--model`, `--focus` (text passed to `/autonomous-mode`, default "follow plan.md"),
`--permission-mode` (default `bypassPermissions`, since nobody can answer a prompt at
night; the worktree and the judge are the guard rails), `--max-budget-usd` (per session,
only meaningful on API billing), `--share`, `--branch`, `--base`, `--name`, `--force`.

## In the morning

When asked what happened (or "qu'a fait le relanceur"):

1. `relaunch.py status` for every project, and say plainly which nights stopped and why.
2. For a stopped night, read the session log in `logs/` and the progress file, and name the
   human decision it needs. A violation (plan edited, test deleted, dirty tree) is never
   "fixed" by relaxing the runner: look at what the agent did.
3. Show what is waiting: `git -C <repo> log --oneline HEAD..autonomous/<name>` and the diff.
   Merging is the user's call; offer to review the branch first.
4. When the plan is complete, the runner does nothing more until a new `plan.md` is
   committed on the branch (edit it in the worktree, remove the `Plan status: complete`
   line from the progress file).

## Limits to state plainly

- Each session uses the same Claude account as the user: on a subscription, three long
  sessions a night consume real quota; on API billing, they cost money. Start with few
  sessions and a cheaper `--model` when the tasks are mechanical.
- The judge sees what git and the check command see. A wrong feature with green tests
  passes it: the morning review stays human, and the warnings say where to look first.
- The judge guards against mistakes and shortcuts, not against a hostile agent: with
  permissions bypassed, a session runs as this user and could edit the runner itself.
- `bypassPermissions` means the session can run any command as this user. Do not set up a
  project whose worktree can reach production credentials (do not `--share` a production
  `.env`), and never run the runner as root.
