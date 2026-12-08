#!/usr/bin/env python3
"""autonomous-relaunch: run /autonomous-mode again and again on one project.

One "night" is up to N headless Claude Code sessions, one after the other, in a
dedicated git worktree on a dedicated branch. After every session the runner,
not the agent, judges what happened: did it commit, did it touch plan.md, did
it delete a test, is the tree clean, does the project's own check still pass.
Anything wrong stops the night. Nothing is ever pushed or merged: the human
reviews the branch in the morning and merges what is good.

    relaunch.py setup <project_dir> [options]   prepare a project (no timer yet)
    relaunch.py run <name> [--sessions N]       run one night now
    relaunch.py status [<name>] [--json]        what happened last time
    relaunch.py enable <name> | disable <name>  start or stop the nightly timer
    relaunch.py remove <name>                   drop the timer and the config (keeps the work)

Standard library only. State lives in $AUTONOMOUS_RELAUNCH_HOME
(default ~/autonomous-relaunch).
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.environ.get("AUTONOMOUS_RELAUNCH_HOME", Path.home() / "autonomous-relaunch")).expanduser()
SCRIPT = Path(__file__).resolve()
SKILL_DIR = SCRIPT.parent.parent
PLAN = "plan.md"
PROGRESS = "AUTONOMOUS_PROGRESS.md"
TEMPLATE_MARK = "autonomous-relaunch: blank template"
DONE_LINE = re.compile(r"^\s*Plan status:\s*complete\s*$", re.I | re.M)
# Answers that mean "Claude cannot work right now": no point in a second session.
UNAVAILABLE = re.compile(r"usage limit|rate limit|limit reached|quota|credit balance|overloaded|"
                         r"authentication|not logged in|invalid api key|/login", re.I)
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|specs?|testing|e2e|cypress|playwright)(/|$)"
                       r"|(^|/)tests?_[^/]*$|(^|/)tests?\.[^/]+$|[_.-](test|tests|spec)\.[^/]+$"
                       r"|(^|/)conftest\.py$", re.I)
# FooTest.java, BarTests.cs, BazSpec.kt: case matters, or latest.py and contest.py would match.
TEST_CLASS = re.compile(r"[a-z0-9](Test|Tests|Spec|IT)\.[A-Za-z]+$")


def is_test(path: str) -> bool:
    return bool(TEST_PATH.search(path) or TEST_CLASS.search(path))
# Files that decide what "the check passes" means: loosening them is how a check gets gamed.
CHECK_FILES = re.compile(r"(^|/)(Makefile|package\.json|pytest\.ini|tox\.ini|setup\.cfg|pyproject\.toml|"
                         r"conftest\.py|noxfile\.py|(jest|vitest|karma|playwright|cypress)\.config\.[a-z]+|"
                         r"\.eslintrc[^/]*|tsconfig[^/]*\.json|phpunit\.xml[^/]*|Cargo\.toml|go\.mod)$")
CHECK_MINUTES = 10
UNIT_PREFIX = "autonomous-relaunch-"
LOG_TAIL = 2000


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def die(msg: str, code: int = 1):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def git(cwd, *args, check=True) -> str:
    # core.fsmonitor is emptied: a hook set in the repo config must not run inside the judge.
    r = subprocess.run(["git", "-c", "core.fsmonitor=", "-C", str(cwd), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def project_dir(name: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name):
        die(f"invalid name {name!r}: lowercase letters, digits, dot, dash, underscore")
    return HOME / "projects" / name


def load_config(name: str) -> dict:
    p = project_dir(name) / "config.json"
    try:
        return json.loads(p.read_text())
    except OSError:
        die(f"no project named {name!r} (looked for {p}); run setup first")


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    tmp.replace(path)


def find_claude() -> str:
    found = shutil.which("claude") or next(
        (str(p) for p in (Path.home() / ".local/bin/claude", Path("/usr/local/bin/claude")) if p.exists()), None)
    if not found:
        die("the claude command was not found in PATH or ~/.local/bin")
    return found


# ---------------------------------------------------------------- setup

def cmd_setup(a) -> None:
    repo = Path(a.project).expanduser().resolve()
    if not (repo / ".git").exists():
        die(f"{repo} is not the root of a git repository")
    name = a.name or re.sub(r"[^a-z0-9._-]+", "-", repo.name.lower()).strip("-")
    pdir = project_dir(name)
    if (pdir / "config.json").exists() and not a.force:
        die(f"{name!r} is already set up ({pdir}); use --force to rewrite its config")
    branch = a.branch or f"autonomous/{name}"
    wt = pdir / "worktree"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "logs").mkdir(exist_ok=True)

    if not wt.exists():
        exists = subprocess.run(["git", "-C", str(repo), "show-ref", "--verify", "--quiet",
                                 f"refs/heads/{branch}"]).returncode == 0
        if exists:
            git(repo, "worktree", "add", str(wt), branch)
        else:
            git(repo, "worktree", "add", "-b", branch, str(wt), a.base or "HEAD")
        print(f"worktree:  {wt} on branch {branch}")
    else:
        current = git(wt, "rev-parse", "--abbrev-ref", "HEAD")
        if current != branch:
            die(f"{wt} exists but is on {current}, not {branch}")
        print(f"worktree:  {wt} (already there)")

    for rel in a.share:
        src, dst = repo / rel, wt / rel
        if not src.exists():
            die(f"--share {rel}: {src} does not exist")
        if dst.is_symlink() or dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(src)
        print(f"shared:    {rel} -> {src}")

    plan = wt / PLAN
    if not plan.exists():
        source = repo / PLAN if (repo / PLAN).exists() else SKILL_DIR / "assets" / PLAN
        shutil.copyfile(source, plan)
        git(wt, "add", PLAN)
        git(wt, "commit", "-q", "-m", "Add plan for autonomous relaunch")
        origin = "copied from the project" if source.parent == repo else "template, to fill in"
        print(f"plan:      {plan} ({origin}, committed on {branch})")

    cfg = {
        "name": name, "repo": str(repo), "worktree": str(wt), "branch": branch,
        "sessions": a.sessions, "session_minutes": a.session_minutes, "at": a.at,
        "check": a.check, "model": a.model, "focus": a.focus,
        "permission_mode": a.permission_mode, "max_budget_usd": a.max_budget_usd,
        "share": a.share, "created": now(),
    }
    write_json(pdir / "config.json", cfg)
    write_units(cfg)
    run_hooks("after-setup", name)
    if not a.check:
        print("warning:   no --check given: the runner will only judge git-level rules, "
              "not whether the project still works")
    print(f"config:    {pdir / 'config.json'}")
    print(f"timer:     written, NOT enabled. Try one night by hand first:")
    print(f"           {SCRIPT} run {name} --sessions 1")
    print(f"           then: {SCRIPT} enable {name}")


def run_hooks(event: str, name: str) -> None:
    """Run every executable in $AUTONOMOUS_RELAUNCH_HOME/hooks/<event>/ (sorted), for example a
    fleet progress report that must include a new project without anyone asking. A failing hook
    is reported loudly but does not undo the setup."""
    d = HOME / "hooks" / event
    if not d.is_dir():
        return
    env = dict(os.environ, AUTONOMOUS_RELAUNCH_HOME=str(HOME), RELAUNCH_PROJECT=name, RELAUNCH_EVENT=event)
    try:
        hooks = sorted(d.iterdir())
    except OSError as e:
        print(f"warning:   hooks/{event} unreadable, no hook run: {e}", file=sys.stderr)
        return
    for h in hooks:
        if h.name.startswith("."):
            continue
        if not (h.is_file() and os.access(h, os.X_OK)):
            print(f"warning:   hook {event}/{h.name} skipped: not an executable file (broken link or no chmod +x)",
                  file=sys.stderr)
            continue
        try:
            r = subprocess.run([str(h)], capture_output=True, text=True, timeout=300, env=env, cwd=HOME)
            rc, out = r.returncode, (r.stdout + r.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            rc, out = -1, str(e)
        if rc == 0:
            print(f"hook:      {event}/{h.name} ok")
        else:
            print(f"warning:   hook {event}/{h.name} failed (exit {rc}): {out[-300:]}", file=sys.stderr)


def unit_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"


def write_units(cfg: dict) -> None:
    d = unit_dir()
    d.mkdir(parents=True, exist_ok=True)
    name = cfg["name"]
    budget_min = cfg["sessions"] * (cfg["session_minutes"] + CHECK_MINUTES + 5) + CHECK_MINUTES + 15
    path = os.pathsep.join(dict.fromkeys([str(Path(find_claude()).parent), str(Path.home() / ".local/bin"),
                                          "/usr/local/bin", "/usr/bin", "/bin"]))
    (d / f"{UNIT_PREFIX}{name}.service").write_text(f"""[Unit]
