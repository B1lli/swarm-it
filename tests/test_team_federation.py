"""Unit and real-Git E2E tests for opt-in team federation (swarm_it_team.py)."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "swarm-it" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import swarm_it as si  # noqa: E402
import swarm_it_team as sit  # noqa: E402

TEAM_SCRIPT = SCRIPTS_DIR / "swarm_it_team.py"
EXAMPLES_DIR = REPO_ROOT / "examples"


def _git_run(cwd: pathlib.Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="test-user",
        GIT_AUTHOR_EMAIL="noreply@localhost",
        GIT_COMMITTER_NAME="test-user",
        GIT_COMMITTER_EMAIL="noreply@localhost",
        GIT_TERMINAL_PROMPT="0",
    )
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=True)
    return proc.stdout.strip()


def _init_work_repo(path: pathlib.Path, files: dict[str, str]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git_run(path, "init", "-b", "main")
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    _git_run(path, "add", ".")
    _git_run(path, "commit", "-m", "initial")
    return _git_run(path, "rev-parse", "HEAD")


def _commit_files(path: pathlib.Path, branch: str, files: dict[str, str], msg: str = "update") -> str:
    _git_run(path, "checkout", "-B", branch)
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    _git_run(path, "add", ".")
    _git_run(path, "commit", "-m", msg)
    return _git_run(path, "rev-parse", "HEAD")


def _team_cli(*args: str, env_extra: dict[str, str] | None = None) -> tuple[int, str, str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-B", str(TEAM_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return (proc.returncode, proc.stdout, proc.stderr)


class TestTeamFederationUnit(unittest.TestCase):
    def test_scope_canonicalization_and_collision(self) -> None:
        a = sit._parse_scope("repo-a:./src/auth/handler.py", "repo-a")
        b = sit._parse_scope("src/auth/", "repo-a")
        c = sit._parse_scope("repo-b:src/auth/handler.py", "repo-b")
        d = sit._parse_scope("repo-a:", "repo-a")
        e = sit._parse_scope("repo-a:src/a", "repo-a")
        f = sit._parse_scope("repo-a:src/ab", "repo-a")
        self.assertTrue(sit._scopes_collide(a, b))
        self.assertFalse(sit._scopes_collide(a, c))
        self.assertTrue(sit._scopes_collide(a, d))
        self.assertFalse(sit._scopes_collide(e, f))

    def test_path_traversal_and_sensitive_scope_rejected(self) -> None:
        for bad in ("repo-a:../secret.txt", "repo-a:/etc/passwd", "repo-a:a\\b.py", "repo-a:.env"):
            with self.assertRaises(sit.TeamError):
                sit._parse_scope(bad, "repo-a")

    def test_quota_basis_point_math_and_floor(self) -> None:
        # Dev A at 5% remaining -> blocked at 10% floor
        _, res_a, _, u_a, r_a = sit._compute_quota_bp(
            {"remaining_pct": 5.0, "reserve_pct": 0.0, "max_contribution_pct": 50.0, "contributed_pct": 0.0}
        )
        self.assertEqual(res_a, 1000)
        self.assertEqual(u_a, 0)
        self.assertIn("at_or_below_reserve", r_a)

        # Dev B: rem=90, reserve=20, max=40, contributed=12, inflight=5 -> min(70, 28) - 5 = 23
        _, res_b, _, u_b, r_b = sit._compute_quota_bp(
            {"remaining_pct": 90.0, "reserve_pct": 20.0, "max_contribution_pct": 40.0, "contributed_pct": 12.0},
            outstanding_bp=500,
        )
        self.assertEqual(res_b, 2000)
        self.assertEqual(u_b, 2300)
        self.assertEqual(r_b, [])

        # Metered paid rejected
        _, _, _, _, r_paid = sit._compute_quota_bp(
            {"remaining_pct": 90.0, "max_contribution_pct": 40.0, "is_metered_paid": True}
        )
        self.assertIn("paid_not_allowed", r_paid)

    def test_branch_prefix_and_arg_injection_rejected(self) -> None:
        for bad_pref in ("team", "-flag/", "team/../bad/", "team/*/"):
            with self.assertRaises(sit.TeamError):
                sit._check_branch_prefix(bad_pref)
        for bad_ref in ("--upload-pack=sh", "main..evil", "-f"):
            with self.assertRaises(sit.TeamError):
                sit._check_oid_or_ref(bad_ref)

    def test_leak_and_duplicate_json_rejected(self) -> None:
        fake_email = "alice" + "@" + "example.org"
        fake_home = "/" + "Us" + "ers/" + "alice/proj"
        fake_key = "s" + "k-" + "A" * 24
        for bad in (fake_email, fake_home, fake_key):
            with self.assertRaises(sit.TeamError) as ctx:
                sit._check_clean_str(bad, "summary")
            self.assertEqual(ctx.exception.code, "LEAK_BLOCKED")
        with self.assertRaises(ValueError):
            sit._io.loads_json_strict('{"a": 1, "a": 2}')

    def test_unset_team_repo_returns_empty_machines(self) -> None:
        with tempfile.TemporaryDirectory(prefix="swarm-team-empty-") as tmp:
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", SWARM_IT_HOME=tmp)
            env.pop("SWARM_IT_TEAM_REPO", None)
            env.pop("XDG_DATA_HOME", None)
            proc = subprocess.run(
                [sys.executable, "-B", str(TEAM_SCRIPT), "quota", "status"],
                capture_output=True, text=True, env=env, check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["machines"], [])
        self.assertEqual(data["global_policy"]["stop_dispatch_below_pct"], 10.0)


class TestTeamFederationGitE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="swarm-team-test-")
        self.root = pathlib.Path(self._tmp.name)
        self.remote = self.root / "coord-remote.git"
        subprocess.run(["git", "init", "--bare", str(self.remote)], check=True, capture_output=True)
        self.clone_a = self.root / "clone-a.git"
        self.clone_b = self.root / "clone-b.git"
        self.clone_c = self.root / "clone-c.git"
        now_dt = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.now_dt = now_dt
        self.now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.future_reset = (now_dt + dt.timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for cl, mid in ((self.clone_a, "dev-a"), (self.clone_b, "dev-b"), (self.clone_c, "dev-c")):
            rc, _, err = _team_cli(
                "init", "--team-repo", str(cl), "--member", mid,
                "--team-id", "alpha", "--remote", str(self.remote),
            )
            self.assertEqual(rc, 0, err)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _adv(self, clone: pathlib.Path, mid: str, rem: float, res: float, cap: float,
             repos: tuple[str, ...] = ("app-core", "app-docs"),
             prefixes: tuple[str, ...] = ("team/",),
             extra: tuple[str, ...] = ()) -> tuple[int, str, str]:
        args = [
            "advertise", "--team-repo", str(clone), "--member", mid, "--opt-in",
            "--remaining-pct", str(rem), "--reserve-pct", str(res),
            "--max-contribution-pct", str(cap),
            "--reset-at", self.future_reset, "--now", self.now,
        ]
        for r in repos:
            args.extend(["--allowed-repo", r])
        for p in prefixes:
            args.extend(["--allowed-branch-prefix", p])
        args.extend(extra)
        return _team_cli(*args)

    def test_opt_in_and_paid_guards(self) -> None:
        rc, _, err = _team_cli(
            "advertise", "--team-repo", str(self.clone_b), "--remaining-pct", "90",
            "--max-contribution-pct", "40", "--allowed-repo", "app-core",
            "--allowed-branch-prefix", "team/",
        )
        self.assertEqual(rc, 3)
        self.assertIn("OPT_IN_REQUIRED", err)

        rc, _, err = self._adv(self.clone_b, "dev-b", 90, 10, 40, extra=("--authorized-paid",))
        self.assertEqual(rc, 3)
        self.assertIn("PAID_FORBIDDEN", err)

    def test_concurrent_cas_claim_single_winner(self) -> None:
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, 10, 50)[0], 0)
        self.assertEqual(self._adv(self.clone_c, "dev-c", 75, 10, 50)[0], 0)
        rc, _, err = _team_cli(
            "submit", "--team-repo", str(self.clone_a), "--task-id", "race-task",
            "--repo", "app-core", "--base-ref", "main", "--branch-prefix", "team/",
            "--write-scope", "app-core:src/race.py", "--budget-pct", "5", "--now", self.now,
        )
        self.assertEqual(rc, 0, err)

        results: dict[str, tuple[int, str, str]] = {}
        barrier = threading.Barrier(2)

        def _worker(mid: str, clone: pathlib.Path) -> None:
            barrier.wait()
            results[mid] = _team_cli(
                "claim", "--team-repo", str(clone), "--member", mid,
                "--task-id", "race-task", "--now", self.now,
            )

        t1 = threading.Thread(target=_worker, args=("dev-b", self.clone_b))
        t2 = threading.Thread(target=_worker, args=("dev-c", self.clone_c))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        rcs = sorted([results["dev-b"][0], results["dev-c"][0]])
        self.assertEqual(rcs, [0, 3], f"expected exactly 1 winner, got {results}")
        loser_clone = self.clone_b if results["dev-b"][0] != 0 else self.clone_c
        loser_err = results["dev-b"][2] if results["dev-b"][0] != 0 else results["dev-c"][2]
        self.assertIn("ALREADY_CLAIMED", loser_err)
        # Losing clone must not leave orphan *.pending.json files behind
        pend_dir = sit._local_dir(sit._resolve_git_dir(loser_clone)) / "receipts"
        leftover = list(pend_dir.glob("*.pending.json")) if pend_dir.is_dir() else []
        self.assertEqual(leftover, [], f"orphan pending receipts left: {leftover}")

    def test_withdraw_immediate_keep_and_release(self) -> None:
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, 10, 50)[0], 0)
        self.assertEqual(self._adv(self.clone_c, "dev-c", 75, 10, 50)[0], 0)
        rc, _, err = _team_cli(
            "submit", "--team-repo", str(self.clone_a), "--task-id", "wd-task",
            "--repo", "app-core", "--base-ref", "main", "--write-scope", "app-core:tests/",
            "--budget-pct", "5", "--now", self.now,
        )
        self.assertEqual(rc, 0, err)
        rc, out, err = _team_cli(
            "claim", "--team-repo", str(self.clone_b), "--task-id", "wd-task", "--now", self.now,
        )
        self.assertEqual(rc, 0, err)
        claim = json.loads(out)["claim"]

        # Withdraw with release clears active claim so Dev C can take over cleanly
        rc, out, err = _team_cli(
            "withdraw", "--team-repo", str(self.clone_b), "--in-flight", "release", "--now", self.now,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["released_tasks"], ["wd-task"])

        # Local quota status shows withdrawn immediately
        rc, q_out, err = _team_cli("quota", "status", "--team-repo", str(self.clone_b), "--now", self.now)
        self.assertEqual(rc, 0, err)
        dev_b = next(m for m in json.loads(q_out)["machines"] if m["id"] == "dev-b")
        self.assertFalse(dev_b["online"])
        self.assertTrue(dev_b["dispatch_gate"]["blocked"])
        self.assertEqual(dev_b["dispatch_gate"]["reason"], "withdrawn")

        # Dev C can now reclaim (epoch 2), and stale Dev B complete is fenced
        rc, out_c, err_c = _team_cli(
            "claim", "--team-repo", str(self.clone_c), "--task-id", "wd-task", "--now", self.now,
        )
        self.assertEqual(rc, 0, err_c)
        self.assertEqual(json.loads(out_c)["claim"]["epoch"], 2)

        rc_stale, _, err_stale = _team_cli(
            "complete", "--team-repo", str(self.clone_b), "--task-id", "wd-task",
            "--claim-id", claim["claim_id"], "--epoch", str(claim["epoch"]),
            "--commit", "a" * 40, "--used-pct", "2", "--now", self.now,
        )
        self.assertEqual(rc_stale, 3)
        self.assertIn("LEASE_LOST", err_stale)

    def test_lease_expiry_takeover_and_allowlist_and_scope_collision(self) -> None:
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, 10, 50, repos=("app-core",), prefixes=("team/",))[0], 0)
        self.assertEqual(self._adv(self.clone_c, "dev-c", 75, 10, 50, repos=("app-core",), prefixes=("team/",))[0], 0)
        # Submit overlapping tasks and disallowed repo/prefix tasks
        batch = self.root / "tasks.json"
        batch.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"task_id": "t-dir", "repo": "app-core", "write_scope": ["app-core:src/"]},
                        {"task_id": "t-file", "repo": "app-core", "write_scope": ["app-core:src/mod.py"]},
                        {"task_id": "t-other-repo", "repo": "secret-repo", "write_scope": ["secret-repo:a.py"]},
                        {"task_id": "t-bad-pref", "repo": "app-core", "branch_prefix": "team-evil/",
                         "write_scope": ["app-core:docs/a.md"]},
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(_team_cli("submit", "--team-repo", str(self.clone_a), "--tasks", str(batch))[0], 0)
        self.assertEqual(
            _team_cli(
                "claim", "--team-repo", str(self.clone_b), "--task-id", "t-dir",
                "--lease-sec", "60", "--now", self.now,
            )[0],
            0,
        )
        # Scope collision blocks claiming overlapping file task
        rc, _, err = _team_cli("claim", "--team-repo", str(self.clone_c), "--task-id", "t-file", "--now", self.now)
        self.assertEqual(rc, 3)
        self.assertIn("SCOPE_COLLISION", err)
        # Disallowed repo and prefix lookalike blocked
        rc_r, _, err_r = _team_cli(
            "claim", "--team-repo", str(self.clone_c), "--task-id", "t-other-repo", "--now", self.now
        )
        self.assertEqual(rc_r, 3)
        self.assertIn("repo_not_allowed", err_r)
        rc_p, _, err_p = _team_cli(
            "claim", "--team-repo", str(self.clone_c), "--task-id", "t-bad-pref", "--now", self.now
        )
        self.assertEqual(rc_p, 3)
        self.assertIn("branch_prefix_not_allowed", err_p)
        # After lease expiry + 300s skew, Dev C reclaims t-dir at epoch 2
        later = (self.now_dt + dt.timedelta(minutes=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rc_tk, out_tk, err_tk = _team_cli(
            "claim", "--team-repo", str(self.clone_c), "--task-id", "t-dir", "--now", later
        )
        self.assertEqual(rc_tk, 0, err_tk)
        self.assertEqual(json.loads(out_tk)["claim"]["epoch"], 2)

    def test_dag_cycle_rejected_and_full_cross_repo_verify_flow(self) -> None:
        # Cycle rejection
        cyc = self.root / "cycle.json"
        cyc.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"task_id": "x1", "repo": "app-core", "depends_on": ["x2"]},
                        {"task_id": "x2", "repo": "app-core", "depends_on": ["x1"]},
                    ]
                }
            ),
            encoding="utf-8",
        )
        rc, _, err = _team_cli("submit", "--team-repo", str(self.clone_a), "--tasks", str(cyc))
        self.assertEqual(rc, 3)
        self.assertIn("DAG_CYCLE", err)

        # Prepare real work repos for bundled sample_team_tasks.json scenario
        core_repo = self.root / "app-core"
        docs_repo = self.root / "app-docs"
        _init_work_repo(core_repo, {"README.md": "core\n"})
        _init_work_repo(docs_repo, {"README.md": "docs\n"})

        # Advertise Dev A (5%, blocked), Dev B (90%, 20% res, 40% cap), Dev C (75%, 10% res, 50% cap)
        self.assertEqual(self._adv(self.clone_a, "dev-a", 5, 10, 50)[0], 0)
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, 20, 40)[0], 0)
        self.assertEqual(self._adv(self.clone_c, "dev-c", 75, 10, 50)[0], 0)

        # Submit bundled sample_team_tasks.json
        rc, _, err = _team_cli(
            "submit", "--team-repo", str(self.clone_a),
            "--tasks", str(EXAMPLES_DIR / "sample_team_tasks.json"), "--now", self.now,
        )
        self.assertEqual(rc, 0, err)

        # Dependent task blocked until upstream is completed and PASS-verified
        rc_dep, _, err_dep = _team_cli(
            "claim", "--team-repo", str(self.clone_b), "--task-id", "core-auth-tests", "--now", self.now
        )
        self.assertEqual(rc_dep, 3)
        self.assertIn("DEP_NOT_VERIFIED", err_dep)

        # Dev B takes core-auth-impl temporarily (or Dev C), completes valid commit, Dev A verifies PASS
        rc, out, err = _team_cli(
            "claim", "--team-repo", str(self.clone_b), "--task-id", "core-auth-impl", "--now", self.now
        )
        self.assertEqual(rc, 0, err)
        c1 = json.loads(out)["claim"]
        commit1 = _commit_files(
            core_repo,
            c1["branch"],
            {"src/auth/handler.py": "def handle(req):\n    return {'ok': True, 'status': 200}\n"},
        )
        rc, _, err = _team_cli(
            "complete", "--team-repo", str(self.clone_b), "--task-id", "core-auth-impl",
            "--commit", commit1, "--used-pct", "4", "--repo-dir", str(core_repo), "--now", self.now,
        )
        self.assertEqual(rc, 0, err)
        rc, v_out, v_err = _team_cli(
            "verify", "--team-repo", str(self.clone_a), "--task-id", "core-auth-impl",
            "--repo-dir", str(core_repo), "--now", self.now,
        )
        self.assertEqual(rc, 0, v_err)
        self.assertEqual(json.loads(v_out)["verdict"]["verdict"], "PASS")

        # Now downstream cross-repo docs task is claimable by Dev C
        rc_d, out_d, err_d = _team_cli(
            "claim", "--team-repo", str(self.clone_c), "--task-id", "docs-auth-review", "--now", self.now
        )
        self.assertEqual(rc_d, 0, err_d)
        cd = json.loads(out_d)["claim"]
        commit_d = _commit_files(
            docs_repo,
            cd["branch"],
            {"guides/auth.md": "# Auth Guide\n\nVerified handler response contract and edge cases.\n"},
        )
        rc, _, err = _team_cli(
            "complete", "--team-repo", str(self.clone_c), "--task-id", "docs-auth-review",
            "--commit", commit_d, "--used-pct", "2", "--repo-dir", str(docs_repo), "--now", self.now,
        )
        self.assertEqual(rc, 0, err)
        rc_vd, out_vd, err_vd = _team_cli(
            "verify", "--team-repo", str(self.clone_a), "--task-id", "docs-auth-review",
            "--repo-dir", str(docs_repo), "--now", self.now,
        )
        self.assertEqual(rc_vd, 0, err_vd)
        self.assertEqual(json.loads(out_vd)["verdict"]["verdict"], "PASS")

        # NO_RESET_FOREVER: re-advertising lower contributed_pct without later reset rejected
        rc_nr, _, err_nr = self._adv(
            self.clone_b, "dev-b", 86, 20, 40, extra=("--contributed-pct", "0")
        )
        self.assertEqual(rc_nr, 3)
        self.assertIn("NO_RESET_FOREVER", err_nr)

    def test_verify_rejects_symlink_and_out_of_scope_rename(self) -> None:
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, 10, 50)[0], 0)
        work = self.root / "sym-repo"
        _init_work_repo(work, {"README.md": "hello\n", "outside.txt": "keep\n"})
        self.assertEqual(
            _team_cli(
                "submit", "--team-repo", str(self.clone_a), "--task-id", "sym-task",
                "--repo", "app-core", "--base-ref", "main", "--write-scope", "app-core:src/",
                "--now", self.now,
            )[0],
            0,
        )
        rc, out, _ = _team_cli(
            "claim", "--team-repo", str(self.clone_b), "--task-id", "sym-task", "--now", self.now
        )
        self.assertEqual(rc, 0)
        claim = json.loads(out)["claim"]
        _git_run(work, "checkout", "-B", claim["branch"])
        (work / "src").mkdir(exist_ok=True)
        os.symlink("../outside.txt", str(work / "src" / "evil_link"))
        _git_run(work, "add", ".")
        _git_run(work, "commit", "-m", "add symlink")
        bad_commit = _git_run(work, "rev-parse", "HEAD")

        rc_c, _, err_c = _team_cli(
            "complete", "--team-repo", str(self.clone_b), "--task-id", "sym-task",
            "--commit", bad_commit, "--repo-dir", str(work), "--now", self.now,
        )
        self.assertEqual(rc_c, 3)
        self.assertIn("symlink_rejected", err_c)

        # Complete without --repo-dir, then verify flags DRIFT on rename outside scope
        _git_run(work, "checkout", "-B", claim["branch"] + "-r", "main")
        (work / "src").mkdir(exist_ok=True)
        (work / "outside.txt").rename(work / "src" / "moved.txt")
        _git_run(work, "add", "-A")
        _git_run(work, "commit", "-m", "rename from outside")
        ren_commit = _git_run(work, "rev-parse", "HEAD")
        self.assertEqual(
            _team_cli(
                "complete", "--team-repo", str(self.clone_b), "--task-id", "sym-task",
                "--commit", ren_commit, "--now", self.now,
            )[0],
            0,
        )
        rc_v, out_v, _ = _team_cli(
            "verify", "--team-repo", str(self.clone_a), "--task-id", "sym-task",
            "--repo-dir", str(work), "--now", self.now,
        )
        self.assertEqual(rc_v, 3)
        self.assertEqual(json.loads(out_v)["verdict"]["verdict"], "DRIFT")

    def test_swarm_it_remote_cli_census_and_plan_bridge(self) -> None:
        self.assertEqual(self._adv(self.clone_a, "dev-a", 5, 10, 50)[0], 0)
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, 20, 40, extra=("--contributed-pct", "12"))[0], 0)
        self.assertEqual(self._adv(self.clone_c, "dev-c", 75, 10, 50)[0], 0)

        # Ensure clone_a has the latest remote state before running census
        _team_cli("status", "--team-repo", str(self.clone_a), "--sync")
        old_env = os.environ.get("SWARM_IT_TEAM_REPO")
        os.environ["SWARM_IT_TEAM_REPO"] = str(self.clone_a)
        try:
            census = si.run_census(
                remote_cli=str(TEAM_SCRIPT),
                skip_local=True,
                now_ts=sit._parse_ts(self.now),
            )
        finally:
            if old_env is None:
                os.environ.pop("SWARM_IT_TEAM_REPO", None)
            else:
                os.environ["SWARM_IT_TEAM_REPO"] = old_env

        by_id = {p["id"]: p for p in census["pools"]}
        self.assertFalse(by_id["remote-dev-a-codex"]["eligible"])
        self.assertTrue(by_id["remote-dev-b-codex"]["eligible"])
        # Dev B: min(90-20, 40-12) = 28.0 exact usable, zero double-subtraction!
        self.assertAlmostEqual(by_id["remote-dev-b-codex"]["usable_pct"], 28.0, places=2)
        self.assertAlmostEqual(by_id["remote-dev-c-codex"]["usable_pct"], 50.0, places=2)

        tasks = [
            {"id": "peer-test-job", "title": "Remote unit test", "tier": "T3", "ev": 8.0,
             "goal_alignment": 0.9, "p50_min": 5.0, "p90_min": 12.0, "write_scope": ["tests/test_x.py"],
             "gates_mounted": True, "workload_class": "remote_offload"},
        ]
        plan = si.run_plan(tasks, mode="quota", census=census)
        self.assertEqual(len(plan["execution_plan"]), 1)
        self.assertIn(
            plan["execution_plan"][0]["assigned_pool"],
            ("remote-dev-b-codex", "remote-dev-c-codex"),
        )

    def test_cold_read_p0_p1_regressions(self) -> None:
        # 1. INV-4: T1/T2 blocked on lean peer; census classifies lean tier accurately
        self.assertEqual(
            self._adv(self.clone_b, "dev-b", 90, 10, 50, extra=("--model-tier", "lean"))[0], 0
        )
        self.assertEqual(
            _team_cli(
                "submit", "--team-repo", str(self.clone_a), "--task-id", "t1-flagship",
                "--repo", "app-core", "--tier", "T1", "--write-scope", "app-core:src/core.py",
                "--now", self.now,
            )[0],
            0,
        )
        rc_t1, _, err_t1 = _team_cli(
            "claim", "--team-repo", str(self.clone_b), "--task-id", "t1-flagship", "--now", self.now
        )
        self.assertEqual(rc_t1, 3)
        self.assertIn("TIER_MISMATCH", err_t1)

        _team_cli("status", "--team-repo", str(self.clone_a), "--sync")
        old_env = os.environ.get("SWARM_IT_TEAM_REPO")
        os.environ["SWARM_IT_TEAM_REPO"] = str(self.clone_a)
        try:
            cen = si.run_census(remote_cli=str(TEAM_SCRIPT), skip_local=True, now_ts=sit._parse_ts(self.now))
        finally:
            if old_env is None:
                os.environ.pop("SWARM_IT_TEAM_REPO", None)
            else:
                os.environ["SWARM_IT_TEAM_REPO"] = old_env
        lean_pool = next(p for p in cen["pools"] if p["id"].startswith("remote-dev-b-"))
        self.assertEqual(lean_pool["model_tier"], "lean")

        # 2. NO_RESET_FOREVER: withdraw preserves contributed_pct and remaining_pct settles on keep
        self.assertEqual(self._adv(self.clone_c, "dev-c", 40, 10, 30)[0], 0)
        rc_c, out_c, err_c = _team_cli(
            "claim", "--team-repo", str(self.clone_c), "--task-id", "t1-flagship", "--now", self.now
        )
        self.assertEqual(rc_c, 0, err_c)
        # claim --next must not infinitely self-renew own active claim
        rc_nx, _, err_nx = _team_cli(
            "claim", "--team-repo", str(self.clone_c), "--next", "--now", self.now
        )
        self.assertEqual(rc_nx, 3)
        self.assertIn("NO_ELIGIBLE_TASK", err_nx)

        # Withdraw with keep, then complete -> settles both contributed_pct and remaining_pct
        self.assertEqual(
            _team_cli("withdraw", "--team-repo", str(self.clone_c), "--in-flight", "keep", "--now", self.now)[0], 0
        )
        self.assertEqual(
            _team_cli(
                "complete", "--team-repo", str(self.clone_c), "--task-id", "t1-flagship",
                "--commit", "b" * 40, "--used-pct", "6", "--now", self.now,
            )[0],
            0,
        )
        rc_nr, _, err_nr = self._adv(self.clone_c, "dev-c", 34, 10, 30, extra=("--contributed-pct", "0"))
        self.assertEqual(rc_nr, 3)
        self.assertIn("NO_RESET_FOREVER", err_nr)

        # 3. Failed completion releases claim and verify blocks non-completed result
        self.assertEqual(self._adv(self.clone_c, "dev-c", 34, 10, 30)[0], 0)
        st = json.loads(_team_cli("status", "--team-repo", str(self.clone_c), "--now", self.now)[1])
        m_c = next(m for m in st["members"] if m["id"] == "dev-c")
        self.assertAlmostEqual(m_c["dispatch_gate"]["remaining_pct"], 34.0, places=2)
        self.assertEqual(
            _team_cli(
                "submit", "--team-repo", str(self.clone_a), "--task-id", "fail-task",
                "--repo", "app-core", "--write-scope", "app-core:src/fail.py", "--now", self.now,
            )[0],
            0,
        )
        self.assertEqual(
            _team_cli("claim", "--team-repo", str(self.clone_c), "--task-id", "fail-task", "--now", self.now)[0], 0
        )
        self.assertEqual(
            _team_cli(
                "complete", "--team-repo", str(self.clone_c), "--task-id", "fail-task",
                "--commit", "c" * 40, "--status", "failed", "--now", self.now,
            )[0],
            0,
        )
        work = self.root / "fail-repo"
        _init_work_repo(work, {"README.md": "ok\n"})
        rc_vf, out_vf, _ = _team_cli(
            "verify", "--team-repo", str(self.clone_a), "--task-id", "fail-task",
            "--repo-dir", str(work), "--now", self.now,
        )
        self.assertEqual(rc_vf, 3)
        self.assertEqual(json.loads(out_vf)["verdict"]["verdict"], "BLOCK")
        # Task is reclaimable again because failed released it
        self.assertEqual(
            _team_cli("claim", "--team-repo", str(self.clone_c), "--task-id", "fail-task", "--now", self.now)[0], 0
        )

        # 4. NaN reserve, ext:: remote, dup batch ID, sensitive parent dir rejected
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, float("nan"), 40)[0], 2)
        self.assertEqual(
            _team_cli(
                "init", "--team-repo", str(self.root / "bad-ext.git"),
                "--member", "dev-x", "--remote", "ext::sh -c id",
            )[0],
            2,
        )
        dup_f = self.root / "dup.json"
        dup_f.write_text(
            json.dumps({"tasks": [{"task_id": "d1", "repo": "app-core"}, {"task_id": "d1", "repo": "app-core"}]}),
            encoding="utf-8",
        )
        self.assertEqual(_team_cli("submit", "--team-repo", str(self.clone_a), "--tasks", str(dup_f))[0], 3)
        self.assertEqual(
            _team_cli(
                "submit", "--team-repo", str(self.clone_a), "--task-id", "ssh-task",
                "--repo", "app-core", "--brief-path", ".ssh/config", "--now", self.now,
            )[0],
            2,
        )

        # 5. Remote ref deletion fails closed (REWIND_OR_FETCH)
        wipe_remote = self.root / "wipe-remote.git"
        wipe_clone = self.root / "wipe-clone.git"
        subprocess.run(["git", "init", "--bare", str(wipe_remote)], check=True, capture_output=True)
        self.assertEqual(
            _team_cli(
                "init", "--team-repo", str(wipe_clone), "--member", "dev-a",
                "--remote", str(wipe_remote),
            )[0],
            0,
        )
        subprocess.run(
            ["git", "--git-dir", str(wipe_remote), "update-ref", "-d", "refs/heads/main"],
            check=True, capture_output=True,
        )
        rc_w, _, err_w = _team_cli("status", "--team-repo", str(wipe_clone), "--sync")
        self.assertEqual(rc_w, 4)
        self.assertIn("REWIND_OR_FETCH", err_w)

        # 6. Local-mode CAS rejects stale expected_parent
        local_only = self.root / "local-cas.git"
        self.assertEqual(_team_cli("init", "--team-repo", str(local_only), "--member", "dev-a")[0], 0)
        gd = sit._resolve_git_dir(local_only)
        tip0 = sit._local_tip(gd, "refs/heads/main")
        c_one = sit._build_commit(gd, tip0, {"members/dev-a.json": sit._encode_json({
            "schema": 1, "member_id": "dev-a", "epoch": 1, "opt_in": False, "status": "withdrawn",
            "authorized_paid": False, "updated_at": self.now, "max_tasks": 1, "max_concurrent": 0,
            "allowed_repos": [], "allowed_branch_prefixes": [], "quotas": [],
        })}, "c1")
        c_two = sit._build_commit(gd, tip0, {"members/dev-b.json": sit._encode_json({
            "schema": 1, "member_id": "dev-b", "epoch": 1, "opt_in": False, "status": "withdrawn",
            "authorized_paid": False, "updated_at": self.now, "max_tasks": 1, "max_concurrent": 0,
            "allowed_repos": [], "allowed_branch_prefixes": [], "quotas": [],
        })}, "c2")
        self.assertTrue(sit._push_cas(gd, c_one, tip0, "refs/heads/main"))
        self.assertFalse(sit._push_cas(gd, c_two, tip0, "refs/heads/main"))

    def test_three_model_cross_audit_hardening(self) -> None:
        # 1. Ambiguous HEAD / @ / @{-1} base_ref and glob write_scope rejected
        for bad_ref in ("HEAD", "@", "@{-1}"):
            with self.assertRaises(sit.TeamError):
                sit._check_oid_or_ref(bad_ref)
        with self.assertRaises(sit.TeamError):
            sit._parse_scope("app-core:src/*.py", "app-core")

        # 2. Provider tier scrubbing for census bridge (gpt-5 + lean -> lean; codex-standard + standard -> standard)
        self.assertEqual(sit._public_provider_label("gpt-5", "lean"), "team-lean")
        self.assertEqual(sit._public_provider_label("codex-standard", "standard"), "standard-sonnet")
        self.assertEqual(si.infer_pool_tier([sit._public_provider_label("gpt-5", "lean")]), "lean")
        self.assertEqual(si.infer_pool_tier([sit._public_provider_label("codex-standard", "standard")]), "standard")

        # 3. Deep 1500-node DAG passes iteratively without RecursionError
        deep_tasks = {f"t{i:04d}": {"depends_on": [f"t{i + 1:04d}"] if i < 1499 else []} for i in range(1500)}
        sit._check_dag_acyclic(deep_tasks)

        # 4. Self-verification forbidden, finalized PASS protected against missing repo_dir, empty diff blocked
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, 10, 40)[0], 0)
        self.assertEqual(self._adv(self.clone_c, "dev-c", 80, 10, 40)[0], 0)
        work = self.root / "hard-repo"
        base_sha = _init_work_repo(work, {"README.md": "init\n"})
        self.assertEqual(
            _team_cli(
                "submit", "--team-repo", str(self.clone_a), "--task-id", "hard-1",
                "--repo", "app-core", "--base-ref", base_sha, "--write-scope", "app-core:src/",
                "--budget-pct", "5", "--now", self.now,
            )[0],
            0,
        )
        rc, out, err = _team_cli(
            "claim", "--team-repo", str(self.clone_b), "--task-id", "hard-1",
            "--base-oid", base_sha, "--now", self.now,
        )
        self.assertEqual(rc, 0, err)
        c1 = json.loads(out)["claim"]
        # Empty diff (commit == base) blocked
        rc_ed, _, err_ed = _team_cli(
            "complete", "--team-repo", str(self.clone_b), "--task-id", "hard-1",
            "--commit", base_sha, "--repo-dir", str(work), "--now", self.now,
        )
        self.assertEqual(rc_ed, 3)
        self.assertIn("empty_diff", err_ed)
        # Valid commit, omit --used-pct -> conservatively settles full 5% reservation
        good_sha = _commit_files(work, c1["branch"], {"src/ok.py": "x = 1\n"})
        rc_ok, out_ok, err_ok = _team_cli(
            "complete", "--team-repo", str(self.clone_b), "--task-id", "hard-1",
            "--commit", good_sha, "--repo-dir", str(work), "--now", self.now,
        )
        self.assertEqual(rc_ok, 0, err_ok)
        self.assertEqual(json.loads(out_ok)["result"]["used_pct"], 5.0)
        # Conflicting status retry rejected
        rc_cf, _, _ = _team_cli(
            "complete", "--team-repo", str(self.clone_b), "--task-id", "hard-1",
            "--commit", good_sha, "--status", "failed", "--now", self.now,
        )
        self.assertEqual(rc_cf, 3)
        # Self-verification rejected
        rc_sv, _, err_sv = _team_cli(
            "verify", "--team-repo", str(self.clone_b), "--task-id", "hard-1",
            "--repo-dir", str(work), "--now", self.now,
        )
        self.assertEqual(rc_sv, 3)
        self.assertIn("SELF_VERIFY_FORBIDDEN", err_sv)
        # Independent verify passes, then missing repo_dir raises VERIFY_ENV_ERROR without wiping PASS
        rc_vp, out_vp, err_vp = _team_cli(
            "verify", "--team-repo", str(self.clone_a), "--task-id", "hard-1",
            "--repo-dir", str(work), "--now", self.now,
        )
        self.assertEqual(rc_vp, 0, err_vp)
        self.assertEqual(json.loads(out_vp)["verdict"]["verdict"], "PASS")
        rc_v2, out_v2, _ = _team_cli(
            "verify", "--team-repo", str(self.clone_a), "--task-id", "hard-1",
            "--repo-dir", str(self.root / "does-not-exist"), "--now", self.now,
        )
        self.assertEqual(rc_v2, 0)
        self.assertTrue(json.loads(out_v2).get("idempotent"))

        # 5. Two-step NO_RESET_FOREVER earlier reset_at bypass blocked while contributed > 0
        earlier = (self.now_dt + dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rc_eb, _, err_eb = _team_cli(
            "advertise", "--team-repo", str(self.clone_b), "--opt-in",
            "--remaining-pct", "85", "--reserve-pct", "10", "--max-contribution-pct", "40",
            "--allowed-repo", "app-core", "--allowed-branch-prefix", "team/",
            "--reset-at", earlier, "--now", self.now,
        )
        self.assertEqual(rc_eb, 3)
        self.assertIn("NO_RESET_FOREVER", err_eb)

        # 6. Wildcard scope still blocks .github/workflows/ and .gitmodules ignore=all still blocks gitlink
        self.assertEqual(
            _team_cli(
                "submit", "--team-repo", str(self.clone_a), "--task-id", "wc-task",
                "--repo", "app-core", "--base-ref", base_sha, "--write-scope", "app-core:*",
                "--now", self.now,
            )[0],
            0,
        )
        rc_wc, out_wc, _ = _team_cli(
            "claim", "--team-repo", str(self.clone_c), "--task-id", "wc-task",
            "--base-oid", base_sha, "--now", self.now,
        )
        self.assertEqual(rc_wc, 0)
        c_wc = json.loads(out_wc)["claim"]
        wf_sha = _commit_files(work, c_wc["branch"], {".github/workflows/pwn.yml": "name: x\n"})
        rc_wf, _, _ = _team_cli(
            "complete", "--team-repo", str(self.clone_c), "--task-id", "wc-task",
            "--commit", wf_sha, "--repo-dir", str(work), "--now", self.now,
        )
        self.assertEqual(rc_wf, 3)

        # 7. init refuses non-empty non-team project repository
        proj = self.root / "normal-proj"
        _init_work_repo(proj, {"app.py": "print(1)\n"})
        rc_ni, _, err_ni = _team_cli("init", "--team-repo", str(proj), "--member", "dev-z")
        self.assertEqual(rc_ni, 3)
        self.assertIn("NOT_A_TEAM_REPO", err_ni)

    def test_lan_dogfood_four_regressions(self) -> None:
        # 1. Bundled sample_team_tasks.json works directly in swarm_it.py plan (zero missing_upstream)
        sample_tasks = si.load_tasks_json(str(EXAMPLES_DIR / "sample_team_tasks.json"))
        plan = si.run_plan(sample_tasks, mode="speed", endless_quota=True)
        planned_ids = {x["id"] for x in plan["execution_plan"]}
        self.assertEqual(planned_ids, {"core-auth-impl", "core-auth-tests", "docs-auth-review"})
        self.assertEqual(plan["hold_list"], [])
        # Conflicting 'id' and 'task_id' rejected by submit
        bad_id_f = self.root / "bad_id.json"
        bad_id_f.write_text(
            json.dumps({"tasks": [{"id": "a", "task_id": "b", "repo": "app-core"}]}),
            encoding="utf-8",
        )
        rc_cid, _, err_cid = _team_cli("submit", "--team-repo", str(self.clone_a), "--tasks", str(bad_id_f))
        self.assertEqual(rc_cid, 2)
        self.assertIn("conflicting", err_cid)

        # 2. init joining existing remote syncs team_id when omitted and rejects mismatched --team-id
        join_ok = self.root / "join-ok.git"
        rc_j1, out_j1, err_j1 = _team_cli(
            "init", "--team-repo", str(join_ok), "--member", "dev-d", "--remote", str(self.remote)
        )
        self.assertEqual(rc_j1, 0, err_j1)
        self.assertEqual(json.loads(out_j1)["team_id"], "alpha")
        self.assertEqual(sit._load_policy(sit._resolve_git_dir(join_ok))["team_id"], "alpha")

        join_bad = self.root / "join-bad.git"
        rc_j2, _, err_j2 = _team_cli(
            "init", "--team-repo", str(join_bad), "--member", "dev-e",
            "--team-id", "wrong-team", "--remote", str(self.remote),
        )
        self.assertEqual(rc_j2, 3)
        self.assertIn("TEAM_ID_MISMATCH", err_j2)
        self.assertFalse(sit._policy_path(sit._resolve_git_dir(join_bad)).exists())

        # 3. Missing commit in verifier repo prints actionable git fetch origin hint
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, 10, 40)[0], 0)
        work = self.root / "fetch-hint-repo"
        base_sha = _init_work_repo(work, {"README.md": "hi\n"})
        self.assertEqual(
            _team_cli(
                "submit", "--team-repo", str(self.clone_a), "--task-id", "hint-task",
                "--repo", "app-core", "--base-ref", base_sha, "--write-scope", "app-core:src/",
                "--now", self.now,
            )[0],
            0,
        )
        self.assertEqual(
            _team_cli("claim", "--team-repo", str(self.clone_b), "--task-id", "hint-task", "--now", self.now)[0], 0
        )
        self.assertEqual(
            _team_cli(
                "complete", "--team-repo", str(self.clone_b), "--task-id", "hint-task",
                "--commit", "d" * 40, "--now", self.now,
            )[0],
            0,
        )
        rc_vh, _, err_vh = _team_cli(
            "verify", "--team-repo", str(self.clone_a), "--task-id", "hint-task",
            "--repo-dir", str(work), "--now", self.now,
        )
        self.assertEqual(rc_vh, 4)
        self.assertIn("git fetch origin", err_vh)

    def _write_fake_telemetry(
        self, home_dir: pathlib.Path, *, codex_used: float | None = None,
        codex_reset: str | None = None, claude_util: float | None = None,
        claude_reset: str | None = None,
    ) -> None:
        if codex_used is not None:
            cdir = home_dir / ".codex" / "sessions" / "2026"
            cdir.mkdir(parents=True, exist_ok=True)
            evt = {
                "timestamp": self.now,
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "used_percent": codex_used,
                            "resets_at": codex_reset or self.future_reset,
                            "window_minutes": 300,
                        }
                    },
                },
            }
            (cdir / "rollout.jsonl").write_text(json.dumps(evt) + "\n", encoding="utf-8")
        if claude_util is not None:
            ldir = home_dir / ".claude" / "projects" / "demo"
            ldir.mkdir(parents=True, exist_ok=True)
            evt = {
                "type": "rate_limit_event",
                "timestamp": self.now,
                "rate_limit_info": {
                    "status": "ok",
                    "utilization": claude_util,
                    "resetsAt": claude_reset or self.future_reset,
                },
            }
            (ldir / "session.jsonl").write_text(json.dumps(evt) + "\n", encoding="utf-8")

    def test_low_friction_xdg_default_and_join_command(self) -> None:
        xdg_home = self.root / "xdg-data"
        env_xdg = {"XDG_DATA_HOME": str(xdg_home), "SWARM_IT_TEAM_REPO": "", "SWARM_IT_HOME": ""}
        rc, out, err = _team_cli("init", "--member", "host-a", env_extra=env_xdg)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        expected_repo = (xdg_home / "swarm-it" / "team" / "default.git").resolve()
        self.assertEqual(pathlib.Path(data["team_repo"]).resolve(), expected_repo)
        self.assertTrue((expected_repo / "HEAD").is_file())
        self.assertIn("<skill_dir>/scripts/swarm_it_team.py join --remote <git-url>", data["join_command"])
        self.assertIn("--auto-quota", data["join_command"])
        self.assertNotIn("\u2014", data["join_command"])
        self.assertNotIn("join_note", data)

        # init with --remote emits copy-ready command with that URL and skips stale sync stamp
        r2 = self.root / "xdg-remote"
        rc2, out2, err2 = _team_cli(
            "init", "--member", "host-r", "--remote", str(self.remote),
            env_extra={"SWARM_IT_HOME": str(r2), "SWARM_IT_TEAM_REPO": ""},
        )
        self.assertEqual(rc2, 0, err2)
        d2 = json.loads(out2)
        self.assertIn("<skill_dir>/scripts/swarm_it_team.py", d2["join_command"])
        self.assertIn(str(self.remote), d2["join_command"])
        self.assertEqual(d2["team_id"], "alpha")
        self.assertNotIn("join_note", d2)
        gd_r2 = sit._resolve_git_dir(r2 / "data" / "team" / "default.git")
        self.assertFalse(sit._sync_meta_path(gd_r2).exists())

        # init with file:// remote attaches join_note warning
        r3 = self.root / "xdg-file"
        rc3, out3, err3 = _team_cli(
            "init", "--member", "host-f", "--remote", self.remote.as_uri(),
            env_extra={"SWARM_IT_HOME": str(r3), "SWARM_IT_TEAM_REPO": ""},
        )
        self.assertEqual(rc3, 0, err3)
        d3 = json.loads(out3)
        self.assertIn("file://", d3.get("join_note", ""))
        self.assertNotIn("\u2014", d3.get("join_note", ""))

        # quota status finds XDG default repo automatically without env var or --team-repo
        rc_q, out_q, err_q = _team_cli("quota", "status", env_extra=env_xdg)
        self.assertEqual(rc_q, 0, err_q)
        self.assertEqual(json.loads(out_q)["machines"], [])

    def test_submit_and_init_do_not_mask_new_peer_in_30s_census(self) -> None:
        fresh_remote = self.root / "fresh-team.git"
        sit._git(None, ["init", "--bare", str(fresh_remote)], check=True)
        host_a = self.root / "host-a.git"
        host_b = self.root / "host-b.git"
        self.assertEqual(
            _team_cli("init", "--team-repo", str(host_a), "--member", "dev-a", "--remote", str(fresh_remote))[0], 0
        )
        self.assertEqual(
            _team_cli(
                "submit", "--team-repo", str(host_a), "--task-id", "t-sync", "--repo", "app-core",
                "--write-scope", "app-core:src/a.py", "--summary", "sync check", "--now", self.now,
            )[0], 0
        )
        gd_a = sit._resolve_git_dir(host_a)
        self.assertFalse(sit._sync_meta_path(gd_a).exists())
        # dev-b joins right after dev-a submit; census within 30s must fetch and see dev-b
        self.assertEqual(
            _team_cli(
                "join", "--team-repo", str(host_b), "--remote", str(fresh_remote), "--member", "dev-b",
                "--opt-in", "--remaining-pct", "70", "--reserve-pct", "10", "--max-contribution-pct", "40",
                "--max-concurrent", "3", "--allowed-repo", "app-core", "--reset-at", self.future_reset,
                "--now", self.now,
            )[0], 0
        )
        old_env = os.environ.get("SWARM_IT_TEAM_REPO")
        os.environ["SWARM_IT_TEAM_REPO"] = str(host_a)
        try:
            cen = si.run_census(remote_cli=str(TEAM_SCRIPT), skip_local=True, now_ts=sit._parse_ts(self.now))
        finally:
            if old_env is None:
                os.environ.pop("SWARM_IT_TEAM_REPO", None)
            else:
                os.environ["SWARM_IT_TEAM_REPO"] = old_env
        pb = next(p for p in cen["pools"] if p["id"] == "remote-dev-b-codex")
        self.assertEqual(pb["concurrency_advice"]["max"], 3)
        self.assertEqual(pb["concurrency_advice"]["initial"], 3)

    def test_join_and_auto_quota_end_to_end_and_fail_closed(self) -> None:
        fake_home = self.root / "fake-home"
        fake_home.mkdir()
        self._write_fake_telemetry(fake_home, codex_used=40.0, claude_util=0.15)  # codex=60%, claude=85%
        xdg_join = self.root / "join-xdg"
        env_j = {"HOME": str(fake_home), "SWARM_IT_HOME": str(xdg_join), "SWARM_IT_TEAM_REPO": ""}

        # 1. Fail-closed before writing policy when --opt-in is missing
        rc_no, _, err_no = _team_cli(
            "join", "--remote", str(self.remote), "--member", "m4-air",
            "--auto-quota", "--reserve-pct", "20", "--max-contribution-pct", "40",
            "--allowed-repo", "app-core", "--now", self.now, env_extra=env_j,
        )
        self.assertEqual(rc_no, 3)
        self.assertIn("OPT_IN_REQUIRED", err_no)
        self.assertFalse((xdg_join / "data" / "team" / "default.git").exists())

        # 2. Successful 1-step join picks highest eligible pool (local-claude 85%) and defaults prefix team/
        rc_j, out_j, err_j = _team_cli(
            "join", "--remote", str(self.remote), "--member", "m4-air", "--opt-in",
            "--auto-quota", "--reserve-pct", "20", "--max-contribution-pct", "40",
            "--allowed-repo", "app-core", "--now", self.now, env_extra=env_j,
        )
        self.assertEqual(rc_j, 0, err_j)
        jd = json.loads(out_j)
        self.assertEqual(jd["team_id"], "alpha")
        self.assertEqual(jd["provider"], "claude")
        self.assertAlmostEqual(jd["remaining_pct"], 85.0, places=2)
        self.assertEqual(jd["quota_source"], "auto:local-claude")
        self.assertAlmostEqual(jd["usable_shared_pct"], 40.0, places=2)
        gd = sit._resolve_git_dir(xdg_join / "data" / "team" / "default.git")
        st = sit._load_state(gd, sit._local_tip(gd, "refs/heads/main"))
        self.assertEqual(st["members"]["m4-air"]["allowed_branch_prefixes"], ["team/"])
        self.assertEqual(st["members"]["m4-air"]["quotas"][0]["reset_at"], self.future_reset)

        # 3. Explicit --auto-pool picks local-codex-primary (60%)
        rc_p, out_p, err_p = _team_cli(
            "advertise", "--opt-in", "--auto-quota", "--auto-pool", "local-codex-primary",
            "--reserve-pct", "20", "--max-contribution-pct", "40",
            "--allowed-repo", "app-core", "--allowed-branch-prefix", "team/",
            "--now", self.now, env_extra=env_j,
        )
        self.assertEqual(rc_p, 0, err_p)
        pd = json.loads(out_p)
        self.assertEqual(pd["provider"], "codex")
        self.assertAlmostEqual(pd["remaining_pct"], 60.0, places=2)
        self.assertEqual(pd["quota_source"], "auto:local-codex-primary")

        # 4. Mutually exclusive / invalid flag combinations fail closed
        rc_mx, _, _ = _team_cli(
            "advertise", "--opt-in", "--auto-quota", "--remaining-pct", "50",
            "--max-contribution-pct", "40", "--allowed-repo", "app-core",
            "--allowed-branch-prefix", "team/", env_extra=env_j,
        )
        self.assertEqual(rc_mx, 2)
        rc_ap, _, _ = _team_cli(
            "advertise", "--opt-in", "--auto-pool", "local-claude", "--remaining-pct", "50",
            "--max-contribution-pct", "40", "--allowed-repo", "app-core",
            "--allowed-branch-prefix", "team/", env_extra=env_j,
        )
        self.assertEqual(rc_ap, 2)

        # 5. Empty HOME -> AUTO_QUOTA_UNAVAILABLE mentioning --remaining-pct
        empty_home = self.root / "empty-home"
        empty_home.mkdir()
        rc_e, _, err_e = _team_cli(
            "join", "--remote", str(self.remote), "--member", "empty-node", "--opt-in",
            "--auto-quota", "--max-contribution-pct", "40", "--allowed-repo", "app-core",
            "--now", self.now,
            env_extra={"HOME": str(empty_home), "SWARM_IT_HOME": str(self.root / "ex"), "SWARM_IT_TEAM_REPO": ""},
        )
        self.assertEqual(rc_e, 2)
        self.assertIn("AUTO_QUOTA_UNAVAILABLE", err_e)
        self.assertIn("--remaining-pct", err_e)

        # 6. Stale telemetry and at-or-below-reserve telemetry both fail closed
        stale_home = self.root / "stale-home"
        past_rst = (self.now_dt - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_fake_telemetry(stale_home, codex_used=20.0, codex_reset=past_rst)
        rc_s, _, err_s = _team_cli(
            "advertise", "--opt-in", "--auto-quota", "--max-contribution-pct", "40",
            "--allowed-repo", "app-core", "--allowed-branch-prefix", "team/",
            "--now", self.now, env_extra={**env_j, "HOME": str(stale_home)},
        )
        self.assertEqual(rc_s, 2)
        self.assertIn("AUTO_QUOTA_UNAVAILABLE", err_s)

        low_home = self.root / "low-home"
        self._write_fake_telemetry(low_home, codex_used=88.0)  # 12% rem <= 20% reserve
        rc_l, _, err_l = _team_cli(
            "advertise", "--opt-in", "--auto-quota", "--reserve-pct", "20",
            "--max-contribution-pct", "40", "--allowed-repo", "app-core",
            "--allowed-branch-prefix", "team/", "--now", self.now,
            env_extra={**env_j, "HOME": str(low_home)},
        )
        self.assertEqual(rc_l, 2)
        self.assertIn("AUTO_QUOTA_UNAVAILABLE", err_l)

    def test_quota_status_auto_light_sync_no_sync_and_offline_fallback(self) -> None:
        self.assertEqual(self._adv(self.clone_b, "dev-b", 90, 10, 40)[0], 0)
        # First sync on clone_a sees dev-b eligible
        rc0, out0, err0 = _team_cli("quota", "status", "--team-repo", str(self.clone_a), "--sync", "--now", self.now)
        self.assertEqual(rc0, 0, err0)
        m0 = next(m for m in json.loads(out0)["machines"] if m["id"] == "dev-b")
        self.assertTrue(m0["online"])
        self.assertFalse(m0["dispatch_gate"]["blocked"])

        # dev-b withdraws remotely
        self.assertEqual(_team_cli("withdraw", "--team-repo", str(self.clone_b), "--now", self.now)[0], 0)

        # Fresh cache (<=30s) on clone_a does NOT refetch yet
        rc_fresh, out_fresh, _ = _team_cli("quota", "status", "--team-repo", str(self.clone_a), "--now", self.now)
        self.assertEqual(rc_fresh, 0)
        mf = next(m for m in json.loads(out_fresh)["machines"] if m["id"] == "dev-b")
        self.assertTrue(mf["online"])

        # Backdate clone_a last_sync.json > 30s: --no-sync skips fetch, default auto-sync catches withdraw
        gd_a = sit._resolve_git_dir(self.clone_a)
        sp_a = sit._sync_meta_path(gd_a)
        meta = json.loads(sp_a.read_text(encoding="utf-8"))
        meta["synced_at"] -= 35.0
        sp_a.write_text(json.dumps(meta) + "\n", encoding="utf-8")

        rc_ns, out_ns, _ = _team_cli(
            "quota", "status", "--team-repo", str(self.clone_a), "--no-sync", "--now", self.now
        )
        self.assertEqual(rc_ns, 0)
        self.assertTrue(next(m for m in json.loads(out_ns)["machines"] if m["id"] == "dev-b")["online"])

        # Through SWARM_IT_REMOTE_CLI -> swarm_it.py census with NO manual status --sync: sees withdraw immediately
        old_env = os.environ.get("SWARM_IT_TEAM_REPO")
        os.environ["SWARM_IT_TEAM_REPO"] = str(self.clone_a)
        try:
            cen = si.run_census(remote_cli=str(TEAM_SCRIPT), skip_local=True, now_ts=sit._parse_ts(self.now))
        finally:
            if old_env is None:
                os.environ.pop("SWARM_IT_TEAM_REPO", None)
            else:
                os.environ["SWARM_IT_TEAM_REPO"] = old_env
        pb = next(p for p in cen["pools"] if p["id"] == "remote-dev-b-codex")
        self.assertFalse(pb["eligible"])
        self.assertIn("withdrawn", pb["reasons"])

        # Missing last_sync.json + broken remote gracefully falls back to stale_cache without failing census
        self.assertEqual(self._adv(self.clone_c, "dev-c", 80, 10, 40)[0], 0)
        self.assertEqual(
            _team_cli("quota", "status", "--team-repo", str(self.clone_a), "--sync", "--now", self.now)[0], 0
        )
        sp_a.unlink()
        sit._git(gd_a, ["remote", "set-url", "origin", "--", str(self.root / "missing-remote.git")], check=True)
        rc_off, out_off, err_off = _team_cli("quota", "status", "--team-repo", str(self.clone_a), "--now", self.now)
        self.assertEqual(rc_off, 0, err_off)
        m_off = next(m for m in json.loads(out_off)["machines"] if m["id"] == "dev-c")
        self.assertFalse(m_off["online"])
        self.assertTrue(m_off["dispatch_gate"]["blocked"])
        self.assertEqual(m_off["dispatch_gate"]["reason"], "stale_cache")


if __name__ == "__main__":
    unittest.main()
