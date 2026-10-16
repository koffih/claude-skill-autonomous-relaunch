# autonomous-relaunch

A [Claude Code](https://claude.com/claude-code) skill that keeps a project moving across several sessions, for example every night, without trusting the agent to grade its own work.

[`autonomous-mode`](https://github.com/koffih/claude-skill-autonomous-mode) keeps **one** session working. This skill adds the part that one session cannot do: a small runner that starts `claude -p "/autonomous-mode"` again and again from a `plan.md`, in a dedicated git worktree and branch, and judges every session itself before starting the next.

Part of the [koffih skills catalog](https://github.com/koffih/claude-skills).

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/koffih/claude-skill-autonomous-relaunch/main/install.sh | bash
```

It also installs `autonomous-mode` when it is missing, since the runner relaunches it. Run the same command again to update. `--project` and `--uninstall` work as in the other catalog skills.

Requirements: git, Python 3.8+, Claude Code logged in, and `systemctl --user` with lingering enabled for the nightly timer.

## Use

Ask Claude in plain words ("make this project move forward on its own every night"), or run `/autonomous-relaunch /path/to/project`. The skill:

1. finds the project's check command (tests, build), or makes creating one the first task;
2. writes `plan.md` with you: ordered tasks, each with a *done when* a machine can decide, and an *out of bounds* list;
3. runs `relaunch.py setup`, which creates the worktree, the branch `autonomous/<name>` and a systemd user timer, **not enabled**;
4. runs one session by hand and reviews it with you;
5. enables the timer only when you say so.

In the morning: `/autonomous-relaunch status`, or ask what it did last night.

## What the runner checks after every session

| Check | On failure |
|---|---|
| still on the branch, history not rewritten | night stops |
| `plan.md` unchanged, by diff and by hash on disk (it belongs to the human) | night stops |
| no test file deleted | night stops |
| working tree clean: nothing uncommitted, untracked or hidden from `git status` | night stops, and the next night refuses to start until someone looks |
| no other branch or tag changed, the runner's config untouched | night stops |
| the project's check: green before and red after | night stops |
| lines removed from an existing test, check configuration changed | warning in the report |
| two sessions in a row without a work commit (progress-file-only commits do not count) | night stops: the plan needs a human |
| a session over its time limit, ending in error, or Claude unavailable | night stops |
| `Plan status: complete` in `AUTONOMOUS_PROGRESS.md` | night ends ok, unless no work was committed that night; later nights do nothing until a new plan |

A stopped night, or one with no work commit at all, exits non-zero, so `systemctl --user` shows the unit failed. The result file is written as "unfinished" before the first session, so a crash or a kill never leaves the previous night's result in place. Every night is recorded in `~/autonomous-relaunch/projects/<name>/last-night.json`, `history.jsonl` and `logs/`.

Nothing is pushed, merged or deployed. Your own working copy is never touched: the agent works in a separate worktree, and you merge the branch when you have reviewed it.

## Commands

```bash
R=~/.claude/skills/autonomous-relaunch/scripts/relaunch.py
$R setup /path/to/project --check "npm test" --sessions 3 --at 01:30 [--share .env] [--model sonnet]
$R run <name> [--sessions N]     # one night now
$R status [<name>] [--json]
$R enable <name> | disable <name>
$R remove <name>                 # timer and config gone, branch and worktree kept
```

## Limits

- Sessions use your Claude account: on a subscription they consume quota, on API billing they cost money (`--max-budget-usd` caps each session).
- The judge sees what git and your check see. A wrong feature with green tests passes it; the morning review stays human.
- The judge guards against mistakes and shortcuts, not against a hostile agent: with permissions bypassed, a session runs as your user.
- Sessions run with permission prompts bypassed by default, since nobody can answer them at night. Never share production credentials into the worktree, and never run the runner as root.

## Tests

```bash
python3 tests/test_relaunch.py
```

The runner's judge is tested with a fake `claude` command, so the tests cost no Claude session.

## License

MIT