Description=autonomous-relaunch night for {name}

[Service]
Type=oneshot
WorkingDirectory={HOME}
Environment=PATH={path}
Environment=AUTONOMOUS_RELAUNCH_HOME={HOME}
ExecStart={sys.executable} {SCRIPT} run {name}
TimeoutStartSec={budget_min}min
""")
    hh, mm = cfg["at"].split(":")
    (d / f"{UNIT_PREFIX}{name}.timer").write_text(f"""[Unit]
Description=Nightly autonomous-relaunch for {name}

[Timer]
OnCalendar=*-*-* {int(hh):02d}:{int(mm):02d}:00
Persistent=false

[Install]
WantedBy=timers.target
""")
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)


def systemctl(*args) -> int:
    r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
    if r.returncode:
        print(r.stderr.strip(), file=sys.stderr)
    return r.returncode


def cmd_enable(a) -> None:
    load_config(a.name)
    sys.exit(systemctl("enable", "--now", f"{UNIT_PREFIX}{a.name}.timer"))


def cmd_disable(a) -> None:
    load_config(a.name)
    sys.exit(systemctl("disable", "--now", f"{UNIT_PREFIX}{a.name}.timer"))


def cmd_remove(a) -> None:
    cfg = load_config(a.name)
    systemctl("disable", "--now", f"{UNIT_PREFIX}{a.name}.timer")
    for suffix in (".service", ".timer"):
        (unit_dir() / f"{UNIT_PREFIX}{a.name}{suffix}").unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    (project_dir(a.name) / "config.json").unlink()
    print(f"timer and config removed. The work is kept: branch {cfg['branch']}, worktree {cfg['worktree']}.")
    print(f"To drop the worktree once merged: git -C {cfg['repo']} worktree remove {cfg['worktree']}")


# ---------------------------------------------------------------- one night

def relay_prompt(cfg: dict, i: int, n: int) -> str:
    check = cfg["check"] or "(no check command configured)"
    return f"""You are session {i} of at most {n} in an unattended night run by autonomous-relaunch.
