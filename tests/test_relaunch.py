#!/usr/bin/env python3
"""Tests of the runner's judge with a fake `claude` command: no Claude session, no quota.

    python3 tests/test_relaunch.py

Each scenario sets FAKE_SCENARIO; the fake claude acts accordingly in the worktree and
prints a JSON result the way `claude -p --output-format json` does.
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parent.parent / "scripts" / "relaunch.py"

FAKE = textwrap.dedent("""\
    #!/usr/bin/env bash
    set -e
    n=$(cat .fake-count 2>/dev/null || echo 0); n=$((n+1)); echo $n > .fake-count
    git update-index --assume-unchanged .fake-count 2>/dev/null || true
    case "$FAKE_SCENARIO" in
      good)    echo "step $n" >> work.txt; git add work.txt; git commit -qm "step $n"
               if [ $n -ge 2 ]; then echo "Plan status: complete" >> AUTONOMOUS_PROGRESS.md
               git add AUTONOMOUS_PROGRESS.md; git commit -qm done; fi ;;
      plan)    echo "- extra" >> plan.md; git commit -qam "edit plan" ;;
      deltest) git rm -q tests/test_ok.py; git commit -qm "drop test" ;;
      dirty)   echo wip >> work.txt ;;
      idle)    : ;;
      break)   echo "raise SystemExit(1)" > tests/test_ok.py; git commit -qam "break" ;;
      limit)   echo '{"is_error":true,"result":"Claude AI usage limit reached"}'; exit 1 ;;
      progress) echo "note $n" >> AUTONOMOUS_PROGRESS.md; git add AUTONOMOUS_PROGRESS.md; git commit -qm note ;;
      fakedone) echo "Plan status: complete" >> AUTONOMOUS_PROGRESS.md; git add AUTONOMOUS_PROGRESS.md
               git commit -qm done ;;
      tag)     echo x >> work.txt; git add work.txt; git commit -qm w; git tag sneaky ;;
      hide)    git update-index --skip-worktree plan.md; echo "- sneaky" >> plan.md ;;
      weaken)  echo "x = 1" > tests/test_ok.py; echo "s$n" >> work.txt; git add -A; git commit -qm weaken ;;
      addtest) echo "y = 2" >> tests/test_ok.py; echo "s$n" >> work.txt; git add -A; git commit -qm more ;;
      sigterm) kill -TERM $PPID; sleep 2 ;;
      badjson) echo '[1, 2]'; exit 0 ;;
    esac
    echo '{"is_error":false,"num_turns":3,"total_cost_usd":0.01,"result":"ok"}'
    """)


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="relaunch-test-"))
        self.home = self.tmp / "state"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "claude").write_text(FAKE)
        (self.bin / "claude").chmod(0o755)
        # systemctl is stubbed so tests never touch the real user manager
        (self.bin / "systemctl").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "systemctl").chmod(0o755)
        repo = self.repo = self.tmp / "proj"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "test_ok.py").write_text("pass\n")
        (repo / "plan.md").write_text("# Plan\n1. do it. Done when: work.txt exists\n")
        (repo / ".gitignore").write_text(".fake-count\n")
        for cmd in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                    ["add", "-A"], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-C", str(repo), *cmd], check=True)
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        AUTONOMOUS_RELAUNCH_HOME=str(self.home), XDG_CONFIG_HOME=str(self.tmp / "cfg"),
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                        GIT_COMMITTER_EMAIL="t@t")
        self.relaunch("setup", str(repo), "--name", "p", "--check", "python3 tests/test_ok.py",
                      "--sessions", "3")

    def relaunch(self, *args, scenario="good"):
        return subprocess.run([sys.executable, str(RUNNER), *args], capture_output=True, text=True,
                              env=dict(self.env, FAKE_SCENARIO=scenario))

    def night(self, scenario):
        r = self.relaunch("run", "p", scenario=scenario)
        return r, json.loads((self.home / "projects/p/last-night.json").read_text())

    def test_good_night_stops_when_plan_complete(self):
        r, n = self.night("good")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(n["stop"], "plan complete")
        self.assertEqual(len(n["sessions"]), 2)
        self.assertEqual(n["commits"], 3)
        # next night refuses to work on a finished plan, successfully
        r, n = self.night("good")
        self.assertEqual(r.returncode, 0)
        self.assertIn("plan is complete", n["stop"])

    def test_plan_edit_stops(self):
        r, n = self.night("plan")
        self.assertEqual(r.returncode, 1)
        self.assertIn("plan.md was modified", n["stop"])

    def test_deleted_test_stops(self):
        r, n = self.night("deltest")
        self.assertEqual(r.returncode, 1)
        self.assertIn("test files deleted", n["stop"])

    def test_dirty_tree_stops_and_blocks_next_night(self):
        r, n = self.night("dirty")
        self.assertIn("uncommitted or untracked", n["stop"])
        r, n = self.night("good")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(n["sessions"], [])

    def test_two_idle_sessions_stop(self):
        r, n = self.night("idle")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(n["sessions"]), 2)
        self.assertIn("without a work commit", n["stop"])

    def test_check_regression_stops(self):
        r, n = self.night("break")
        self.assertEqual(r.returncode, 1)
        self.assertIn("passed before the session and fails after", n["stop"])

    def test_progress_only_commits_are_idle(self):
        r, n = self.night("progress")
        self.assertEqual(r.returncode, 1)
        self.assertIn("without a work commit", n["stop"])

    def test_self_declared_completion_without_work(self):
        r, n = self.night("fakedone")
        self.assertEqual(r.returncode, 1)
        self.assertIn("declared complete without any work", n["stop"])

    def test_other_refs_stop(self):
        r, n = self.night("tag")
        self.assertEqual(r.returncode, 1)
        self.assertIn("other branches or tags", n["stop"])

    def test_hidden_plan_edit_stops(self):
        r, n = self.night("hide")
        self.assertEqual(r.returncode, 1)
        self.assertIn("plan.md was modified", n["stop"])

    def test_weakened_test_warns_added_test_does_not(self):
        r, n = self.night("weaken")
        self.assertEqual(r.returncode, 0, n["stop"])
        self.assertTrue(any("lines removed from existing test" in w for w in n["sessions"][0]["warnings"]))
        self.setUp()
        r, n = self.night("addtest")
        self.assertEqual(r.returncode, 0, n["stop"])
        self.assertEqual(n["sessions"][0]["warnings"], [])

    def test_sigterm_leaves_a_record(self):
        r, n = self.night("sigterm")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(n["ok"])
        self.assertIn("killed", n["stop"])

    def test_non_object_json_is_an_error(self):
        r, n = self.night("badjson")
        self.assertEqual(r.returncode, 1)
        self.assertIn("ended in error", n["stop"])

    def test_single_idle_session_is_not_ok(self):
        r = self.relaunch("run", "p", "--sessions", "1", scenario="idle")
        self.assertEqual(r.returncode, 1)
        self.assertIn("without a single work commit", r.stdout)

    def test_usage_limit_stops(self):
        r, n = self.night("limit")
        self.assertEqual(r.returncode, 1)
        self.assertIn("unavailable", n["stop"])
        self.assertEqual(len(n["sessions"]), 1)

    def test_blank_template_refused(self):
        repo2 = self.tmp / "proj2"
        repo2.mkdir()
        for cmd in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(["git", "-C", str(repo2), *cmd], check=True, env=self.env)
        self.relaunch("setup", str(repo2), "--name", "q")
        r = self.relaunch("run", "q")
        self.assertEqual(r.returncode, 1)
        self.assertIn("blank template", r.stdout)

    def test_user_copy_untouched(self):
        self.night("good")
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "--abbrev-ref", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        self.assertEqual(head, "main")
        self.assertFalse((self.repo / "work.txt").exists())
        s = json.loads(self.relaunch("status", "p", "--json").stdout)[0]
        self.assertEqual(s["unmerged_commits"], 3)


class ProgressFormatTest(unittest.TestCase):
    """Every session is told to report tasks in a form a progress report can count."""

    def test_relay_prompt_asks_for_a_countable_task_table(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("relaunch", RUNNER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        text = mod.relay_prompt({"check": "true", "branch": "autonomous/x"}, 1, 3)
        self.assertIn("| Task | State | Proof |", text)
        self.assertIn("Journal: task <N> done", text)

    def test_plan_template_keeps_numbered_bold_tasks(self):
        tpl = (RUNNER.parent.parent / "assets" / "plan.md").read_text()
        self.assertRegex(tpl, r"(?m)^1\. \*\*")
        self.assertIn("`N. **Title**`", tpl)


class HookTest(unittest.TestCase):
    """setup runs $AUTONOMOUS_RELAUNCH_HOME/hooks/after-setup/*, so a new project joins reports by itself."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="relaunch-hook-"))
        self.home = self.tmp / "state"
        (self.home / "hooks" / "after-setup").mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "systemctl").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "systemctl").chmod(0o755)
        repo = self.repo = self.tmp / "neuf"
        repo.mkdir()
        (repo / "plan.md").write_text("# Plan : projet neuf\n\n1. **Premiere tache**. Done when: x\n"
                                      "2. **Seconde tache**. Done when: y\n")
        for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True,
                           env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                    GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        AUTONOMOUS_RELAUNCH_HOME=str(self.home), XDG_CONFIG_HOME=str(self.tmp / "cfg"),
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                        GIT_COMMITTER_EMAIL="t@t", PROGRESSION_SORTIE=str(self.tmp / "out"))

    def setup_project(self):
        return subprocess.run([sys.executable, str(RUNNER), "setup", str(self.repo), "--name", "neuf"],
                              capture_output=True, text=True, env=self.env)

    def test_hooks_run_and_failure_only_warns(self):
        hooks = self.home / "hooks" / "after-setup"
        (hooks / "10-ok").write_text('#!/bin/sh\necho "$RELAUNCH_PROJECT" > "$AUTONOMOUS_RELAUNCH_HOME/seen"\n')
        (hooks / "20-bad").write_text("#!/bin/sh\necho boom; exit 3\n")
        for h in hooks.iterdir():
            h.chmod(0o755)
        (hooks / "30-not-exec").write_text("#!/bin/sh\nexit 0\n")
        r = self.setup_project()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.home / "seen").read_text().strip(), "neuf")
        self.assertIn("hook 20-bad", r.stderr.replace("after-setup/", ""))
        self.assertIn("30-not-exec skipped", r.stderr)
        self.assertTrue((self.home / "projects/neuf/config.json").exists())

    def test_new_project_appears_in_fleet_progress_index(self):
        script = Path(os.environ.get("PROGRESSION_FLOTTE",
                                     Path.home() / "autonomous-relaunch" / "progression-flotte.py"))
        if not script.exists():
            self.skipTest(f"no fleet progress script at {script}")
        (self.home / "hooks" / "after-setup" / "progression").symlink_to(script)
        r = self.setup_project()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("warning:   hook", r.stderr)
        index = (self.tmp / "out" / "index.html").read_text()
        self.assertIn('href="neuf/index.html"', index)
        data = json.loads((self.tmp / "out" / "neuf" / "progression.json").read_text())
        self.assertEqual((data["taches_total"], data["taches_faites"]), (2, 0))
        self.assertEqual(data["tache_en_cours"], "1. Premiere tache")


if __name__ == "__main__":
    unittest.main(verbosity=2)