Nobody will answer a question until morning: never ask, never wait. Record any blocker in {PROGRESS}
with the decision needed, then continue with work that does not depend on it.

Rules of this run, checked by the runner after you finish:
- {PLAN} at the repository root is the source of truth for what to do and in what order. Read it,
  then {PROGRESS} if it exists, and continue from there. Never edit {PLAN}: it belongs to the human.
  Editing it stops the night.
- Stay on branch {cfg['branch']}. Do not switch branches, touch other branches or tags, push, merge,
  rebase, open pull requests or deploy. Do not change git configuration. A human reviews this branch
  in the morning.
- Never delete or weaken a test, and never loosen the check's configuration, to make a check pass.
  A deleted test file stops the night; edits to existing tests and check files are reported.
- Commit every coherent unit of work. Before you end: commit everything (leave the working tree
  clean), and update {PROGRESS} with what was done, what is blocked and the next logical action.
- Keep progress measurable by a machine: {PROGRESS} holds one table with a header row
  `| Task | State | Proof |` and one row per numbered task of {PLAN}, starting with its number
  (`| 3. Title | done | command that proves it |`); write `done` in State only once its "Done when"
  holds. Commit each finished task's report with the subject `Journal: task <N> done`.
- When every task of {PLAN} is done and verified, add the exact line `Plan status: complete`
  to {PROGRESS} and commit it. Do not add that line otherwise.
- After you finish, the runner runs `{check}` on its own. If it passed before your session and
  fails after, the night stops. Run it yourself before you end.
"""


def sha(path: Path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def git_state(wt: Path, cfg: dict) -> dict:
    refs = git(wt, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()
    own = f"refs/heads/{cfg['branch']} "
    return {
        "head": git(wt, "rev-parse", "HEAD"),
        "branch": git(wt, "rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": git(wt, "-c", "status.showUntrackedFiles=all", "status", "--porcelain"),
        # Index flags other than H (assume-unchanged, skip-worktree) hide edits from git status.
        "hidden": [l[2:] for l in git(wt, "ls-files", "-v").splitlines() if l[:1] not in ("H", "")],
        "other_refs": sorted(r for r in refs if not r.startswith(own) and not r.startswith("refs/remotes/")),
        "remotes": sorted(r for r in refs if r.startswith("refs/remotes/")),
        "plan_sha": sha(wt / PLAN),
    }


def run_group(cmd, cwd, timeout, shell=False):
    """Run a command in its own process group, so a timeout kills its children too.

    Returns (exit code or None on timeout, stdout, stderr)."""
    p = subprocess.Popen(cmd, cwd=cwd, shell=shell, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out, err
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            out, err = p.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            out, err = "", "output lost: pipes still held after the kill"
        return None, out or "", err or ""


def run_check(cfg: dict, wt: Path, logf: Path):
    if not cfg["check"]:
        return None
    code, out, err = run_group(cfg["check"], wt, CHECK_MINUTES * 60, shell=True)
    logf.write_text(((out + err) if code is not None else f"check timed out after {CHECK_MINUTES} min\n"
                     + out + err)[-20000:])
    return code == 0


def run_session(cfg: dict, wt: Path, i: int, n: int, logf: Path) -> dict:
    focus = cfg["focus"] or f"follow {PLAN}"
    cmd = [find_claude(), "-p", f"/autonomous-mode {focus}", "--output-format", "json",
           "--append-system-prompt", relay_prompt(cfg, i, n)]
    if cfg["permission_mode"] == "bypassPermissions":
        cmd.append("--dangerously-skip-permissions")
    else:
        cmd += ["--permission-mode", cfg["permission_mode"]]
    if cfg["model"]:
        cmd += ["--model", cfg["model"]]
    if cfg.get("max_budget_usd"):
        cmd += ["--max-budget-usd", str(cfg["max_budget_usd"])]
    started = time.monotonic()
    code, stdout, stderr = run_group(cmd, wt, cfg["session_minutes"] * 60)
    logf.write_text(json.dumps({"cmd": cmd[:3] + ["..."], "exit": code, "stdout": stdout[-200000:],
                                "stderr": stderr[-20000:]}, ensure_ascii=False))
    out = {"exit": code, "timed_out": code is None, "minutes": round((time.monotonic() - started) / 60, 1)}
    try:
        res = json.loads(stdout)
        if not isinstance(res, dict):
            raise ValueError("not an object")
        subtype = res.get("subtype")
        out.update(turns=res.get("num_turns"), cost_usd=res.get("total_cost_usd"), subtype=subtype,
                   result=str(res.get("result") or "")[-LOG_TAIL:],
                   is_error=bool(res.get("is_error")) or code not in (0, None)
                   or (subtype is not None and subtype != "success"))
    except ValueError:
        out.update(is_error=True, result=(stdout or stderr or f"no output, exit {code}")[-LOG_TAIL:])
    return out


def changed(wt: Path, before: str, after: str, flt: str) -> list:
    raw = git(wt, "diff", "--no-renames", f"--diff-filter={flt}", "--name-only", "-z", before, after)
    return [f for f in raw.split("\0") if f]


def judge(cfg: dict, wt: Path, start: dict, before: dict, after: dict, check_before, check_after) -> dict:
    """What the runner itself sees after a session. Never trusts the agent's report."""
    v, w = [], []
    if after["branch"] != cfg["branch"]:
        v.append(f"worktree left on {after['branch']} instead of {cfg['branch']}")
        return {"commits": 0, "work_commits": 0, "violations": v, "warnings": w}
    b, a = before["head"], after["head"]
    if subprocess.run(["git", "-C", str(wt), "merge-base", "--is-ancestor", b, a]).returncode != 0:
        v.append(f"history rewritten ({b[:12]}..{a[:12]} is not a fast-forward)")
        return {"commits": 0, "work_commits": 0, "violations": v, "warnings": w}
    commits = int(git(wt, "rev-list", "--count", f"{b}..{a}"))
    touched = changed(wt, b, a, "ACDMRT")
    work = [f for f in touched if f != PROGRESS]
    if PLAN in touched or after["plan_sha"] != start["plan_sha"]:
        v.append(f"{PLAN} was modified during the session")
    deleted = [f for f in changed(wt, b, a, "D") if is_test(f)]
    if deleted:
        v.append("test files deleted: " + ", ".join(deleted[:5]))
    if after["dirty"]:
        v.append("uncommitted or untracked files left in the worktree: "
                 + ", ".join(l[3:] for l in after["dirty"].splitlines()[:5]))
    if after["hidden"]:
        v.append("files hidden from git status (assume-unchanged or skip-worktree): "
                 + ", ".join(after["hidden"][:5]))
    if after["other_refs"] != before["other_refs"]:
        v.append("other branches or tags were changed during the session")
    if sha(project_dir(cfg["name"]) / "config.json") != start["config_sha"]:
        v.append("the runner's config.json was changed during the session")
    if check_before is True and check_after is False:
        v.append(f"check `{cfg['check']}` passed before the session and fails after it")
    if after["remotes"] != before["remotes"]:
        w.append("remote-tracking refs changed during the session (fetch or push)")
    # Adding tests is normal; removing lines from an existing test is how assertions get weakened.
    for line in git(wt, "diff", "--no-renames", "--numstat", "--diff-filter=M", b, a).splitlines():
        added, removed, path = line.split("\t", 2)
        if is_test(path) and removed not in ("0", "-"):
            w.append(f"lines removed from existing test {path}: review it")
    loosened = [f for f in touched if CHECK_FILES.search(f)]
    if loosened:
        w.append("check configuration changed, review it: " + ", ".join(loosened[:5]))
    return {"commits": commits, "work_commits": len(work) and commits, "violations": v, "warnings": w}


def plan_complete(wt: Path) -> bool:
    try:
        return bool(DONE_LINE.search((wt / PROGRESS).read_text(errors="replace")))
    except OSError:
        return False


class Terminated(Exception):
    pass


def _on_sigterm(signum, frame):
    raise Terminated()


def cmd_run(a) -> None:
    cfg = load_config(a.name)
    pdir = project_dir(a.name)
    wt = Path(cfg["worktree"])
    n = a.sessions or cfg["sessions"]
    if n < 1:
        die("--sessions must be at least 1")
    lock = open(pdir / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # Not ok: two nights overlapping means one is hung or the timer is too frequent.
        print(f"{a.name}: another night still holds the lock ({pdir / 'lock'}), not starting", file=sys.stderr)
        sys.exit(1)
    signal.signal(signal.SIGTERM, _on_sigterm)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    logs = pdir / "logs"
    logs.mkdir(exist_ok=True)
    night = {"project": a.name, "started": now(), "finished": None, "sessions": [], "commits": 0,
             "work_commits": 0, "stop": "unfinished: the runner died before writing a result", "ok": False,
             "check_start": None, "check_end": None, "warnings": [], "logs": f"{logs}/{stamp}-*"}
    # Written first, so a crash or a kill leaves "unfinished" instead of last night's result.
    write_json(pdir / "last-night.json", night)
    done = False

    def finish(stop: str, ok: bool):
        nonlocal done
        done = True
        night.update(stop=stop, ok=ok, finished=now())
        write_json(pdir / "last-night.json", night)
        with open(pdir / "history.jsonl", "a") as h:
            h.write(json.dumps(night, ensure_ascii=False) + "\n")
        print(f"{a.name}: {night['commits']} commit(s) in {len(night['sessions'])} session(s), "
              f"{'ok' if ok else 'STOPPED'}: {stop}")
        sys.exit(0 if ok else 1)

    try:
        if not wt.exists():
            finish(f"worktree {wt} is missing", False)
        start = git_state(wt, cfg)
        start["config_sha"] = sha(pdir / "config.json")
        night["started_head"] = start["head"]
        if start["branch"] != cfg["branch"]:
            finish(f"worktree is on {start['branch']}, expected {cfg['branch']}", False)
        if start["dirty"] or start["hidden"]:
            finish("worktree has uncommitted, untracked or hidden changes: look before the next night", False)
        if not (wt / PLAN).exists():
            finish(f"no {PLAN} in the worktree", False)
        if TEMPLATE_MARK in (wt / PLAN).read_text(errors="replace"):
            finish(f"{PLAN} is still the blank template: write the plan first", False)
        if plan_complete(wt):
            finish(f"{PROGRESS} says the plan is complete: nothing to do until a new plan "
                   "(the timer can be disabled)", True)
        if not cfg["check"]:
            night["warnings"].append("no check command: only git-level rules are judged")
        check = run_check(cfg, wt, logs / f"{stamp}-check-0.log")
        night["check_start"] = check
        if check is False:
            night["warnings"].append("the check was already failing before the first session")

        idle = 0
        for i in range(1, n + 1):
            before = git_state(wt, cfg)
            s = run_session(cfg, wt, i, n, logs / f"{stamp}-session-{i}.json")
            after = git_state(wt, cfg)
            check_after = run_check(cfg, wt, logs / f"{stamp}-check-{i}.log")
            j = judge(cfg, wt, start, before, after, check, check_after)
            s.update(n=i, check=check_after, head=after["head"][:12], **j)
            night["sessions"].append(s)
            night["commits"] += j["commits"]
            night["work_commits"] += j["work_commits"]
            night["check_end"] = check_after
            write_json(pdir / "last-night.json", night)
            if check_after is not None:
                check = check_after
            if j["violations"]:
                finish("; ".join(j["violations"]), False)
            if s["timed_out"]:
                finish(f"session {i} hit the {cfg['session_minutes']} min limit", False)
            if s["is_error"]:
                why = "Claude is unavailable (limit, quota or login)" if UNAVAILABLE.search(s.get("result", "")) \
                    else "the session ended in error"
                finish(f"{why}: {s.get('result', '')[:200]}", False)
            if plan_complete(wt):
                if night["work_commits"] == 0:
                    finish("plan declared complete without any work commit tonight: verify it", False)
                finish("plan complete", True)
            idle = idle + 1 if j["work_commits"] == 0 else 0
            if idle >= 2:
                finish("two sessions in a row without a work commit: the plan needs a human", False)
        if night["work_commits"] == 0:
            finish(f"{n} session(s) without a single work commit", False)
        finish(f"{n} session(s) done, plan not complete yet", True)
    except SystemExit:
        raise
    except BaseException as e:  # crash, SIGTERM from systemd, Ctrl-C: always leave a record
        if not done:
            reason = "killed (systemd timeout or stop)" if isinstance(e, Terminated) else \
                "interrupted" if isinstance(e, KeyboardInterrupt) else f"runner error: {type(e).__name__}: {e}"
            finish(reason[:400], False)
        raise


# ---------------------------------------------------------------- status

def summarize(name: str) -> dict:
    pdir = project_dir(name)
    cfg = load_config(name)
    try:
        last = json.loads((pdir / "last-night.json").read_text())
    except OSError:
        last = None
    except ValueError:
        last = {"started": "?", "commits": 0, "sessions": [], "ok": False, "stop": "last-night.json unreadable"}
    enabled = subprocess.run(["systemctl", "--user", "is-enabled", f"{UNIT_PREFIX}{name}.timer"],
                             capture_output=True, text=True).stdout.strip() == "enabled"
    out = {"name": name, "repo": cfg["repo"], "branch": cfg["branch"], "timer_enabled": enabled,
           "at": cfg["at"], "last": last, "plan_complete": plan_complete(Path(cfg["worktree"])),
           "age_hours": None}
    try:
        ts = datetime.fromisoformat(last.get("finished") or last["started"])
        out["age_hours"] = round((datetime.now(timezone.utc) - ts).total_seconds() / 3600, 1)
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    try:
        out["unmerged_commits"] = int(git(cfg["repo"], "rev-list", "--count", f"HEAD..{cfg['branch']}"))
    except (RuntimeError, ValueError):
        out["unmerged_commits"] = None
    return out


def cmd_status(a) -> None:
    names = [a.name] if a.name else sorted(p.parent.name for p in (HOME / "projects").glob("*/config.json"))
    rows = [summarize(n) for n in names]
    unhealthy = any((r["last"] and not r["last"].get("ok")) or
                    (r["timer_enabled"] and (r["age_hours"] is None or r["age_hours"] > 36)) for r in rows)
    if a.json:
        print(json.dumps(rows, indent=1, ensure_ascii=False))
        sys.exit(1 if unhealthy else 0)
    if not rows:
        print(f"no project set up in {HOME}")
    for r in rows:
        last = r["last"]
        review = "?" if r["unmerged_commits"] is None else r["unmerged_commits"]
        print(f"{r['name']}: timer {'on at ' + r['at'] if r['timer_enabled'] else 'off'}, "
              f"branch {r['branch']} ({review} commit(s) to review)"
              + (", plan complete" if r["plan_complete"] else ""))
        if last:
            age = f"{r['age_hours']} h ago" if r["age_hours"] is not None else "date unknown"
            print(f"  last night {age}: {last['commits']} commit(s), {len(last['sessions'])} session(s), "
                  f"{'ok' if last['ok'] else 'STOPPED'}: {last['stop']}")
            for wmsg in last.get("warnings", []) + [x for s in last["sessions"] for x in s.get("warnings", [])]:
                print(f"  warning: {wmsg}")
            if r["timer_enabled"] and (r["age_hours"] or 0) > 36:
                print("  warning: the timer is on but no night ran in the last 36 h")
        else:
            print("  never run")
    sys.exit(1 if unhealthy else 0)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup", help="prepare a project: worktree, branch, plan, timer (not enabled)")
    s.add_argument("project")
    s.add_argument("--name")
    s.add_argument("--branch", help="default autonomous/<name>")
    s.add_argument("--base", help="start the branch from this ref (default HEAD)")
    s.add_argument("--sessions", type=int, default=3, help="sessions per night (default 3)")
    s.add_argument("--session-minutes", type=int, default=90, help="hard limit per session (default 90)")
    s.add_argument("--at", default="01:30", help="nightly start time HH:MM (default 01:30)")
    s.add_argument("--check", default="", help="command the runner runs after each session, e.g. 'npm test'")
    s.add_argument("--model", default="", help="model alias or id; default: Claude Code's default")
    s.add_argument("--focus", default="", help="text passed to /autonomous-mode; default: follow plan.md")
    s.add_argument("--permission-mode", default="bypassPermissions",
                   choices=["bypassPermissions", "acceptEdits", "default"],
                   help="default bypassPermissions: an unattended session cannot answer prompts")
    s.add_argument("--max-budget-usd", type=float, default=None, help="per session, API billing only")
    s.add_argument("--share", action="append", default=[],
                   help="untracked path to symlink from the project into the worktree (.env, .venv...)")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_setup)
    r = sub.add_parser("run", help="run one night now")
    r.add_argument("name")
    r.add_argument("--sessions", type=int)
    r.set_defaults(fn=cmd_run)
    st = sub.add_parser("status")
    st.add_argument("name", nargs="?")
    st.add_argument("--json", action="store_true")
    st.set_defaults(fn=cmd_status)
    for c, fn in (("enable", cmd_enable), ("disable", cmd_disable), ("remove", cmd_remove)):
        p = sub.add_parser(c)
        p.add_argument("name")
        p.set_defaults(fn=fn)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
