"""Three-axis deterministic unit and integration tests for Rolling Sprint Loop."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = pathlib.Path(__file__).resolve().parents[1] / "skills" / "swarm-it" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from swarm_it_lib import governor as gov  # noqa: E402
from swarm_it_lib import sprint_loop as sl  # noqa: E402

CLI = SCRIPT_DIR / "swarm_it.py"


def _git(cwd: pathlib.Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@localhost",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@localhost",
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    pr = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=False)
    if pr.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {pr.stderr}")
    return pr.stdout.strip()


def _init_repo(root: pathlib.Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "src" / "b.py").write_text("OTHER = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")
    return _git(root, "rev-parse", "HEAD")


def _run_cli(args: list, payload: object = None, *, test_clock: bool = True,
             extra_env: object = None) -> tuple:
    inp = json.dumps(payload) if payload is not None else None
    env = dict(os.environ)
    if test_clock:
        env["SWARM_IT_ALLOW_TEST_CLOCK"] = "1"
    else:
        env.pop("SWARM_IT_ALLOW_TEST_CLOCK", None)
    if extra_env:
        env.update(extra_env)
    pr = subprocess.run([sys.executable, "-B", str(CLI), "governor", *args],
                        input=inp, capture_output=True, text=True, env=env, check=False)
    raw = pr.stdout.strip() or pr.stderr.strip()
    data = json.loads(raw) if raw.startswith("{") else {"raw": raw}
    return (pr.returncode, data)


def _fresh_pool(rem: float = 80.0, wall: float = 1_800_000_000.0, *,
                pid: str = "codex-main", acct: str = "acct1", win: str = "primary",
                reset_at: str = "2027-01-20T00:00:00Z", gen: str = "g1", **extra: object) -> dict:
    ts = dt.datetime.fromtimestamp(wall, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
    return {"id": pid, "account_id": acct, "window_id": win, "remaining_pct": rem,
            "telemetry_at": ts, "reset_at": reset_at, "reset_provenance": "authoritative",
            "generation": gen, **extra}


def _write_cand(rd: pathlib.Path, did: str, wt: pathlib.Path, **extra: object) -> pathlib.Path:
    cdir = rd / "attempts" / did
    cdir.mkdir(parents=True, exist_ok=True)
    cp = cdir / "candidate.json"
    obj = {"schema": sl.CANDIDATE_SCHEMA, "dispatch_id": did, "worktree": str(wt), "summary": "ok", **extra}
    cp.write_text(json.dumps(obj), encoding="utf-8")
    return cp


class TestSprintLoopStopEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.t0 = 1_800_000_000.0
        self.reset_ts = dt.datetime.fromtimestamp(self.t0 + 3600.0, tz=dt.timezone.utc).isoformat()
        self.pool_def = _fresh_pool(80.0, self.t0, reset_at=self.reset_ts)
        self.wins, _ = sl._build_windows([self.pool_def], 10.0, self.t0)
        self.pol = {"stop_on_reset": True, "stop_at_remaining_pct": 10.0,
                    "max_spend_pct": None, "max_tokens": None, "max_telemetry_age_s": 120.0}
        self.cp = {"init_utc": self.t0, "deadline_utc": None, "remaining_s": None, "last_wall_utc": self.t0,
                   "last_mono_s": 100.0, "last_mono_epoch": "ep1", "clock_hold_since": None,
                   "telemetry_hold_since": None, "windows": self.wins, "observed_tokens": 0.0,
                   "reserved_tokens": 0.0, "stop_code": None, "stop_mode": None, "stop_reasons": [], "stop_at": None}

    def test_reset_boundary_epoch_shift_and_jump(self) -> None:
        # Authoritative reset boundary crossed
        r1 = sl.evaluate_stop(self.pol, self.cp, {"pools": [_fresh_pool(75.0, self.t0 + 3601.0,
                              reset_at=self.reset_ts)]}, {"wall_utc": self.t0 + 3601.0, "mono_s": 3701.0,
                              "mono_epoch": "ep1"})
        self.assertEqual(r1["stop_code"], "STOP_QUOTA_RESET_DETECTED")
        self.assertEqual(r1["stop_mode"], "IMMEDIATE_STOP")

        # Small 98->100 reset caught via generation change
        p98 = _fresh_pool(98.0, self.t0, reset_at=self.reset_ts, gen="g1")
        wins2, _ = sl._build_windows([p98], 10.0, self.t0)
        cp2 = {**self.cp, "windows": wins2}
        r2 = sl.evaluate_stop(self.pol, cp2, {"pools": [_fresh_pool(100.0, self.t0 + 10.0,
                              reset_at=self.reset_ts, gen="g2")]}, {"wall_utc": self.t0 + 10.0, "mono_s": 110.0,
                              "mono_epoch": "ep1"})
        self.assertEqual(r2["stop_code"], "STOP_QUOTA_RESET_DETECTED")

        # +15pp jump holds first, confirms after 15s, refund clears, immediate flag stops immediately
        p50 = _fresh_pool(50.0, self.t0, reset_at=self.reset_ts)
        wins3, _ = sl._build_windows([p50], 10.0, self.t0)
        cp3 = {**self.cp, "windows": wins3}
        rh = sl.evaluate_stop(self.pol, cp3, {"pools": [_fresh_pool(70.0, self.t0 + 5.0, reset_at=self.reset_ts)]},
                              {"wall_utc": self.t0 + 5.0, "mono_s": 105.0, "mono_epoch": "ep1"})
        self.assertEqual(rh["action"], "hold")
        self.assertIn("HOLD_RESET_CONFIRM", rh["hold_reasons"])
        rc = sl.evaluate_stop(self.pol, rh["checkpoint"],
                              {"pools": [_fresh_pool(70.0, self.t0 + 25.0, reset_at=self.reset_ts)]},
                              {"wall_utc": self.t0 + 25.0, "mono_s": 125.0, "mono_epoch": "ep1"})
        self.assertEqual(rc["stop_code"], "STOP_QUOTA_RESET_DETECTED")

        rr = sl.evaluate_stop(self.pol, rh["checkpoint"],
                              {"pools": [_fresh_pool(70.0, self.t0 + 25.0, reset_at=self.reset_ts)],
                               "refund_acks": {"acct1:primary": True}},
                              {"wall_utc": self.t0 + 25.0, "mono_s": 125.0, "mono_epoch": "ep1"})
        self.assertEqual(rr["action"], "continue")

        ri = sl.evaluate_stop({**self.pol, "stop_on_jump_immediate": True}, cp3,
                              {"pools": [_fresh_pool(70.0, self.t0 + 5.0, reset_at=self.reset_ts)]},
                              {"wall_utc": self.t0 + 5.0, "mono_s": 105.0, "mono_epoch": "ep1"})
        self.assertEqual(ri["stop_code"], "STOP_QUOTA_RESET_DETECTED")

    def test_until_deadline_rollback_and_clock_hold(self) -> None:
        self.assertAlmostEqual(sl._parse_until("+30m", self.t0), self.t0 + 1800.0)
        iso_z = dt.datetime.fromtimestamp(self.t0 + 600, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
        self.assertAlmostEqual(sl._parse_until(iso_z, self.t0), self.t0 + 600.0)
        hhmm_dt = dt.datetime.fromtimestamp(self.t0 + 3600, tz=dt.timezone.utc)
        if hhmm_dt.date() == dt.datetime.fromtimestamp(self.t0, tz=dt.timezone.utc).date():
            self.assertGreater(sl._parse_until(hhmm_dt.strftime("%H:%M"), self.t0), self.t0)
        for bad in ("", "2027-01-20T12:00:00", "+0m", "00:00", "not-a-time"):
            with self.assertRaises(gov.GovError) as ctx:
                sl._parse_until(bad, self.t0)
            self.assertEqual(ctx.exception.code, gov.EXIT_BAD_INPUT)

        # Wall rollback cannot extend remaining_s
        cp = {**self.cp, "deadline_utc": self.t0 + 100.0, "remaining_s": 100.0}
        r1 = sl.evaluate_stop(self.pol, cp, {"pools": [_fresh_pool(70.0, self.t0 + 60.0, reset_at=self.reset_ts)]},
                              {"wall_utc": self.t0 + 60.0, "mono_s": 160.0, "mono_epoch": "ep1"})
        self.assertAlmostEqual(r1["checkpoint"]["remaining_s"], 40.0)
        r_back = sl.evaluate_stop(self.pol, r1["checkpoint"],
                                  {"pools": [_fresh_pool(70.0, self.t0 - 10.0, reset_at=self.reset_ts)]},
                                  {"wall_utc": self.t0 - 10.0, "mono_s": 210.0, "mono_epoch": "ep1"})
        self.assertEqual(r_back["stop_code"], "STOP_USER_DEADLINE_REACHED")
        self.assertIn("HOLD_CLOCK", r_back["hold_reasons"])

        # Persistent clock gap hits STOP_CLOCK_UNRELIABLE after 60s
        r_gap1 = sl.evaluate_stop(self.pol, self.cp,
                                  {"pools": [_fresh_pool(70.0, self.t0 + 200.0, reset_at=self.reset_ts)]},
                                  {"wall_utc": self.t0 + 200.0, "mono_s": 110.0, "mono_epoch": "ep1"})
        self.assertIn("HOLD_CLOCK", r_gap1["hold_reasons"])
        r_gap2 = sl.evaluate_stop(self.pol, r_gap1["checkpoint"],
                                  {"pools": [_fresh_pool(70.0, self.t0 + 270.0, reset_at=self.reset_ts)]},
                                  {"wall_utc": self.t0 + 270.0, "mono_s": 180.0, "mono_epoch": "ep1"})
        self.assertEqual(r_gap2["stop_code"], "STOP_CLOCK_UNRELIABLE")

    def test_floor_clamp_multipool_no_avg_budget_tokens_and_stale(self) -> None:
        pa = _fresh_pool(90.0, self.t0, pid="pA", acct="a1", win="w1", reset_at=self.reset_ts)
        pb = _fresh_pool(50.0, self.t0, pid="pB", acct="a2", win="w2", reset_at=self.reset_ts)
        pb_alias = _fresh_pool(50.0, self.t0, pid="pB2", acct="a2", win="w2", reset_at=self.reset_ts)
        wins, warns = sl._build_windows([pa, pb, pb_alias], 3.0, self.t0)
        self.assertEqual(len(wins), 2)
        self.assertTrue(any("CLAMPED_FLOOR" in w for w in warns))
        self.assertEqual(wins["a2:w2"]["effective_floor"], 10.0)

        # No cross-pool averaging: pA=90%, pB=9.5% must STOP
        cp = {**self.cp, "windows": wins}
        obs_low = {"pools": [_fresh_pool(90.0, self.t0 + 5, pid="pA", acct="a1", win="w1", reset_at=self.reset_ts),
                             _fresh_pool(9.5, self.t0 + 5, pid="pB", acct="a2", win="w2", reset_at=self.reset_ts)]}
        rf = sl.evaluate_stop(self.pol, cp, obs_low, {"wall_utc": self.t0 + 5, "mono_s": 105.0, "mono_epoch": "ep1"})
        self.assertEqual(rf["stop_code"], "STOP_QUOTA_FLOOR_REACHED")

        # Spend tracking ignores positive delta refund & stops on max_spend_pct including reservation
        pol_sp = {**self.pol, "max_spend_pct": 25.0}
        rs1 = sl.evaluate_stop(pol_sp, self.cp,
                               {"pools": [_fresh_pool(60.0, self.t0 + 5, reset_at=self.reset_ts)]},
                               {"wall_utc": self.t0 + 5, "mono_s": 105.0, "mono_epoch": "ep1"})
        self.assertEqual(rs1["action"], "continue")
        self.assertAlmostEqual(rs1["checkpoint"]["windows"]["acct1:primary"]["observed_spend_pp"], 20.0)
        rs2 = sl.evaluate_stop(pol_sp, rs1["checkpoint"],
                               {"pools": [_fresh_pool(54.0, self.t0 + 10, reset_at=self.reset_ts)]},
                               {"wall_utc": self.t0 + 10, "mono_s": 110.0, "mono_epoch": "ep1"})
        self.assertEqual(rs2["stop_code"], "STOP_QUOTA_BUDGET_REACHED")

        # Token cap
        rt = sl.evaluate_stop({**self.pol, "max_tokens": 1000}, self.cp,
                              {"pools": [_fresh_pool(75.0, self.t0 + 5, reset_at=self.reset_ts)],
                               "tokens_total": 1000},
                              {"wall_utc": self.t0 + 5, "mono_s": 105.0, "mono_epoch": "ep1"})
        self.assertEqual(rt["stop_code"], "STOP_QUOTA_BUDGET_REACHED")

        # Stale/missing telemetry holds and replayed sample does NOT reset grace timer
        st1 = sl.evaluate_stop(self.pol, self.cp, {"pools": []},
                               {"wall_utc": self.t0 + 10, "mono_s": 110.0, "mono_epoch": "ep1"})
        self.assertEqual(st1["action"], "hold")
        self.assertIn("HOLD_TELEMETRY_STALE", st1["hold_reasons"])
        old_ts = dt.datetime.fromtimestamp(self.t0 - 200.0, tz=dt.timezone.utc).isoformat()
        st2 = sl.evaluate_stop(self.pol, st1["checkpoint"],
                               {"pools": [{**self.pool_def, "telemetry_at": old_ts}]},
                               {"wall_utc": self.t0 + 75, "mono_s": 175.0, "mono_epoch": "ep1"})
        self.assertEqual(st2["stop_code"], "STOP_TELEMETRY_UNAVAILABLE")

        # NaN remaining rejected fail-closed
        st_nan = sl.evaluate_stop(self.pol, self.cp, {"pools": [{**self.pool_def, "remaining_pct": float("nan")}]},
                                  {"wall_utc": self.t0 + 5, "mono_s": 105.0, "mono_epoch": "ep1"})
        self.assertEqual(st_nan["action"], "hold")

        # First-to-fire composite priority: floor > deadline > reset
        both = sl.evaluate_stop(
            self.pol, {**self.cp, "deadline_utc": self.t0 + 1, "remaining_s": 1.0},
            {"pools": [_fresh_pool(9.0, self.t0 + 4000.0, reset_at=self.reset_ts)]},
            {"wall_utc": self.t0 + 4000.0, "mono_s": 4100.0, "mono_epoch": "ep1"},
        )
        self.assertEqual(both["stop_code"], "STOP_QUOTA_FLOOR_REACHED")
        self.assertIn("STOP_USER_DEADLINE_REACHED", both["stop_reasons"])
        self.assertIn("STOP_QUOTA_RESET_DETECTED", both["stop_reasons"])


class TestSprintLoopE2E(unittest.TestCase):
    def test_e2e_rolling_merge_refill_replay_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo, rd = base / "repo", base / "run"
            origin = _init_repo(repo)
            t0 = 1_800_000_000.0
            reset_iso = dt.datetime.fromtimestamp(t0 + 7200, tz=dt.timezone.utc).isoformat()
            vcmd = [sys.executable, "-B", "-c", "import pathlib; assert pathlib.Path('src/a.py').exists()"]
            init_rc, init_out = _run_cli(
                ["sprint-init", "--run-dir", str(rd), "--repo-cwd", str(repo),
                 "--until", "+60m", "--stop-at-remaining-pct", "3.0"],
                {"goal": "Rolling sprint E2E", "goal_key": "gk1", "now_utc": t0,
                 "verify_cmds": [vcmd],
                 "enrolled_pools": [_fresh_pool(85.0, t0, reset_at=reset_iso)],
                 "candidates": [{"id": "t1", "issue_id": "i1", "writes": ["src/a.py"],
                                 "evidence": "bug in a.py", "est_spend_pp": 5.0}]},
            )
            self.assertEqual(init_rc, 0, init_out)
            fence, rev = init_out["fence"], init_out["rev"]
            self.assertTrue(any("CLAMPED_FLOOR" in w for w in init_out["warnings"]))
            st_obj = json.loads((rd / "state.json").read_text(encoding="utf-8"))
            for k in st_obj:
                self.assertNotIn("token", k.lower())
                self.assertNotIn("key", k.lower())

            # Ordinary gov_apply blocked on sprint run
            with self.assertRaises(gov.GovError) as blk:
                gov.gov_apply(str(rd), fence, [{"type": "note", "kind": "next", "text": "bypass"}])
            self.assertIn("SPRINT_MANAGED_RUN", blk.exception.msg)

            # Tick 1 dispatches t1
            obs = {"pools": [_fresh_pool(80.0, t0 + 10, reset_at=reset_iso)]}
            rc1, tk1 = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", fence, "--expect-rev", str(rev),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 10, "mono_s": 10.0, "observations": obs,
                 "capacity": {"target": 2, "slots": {"code_edit": 2}}},
            )
            self.assertEqual(rc1, 0, tk1)
            self.assertTrue(tk1["spawn"])
            did1, rev = tk1["dispatch"]["dispatch_id"], tk1["rev"]

            # Stale expect_rev fails with exit 4
            rc_cas, _ = _run_cli(["sprint-tick", "--run-dir", str(rd), "--fence", fence,
                                  "--expect-rev", str(rev - 1), "--repo-cwd", str(repo)], {})
            self.assertEqual(rc_cas, gov.EXIT_FENCE)

            # Worker 1 commits in isolated worktree & stages candidate.json
            wt1 = base / "wt1"
            _git(repo, "worktree", "add", "-b", "w1", str(wt1), origin)
            (wt1 / "src" / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(wt1, "add", "src/a.py")
            _git(wt1, "commit", "-m", "update a")
            c1_oid = _git(wt1, "rev-parse", "HEAD")
            _write_cand(rd, did1, wt1)

            # sprint-status wakes on candidate.json
            sr, s_out = _run_cli(["sprint-status", "--run-dir", str(rd), "--fence", fence])
            self.assertEqual(sr, gov.EXIT_WAKE)
            self.assertIn(f"candidate:{did1}", s_out["wake"])

            # Tick 2 verifies, publishes C1, runs refill_scan, admits & dispatches t2
            rc2, tk2 = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", fence, "--expect-rev", str(rev),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 20, "mono_s": 20.0, "observations": obs,
                 "staged": [{"dispatch_id": did1, "worktree": str(wt1)}],
                 "candidates": [{"id": "t2", "issue_id": "i2", "writes": ["src/b.py"],
                                 "evidence": "new gap after c1"}],
                 "capacity": {"target": 2, "slots": {"code_edit": 2}}},
            )
            self.assertEqual(rc2, 0, tk2)
            self.assertEqual(tk2["expected_oid"], c1_oid)
            sc_acts = [a for a in tk2["actions"] if a["type"] == "refill_scan"]
            self.assertTrue(sc_acts and "hotspots" in sc_acts[0] and "disjoint_lanes" in sc_acts[0])
            self.assertIn("src/a.py", sc_acts[0]["changed_at_head"])
            self.assertTrue(tk2["spawn"])
            did2, rev = tk2["dispatch"]["dispatch_id"], tk2["rev"]

            # Worker 2 commits on C1 -> published as C2
            wt2 = base / "wt2"
            _git(repo, "worktree", "add", "-b", "w2", str(wt2), c1_oid)
            (wt2 / "src" / "b.py").write_text("OTHER = 2\n", encoding="utf-8")
            _git(wt2, "add", "src/b.py")
            _git(wt2, "commit", "-m", "update b")
            c2_oid = _git(wt2, "rev-parse", "HEAD")
            _write_cand(rd, did2, wt2)

            rc3, tk3 = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", fence, "--expect-rev", str(rev),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 30, "mono_s": 30.0, "observations": obs,
                 "staged": [{"dispatch_id": did2, "worktree": str(wt2)}],
                 "capacity": {"target": 2, "slots": {"code_edit": 2}}},
            )
            self.assertEqual(rc3, 0, tk3)
            self.assertEqual(tk3["expected_oid"], c2_oid)
            rev = tk3["rev"]

            # 2 eligible empty refill rounds (>=60s apart) trigger STOP_NO_VALUE_TASKS
            rc4, tk4 = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", fence, "--expect-rev", str(rev),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 40, "mono_s": 40.0, "observations": obs, "refill_attempted": True,
                 "capacity": {"target": 2, "slots": {"code_edit": 2}}},
            )
            self.assertEqual(rc4, 0, tk4)
            self.assertEqual(tk4["empty_rounds"], 1)
            # Probe failure does NOT increment empty_rounds
            rc4b, tk4b = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", fence, "--expect-rev", str(tk4["rev"]),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 110, "mono_s": 110.0, "observations": obs, "refill_attempted": True,
                 "scan_ok": False, "capacity": {"target": 2, "slots": {"code_edit": 2}}},
            )
            self.assertEqual(tk4b["empty_rounds"], 1)
            rc5, tk5 = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", fence, "--expect-rev", str(tk4b["rev"]),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 120, "mono_s": 120.0, "observations": obs, "refill_attempted": True,
                 "capacity": {"target": 2, "slots": {"code_edit": 2}}},
            )
            self.assertEqual(rc5, 0, tk5)
            self.assertEqual(tk5["stop_code"], "STOP_NO_VALUE_TASKS")
            self.assertEqual(tk5["status"], "CLOSED")

    def test_negative_controls_scope_slots_paid_handoff_and_replay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo, rd = base / "repo", base / "run"
            origin = _init_repo(repo)
            t0 = 1_800_000_000.0
            reset_iso = dt.datetime.fromtimestamp(t0 + 7200, tz=dt.timezone.utc).isoformat()

            # Checked-out branch rejected
            rc_bad_ref, _ = _run_cli(
                ["sprint-init", "--run-dir", str(base / "r_ref"), "--repo-cwd", str(repo),
                 "--target-ref", "refs/heads/main"], {"goal": "bad ref"})
            self.assertEqual(rc_bad_ref, gov.EXIT_BAD_INPUT)

            # Unmetered max-tokens rejected
            rc_tok, _ = _run_cli(
                ["sprint-init", "--run-dir", str(base / "r_tok"), "--repo-cwd", str(repo), "--max-tokens", "5000"],
                {"goal": "tok", "enrolled_pools": [_fresh_pool(80.0, t0, reset_at=reset_iso)]})
            self.assertEqual(rc_tok, gov.EXIT_BAD_INPUT)

            # Expired/naive --until rejected
            rc_u, _ = _run_cli(
                ["sprint-init", "--run-dir", str(base / "r_u"), "--repo-cwd", str(repo),
                 "--until", "2020-01-01T00:00:00Z"], {"goal": "u"})
            self.assertEqual(rc_u, gov.EXIT_BAD_INPUT)

            # Legacy action rejects sprint flags
            rc_lg, _ = _run_cli(["init", "--run-dir", str(base / "r_lg"), "--until", "+10m"], {"goal": "x"})
            self.assertEqual(rc_lg, gov.EXIT_BAD_INPUT)

            # Init sprint with paid="false" string (must reject!), generic audit (must reject!), T1 on lean
            _, out = _run_cli(
                ["sprint-init", "--run-dir", str(rd), "--repo-cwd", str(repo)],
                {"goal": "Neg controls", "goal_key": "gk", "now_utc": t0,
                 "forbidden_prefixes": ["custom_forbid/"],
                 "enrolled_pools": [_fresh_pool(80.0, t0, reset_at=reset_iso)],
                 "candidates": [
                     {"id": "filler-flagship-cold-audit", "writes": ["src/a.py"], "evidence": "vague"},
                     {"id": "t_ok", "issue_id": "ok1", "writes": ["src/a.py"], "evidence": "real bug"},
                     {"id": "t_b", "issue_id": "ok2", "writes": ["src/b.py"], "evidence": "real bug 2"},
                 ]},
            )
            fence, rev = out["fence"], out["rev"]
            self.assertEqual(out["admitted"], 2)
            obs = {"pools": [_fresh_pool(80.0, t0 + 10, reset_at=reset_iso)]}

            # Zero slots must NOT return spawn: true
            _, tk_z = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", fence, "--expect-rev", str(rev),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 10, "mono_s": 10.0, "observations": obs,
                 "capacity": {"target": 0, "slots": {"code_edit": 0}}},
            )
            self.assertFalse(tk_z["spawn"])
            rev = tk_z["rev"]

            # Dispatch t_ok
            _, tk_a = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", fence, "--expect-rev", str(rev),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 11, "mono_s": 11.0, "observations": obs,
                 "capacity": {"target": 2, "slots": {"code_edit": 2}}},
            )
            self.assertTrue(tk_a["spawn"])
            did_a, rev = tk_a["dispatch"]["dispatch_id"], tk_a["rev"]

            # Committed out-of-scope file in clean worktree must be REJECTED (not marked done)
            wt_oos = base / "wt_oos"
            _git(repo, "worktree", "add", "-b", "w_oos", str(wt_oos), origin)
            (wt_oos / "src" / "a.py").write_text("VALUE = 99\n", encoding="utf-8")
            (wt_oos / ".github" / "workflows").mkdir(parents=True)
            (wt_oos / ".github" / "workflows" / "ci.yml").write_text("name: bad\n", encoding="utf-8")
            _git(wt_oos, "add", ".")
            _git(wt_oos, "commit", "-m", "oos")
            _write_cand(rd, did_a, wt_oos)
            # Even if allowed explicitly, union with default forbidden prefix .github/workflows/ blocks it
            ok_forb, _, why_forb = sl._verify_candidate(
                str(wt_oos), origin, ["src/a.py", ".github/workflows/ci.yml"],
                max_diff_lines=None, forbidden_extra=["custom_forbid/"],
                verify_cmds=[], test_timeout_s=30, dispatch_id="d_forbid",
            )
            self.assertFalse(ok_forb)
            self.assertEqual(why_forb, "scope_BLOCK")
            # Symlink commit (120000) built cross-platform via git index without symlink_to
            wt_sym = base / "wt_sym"
            _git(repo, "worktree", "add", "-b", "w_sym", str(wt_sym), origin)
            blob_oid = subprocess.run(
                ["git", "-C", str(wt_sym), "hash-object", "-w", "--stdin"],
                input="a.py", capture_output=True, text=True, check=True,
            ).stdout.strip()
            _git(wt_sym, "update-index", "--add", "--cacheinfo", f"120000,{blob_oid},src/lnk")
            _git(wt_sym, "checkout", "--", "src/lnk")
            _git(wt_sym, "commit", "-m", "sym")
            ok_sym, _, why_sym = sl._verify_candidate(
                str(wt_sym), origin, ["src/lnk"], max_diff_lines=None,
                forbidden_extra=[], verify_cmds=[], test_timeout_s=30, dispatch_id="d_sym",
            )
            self.assertFalse(ok_sym)
            self.assertEqual(why_sym, "disallowed_git_mode")
            # Binary diff blocked
            wt_bin = base / "wt_bin"
            _git(repo, "worktree", "add", "-b", "w_bin", str(wt_bin), origin)
            (wt_bin / "src" / "a.bin").write_bytes(b"\x00\x01\x02\x03")
            _git(wt_bin, "add", "src/a.bin")
            _git(wt_bin, "commit", "-m", "bin")
            ok_bin, _, why_bin = sl._verify_candidate(
                str(wt_bin), origin, ["src/a.bin"], max_diff_lines=None,
                forbidden_extra=[], verify_cmds=[], test_timeout_s=30, dispatch_id="d_bin",
            )
            self.assertFalse(ok_bin)
            self.assertEqual(why_bin, "disallowed_binary_diff")
            # Tick rejects committed out-of-scope candidate, does NOT advance expected_oid, and rolls to t_b
            _, tk_rej = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", fence, "--expect-rev", str(rev),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 15, "mono_s": 15.0, "observations": obs,
                 "staged": [{"dispatch_id": did_a, "worktree": str(wt_oos)}],
                 "capacity": {"target": 2, "slots": {"code_edit": 2}}},
            )
            self.assertTrue(any(a["type"] == "verify_rejected" for a in tk_rej["actions"]))
            self.assertEqual(tk_rej["expected_oid"], origin)
            self.assertTrue(tk_rej["spawn"], tk_rej)
            did_b = tk_rej["dispatch"]["dispatch_id"]
            # Forged child report.json must be ignored by sprint reconcile (dirty default True!)
            forged = rd / "attempts" / did_b / "report.json"
            forged.parent.mkdir(parents=True, exist_ok=True)
            forged.write_text(json.dumps({
                "schema": gov.REPORT_SCHEMA, "dispatch_id": did_b, "outcome": "done", "summary": "forged",
            }), encoding="utf-8")
            with gov.file_lock(str(rd / "lock")):
                rec_r = gov._apply_locked(
                    rd, gov._load_state(rd), fence,
                    [{"type": "reconcile", "dispatch_id": did_b, "observed": "dead"}],
                    now=int(t0 + 17), allow_sprint=True,
                )
            self.assertEqual(rec_r["results"][0]["resolution"], "dirty_blocked")
            forged.unlink()

            # sprint-stop latches permanently even across governor handoff
            _, stp = _run_cli(["sprint-stop", "--run-dir", str(rd), "--fence", fence, "--reason", "done"])
            self.assertEqual(stp["stop_code"], "STOP_USER_REQUESTED")
            _run_cli(["handoff", "--run-dir", str(rd), "--fence", fence])
            _, acc = _run_cli(["handoff", "--run-dir", str(rd), "--accept", "1"])
            _, tk_after = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", acc["fence"],
                 "--expect-rev", str(json.loads((rd / "state.json").read_text())["rev"]),
                 "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 30, "mono_s": 30.0, "observations": obs},
            )
            self.assertEqual(tk_after["action"], "stopped")
            self.assertFalse(tk_after["spawn"])

    def test_first_dispatch_stop_outbox_recovery_corruption_and_100_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo, rd = base / "repo", base / "run"
            _init_repo(repo)
            _, init = _run_cli(["sprint-init", "--run-dir", str(rd), "--repo-cwd", str(repo),
                                "--no-stop-on-reset"], {"goal": "Init stop path", "goal_key": "gk"})
            fence = init["fence"]
            # Stop before any dispatch without --repo-cwd stays DRAINING (never assumes clean CWD)
            rd_no_cwd = base / "run_nocwd"
            _, i_nc = _run_cli(["sprint-init", "--run-dir", str(rd_no_cwd), "--repo-cwd", str(repo),
                                "--no-stop-on-reset"], {"goal": "No cwd stop", "goal_key": "gknc"})
            rc_nc, st_nc = _run_cli(["sprint-stop", "--run-dir", str(rd_no_cwd), "--fence", i_nc["fence"]])
            self.assertEqual(rc_nc, 0)
            self.assertEqual(st_nc["status"], "DRAINING")

            # Stop before any dispatch with --repo-cwd: INIT -> PAUSED -> DRAINING -> CLOSED
            rc, stp = _run_cli(["sprint-stop", "--run-dir", str(rd), "--fence", fence, "--repo-cwd", str(repo)])
            self.assertEqual(rc, 0, stp)
            self.assertEqual(stp["status"], "CLOSED")

            # Rebuild deleted sprint.json from ledger without losing stop_code
            (rd / "sprint.json").unlink()
            st_obj = gov._load_state(rd)
            _, snap = sl._reconcile_outbox(rd, st_obj)
            self.assertEqual(snap["clock"]["stop_code"], "STOP_USER_REQUESTED")

            # Outbox tail replay (simulate crash before ledger append)
            rd2 = base / "run2"
            _, i2 = _run_cli(["sprint-init", "--run-dir", str(rd2), "--repo-cwd", str(repo),
                              "--no-stop-on-reset"], {"goal": "Outbox & 100 tasks", "goal_key": "gk2"})
            f2 = i2["fence"]
            # Drop last line of ledger while state.json outbox still holds it
            lp = rd2 / "sprint_ledger.jsonl"
            orig_lines = lp.read_text(encoding="utf-8").splitlines()
            lp.write_text("\n".join(orig_lines[:-1]) + ("\n" if len(orig_lines) > 1 else ""), encoding="utf-8")
            st2, snap2 = sl._reconcile_outbox(rd2, gov._load_state(rd2))
            self.assertEqual(snap2["seq"], len(orig_lines))
            self.assertEqual(len(sl._read_ledger(rd2)), len(orig_lines))

            # Sequential 100 completed tasks stay well under MAX_STATE_BYTES and TASK_CAP
            state_cur = st2
            for idx in range(1, 101):
                tid = f"s{idx:04d}"
                did = gov._make_dispatch_id(state_cur["run_id"], tid, 1)
                sig = sl.candidate_signature("gk2", "code_edit", f"src/f{idx}.py", f"i{idx}")
                res = sl._commit_journal(
                    rd2, state_cur, "DISPATCH",
                    {"dispatch_id": did, "sig": sig, "task_id": tid, "base_oid": snap2["expected_oid"],
                     "writes": [f"src/f{idx}.py"], "pool": "default", "next_task_seq": idx + 1},
                    now=1000 + idx, op_id=f"d-{idx}", fence=f2,
                    gov_events=[{"type": "task", "id": tid, "writes": [f"src/f{idx}.py"]},
                                {"type": "dispatch", "task": tid}],
                )
                rep = {"schema": gov.REPORT_SCHEMA, "dispatch_id": did, "outcome": "done",
                       "summary": "x" * 400, "files": [], "checks": ["ok"]}
                res = sl._commit_journal(
                    rd2, res["state"], "PUBLISHED",
                    {"dispatch_id": did, "task_id": tid, "sig": sig, "cand_oid": f"{idx:040x}",
                     "receipt": {"gate_digest": "g"}},
                    now=1000 + idx, op_id=f"p-{idx}", fence=f2, compact_terminal=True,
                    gov_events=[{"type": "report", "dispatch_id": did, "report": rep}],
                )
                state_cur = res["state"]
            self.assertEqual(len(res["snap"]["done_tasks"]), 100)
            self.assertLess(len((rd2 / "state.json").read_bytes()), gov.MAX_STATE_BYTES)
            self.assertEqual(len(state_cur["tasks"]), 0)

            # Corrupt ledger hash returns exit 5
            lines = lp.read_text(encoding="utf-8").splitlines()
            lines[0] = lines[0].replace("gk2", "tampered")
            lp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with self.assertRaises(gov.GovError) as corr:
                sl._read_ledger(rd2)
            self.assertEqual(corr.exception.code, gov.EXIT_CORRUPT)

    def test_concurrent_replay_and_conflict_and_paid_string(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = base / "repo"
            origin = _init_repo(repo)
            # Paid string "false" must be rejected by _build_windows & _admit_candidates
            with self.assertRaises(gov.GovError):
                sl._build_windows([{"id": "p", "is_metered_paid": True, "authorized_paid": "false"}], 10.0, 100.0)
            acc, rej = sl._admit_candidates(
                {"goal_key": "g", "done_sigs": [], "exhausted_sigs": [], "candidates": {}},
                [{"id": "t1", "writes": ["a.py"], "evidence": "e", "pool": "p"},
                 {"id": "t2", "writes": ["b.py"], "evidence": "e", "pool": "lean", "tier": "T1"}],
                [{"id": "p", "is_metered_paid": True, "authorized_paid": "false"},
                 {"id": "lean", "tier": "lean"}],
            )
            self.assertEqual(acc, [])
            self.assertEqual(len(rej), 2)

            # Replay B (touches b.py) onto A (touches a.py) succeeds cleanly
            wt_a, wt_b, wt_c = base / "wa", base / "wb", base / "wc"
            _git(repo, "worktree", "add", "-b", "ba", str(wt_a), origin)
            (wt_a / "src" / "a.py").write_text("VALUE = 10\n", encoding="utf-8")
            _git(wt_a, "add", ".")
            _git(wt_a, "commit", "-m", "a")
            oid_a = _git(wt_a, "rev-parse", "HEAD")

            _git(repo, "worktree", "add", "-b", "bb", str(wt_b), origin)
            (wt_b / "src" / "b.py").write_text("OTHER = 10\n", encoding="utf-8")
            _git(wt_b, "add", ".")
            _git(wt_b, "commit", "-m", "b")

            _git(repo, "worktree", "add", "-b", "bc", str(wt_c), origin)
            (wt_c / "src" / "a.py").write_text("VALUE = 999\n", encoding="utf-8")
            _git(wt_c, "add", ".")
            _git(wt_c, "commit", "-m", "c")

            snap = {"max_diff_lines": None, "forbidden_prefixes": [], "verify_cmds": [], "test_timeout_s": 30}
            st_b, rec_b, _ = sl._replay_and_verify(
                str(repo), str(wt_b), origin, oid_a, {"writes": ["src/b.py"]}, snap, "didb")
            self.assertEqual(st_b, "ok")
            self.assertEqual(rec_b["base_oid"], oid_a)

            st_c, _, why_c = sl._replay_and_verify(
                str(repo), str(wt_c), origin, oid_a, {"writes": ["src/a.py"]}, snap, "didc")
            self.assertEqual(st_c, "conflict")
            self.assertEqual(why_c, "replay_conflict")
            self.assertTrue((wt_c / "src" / "a.py").read_text(encoding="utf-8").startswith("VALUE = 999"))

            # Crash recovery: PREPARED where target-ref already moved to cand_oid finalizes cleanly
            rd = base / "r_crash"
            _, init = _run_cli(["sprint-init", "--run-dir", str(rd), "--repo-cwd", str(repo),
                                "--no-stop-on-reset"], {"goal": "Crash recovery", "goal_key": "gk"})
            f, rev = init["fence"], init["rev"]
            st = gov._load_state(rd)
            sig = sl.candidate_signature("gk", "code_edit", "src/a.py", "ia")
            tid = "s0001"
            did = gov._make_dispatch_id(st["run_id"], tid, 1)
            c = sl._commit_journal(rd, st, "DISPATCH", {"dispatch_id": did, "sig": sig, "task_id": tid,
                                   "base_oid": origin, "writes": ["src/a.py"], "next_task_seq": 2},
                                   now=100, op_id="d1", fence=f,
                                   gov_events=[{"type": "task", "id": tid, "writes": ["src/a.py"]},
                                               {"type": "dispatch", "task": tid}])
            pend = {"dispatch_id": did, "task_id": tid, "sig": sig, "base_oid": origin, "cand_oid": oid_a,
                    "receipt": {"gate_digest": "gd1"}, "op_id": "prep-1"}
            c = sl._commit_journal(rd, c["state"], "PREPARED", pend, now=101, op_id="prep-1", fence=f)
            _git(repo, "update-ref", "refs/heads/sprint-target", oid_a, origin)
            rc_r, tk_r = _run_cli(["sprint-tick", "--run-dir", str(rd), "--fence", f,
                                   "--expect-rev", str(c["state"]["rev"]), "--repo-cwd", str(repo)], {})
            self.assertEqual(rc_r, 0, tk_r)
            self.assertTrue(any(a["type"] == "recovered_publish" for a in tk_r["actions"]))
            self.assertEqual(tk_r["expected_oid"], oid_a)


class TestSprintLoopAuditFixes(unittest.TestCase):
    def test_p0_1_cross_process_rollback_and_p1_4_jump_base(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo, rd = base / "repo", base / "run_clk"
            _init_repo(repo)
            t0 = 1_800_000_000.0
            reset_iso = dt.datetime.fromtimestamp(t0 + 7200, tz=dt.timezone.utc).isoformat()
            _, init = _run_cli(
                ["sprint-init", "--run-dir", str(rd), "--repo-cwd", str(repo), "--until", "+60m"],
                {"goal": "Cross proc rollback", "goal_key": "gk", "now_utc": t0,
                 "enrolled_pools": [_fresh_pool(80.0, t0, reset_at=reset_iso)]},
            )
            f, rev = init["fence"], init["rev"]
            obs1 = {"pools": [_fresh_pool(79.0, t0 + 100, reset_at=reset_iso)]}
            rc1, tk1 = _run_cli(["sprint-tick", "--run-dir", str(rd), "--fence", f, "--expect-rev", str(rev)],
                                {"wall_utc": t0 + 100, "mono_s": 10.0, "observations": obs1})
            self.assertEqual(rc1, 0, tk1)
            # Second OS process rolls wall_utc backward by 3600s -> must HOLD_CLOCK!
            obs2 = {"pools": [_fresh_pool(78.0, t0 - 3500, reset_at=reset_iso)]}
            rc2, tk2 = _run_cli(["sprint-tick", "--run-dir", str(rd), "--fence", f, "--expect-rev", str(tk1["rev"])],
                                {"wall_utc": t0 - 3500, "mono_s": 20.0, "observations": obs2})
            self.assertEqual(rc2, 0, tk2)
            self.assertEqual(tk2["action"], "hold")
            snap2 = json.loads((rd / "sprint.json").read_text(encoding="utf-8"))
            self.assertLessEqual(snap2["clock"]["remaining_s"], 3500.0)
            self.assertIsNotNone(snap2["clock"]["clock_hold_since"])
            # 70s after hold start -> STOP_CLOCK_UNRELIABLE triggered (telemetry also regressed so check stop_reasons)
            obs3 = {"pools": [_fresh_pool(77.0, t0 - 3430, reset_at=reset_iso)]}
            rc3, tk3 = _run_cli(["sprint-tick", "--run-dir", str(rd), "--fence", f, "--expect-rev", str(tk2["rev"])],
                                {"wall_utc": t0 - 3430, "mono_s": 90.0, "observations": obs3})
            self.assertEqual(rc3, 0, tk3)
            self.assertIn("STOP_CLOCK_UNRELIABLE", tk3["stop_reasons"])

            # P1-4: 50 -> 70 -> 62 small dip preserves baseline 50 and confirms reset stop
            wins, _ = sl._build_windows([_fresh_pool(50.0, t0, reset_at=reset_iso)], 10.0, t0)
            pol = {"stop_on_reset": True, "stop_at_remaining_pct": 10.0, "max_telemetry_age_s": 120.0}
            cp0 = {"init_utc": t0, "deadline_utc": None, "remaining_s": None, "last_wall_utc": t0,
                   "last_mono_s": 1.0, "last_mono_epoch": "e", "clock_hold_since": None,
                   "telemetry_hold_since": None, "windows": wins, "observed_tokens": 0.0,
                   "reserved_tokens": 0.0, "stop_code": None, "stop_mode": None, "stop_reasons": [], "stop_at": None}
            r_j1 = sl.evaluate_stop(pol, cp0, {"pools": [_fresh_pool(70.0, t0 + 5, reset_at=reset_iso)]},
                                    {"wall_utc": t0 + 5, "mono_s": 6.0, "mono_epoch": "e"})
            self.assertEqual(r_j1["action"], "hold")
            r_j2 = sl.evaluate_stop(pol, r_j1["checkpoint"],
                                    {"pools": [_fresh_pool(62.0, t0 + 10, reset_at=reset_iso)]},
                                    {"wall_utc": t0 + 10, "mono_s": 11.0, "mono_epoch": "e"})
            self.assertIn("HOLD_RESET_CONFIRM", r_j2["hold_reasons"])
            self.assertEqual(r_j2["checkpoint"]["windows"]["acct1:primary"]["last_rem_pct"], 50.0)
            r_j3 = sl.evaluate_stop(pol, r_j2["checkpoint"],
                                    {"pools": [_fresh_pool(62.0, t0 + 25, reset_at=reset_iso)]},
                                    {"wall_utc": t0 + 25, "mono_s": 26.0, "mono_epoch": "e"})
            self.assertEqual(r_j3["stop_code"], "STOP_QUOTA_RESET_DETECTED")

    def test_p0_2_fail_open_guards_and_p1_7_p1_8(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo = base / "repo"
            _init_repo(repo)
            t0 = 1_800_000_000.0
            reset_iso = dt.datetime.fromtimestamp(t0 + 7200, tz=dt.timezone.utc).isoformat()
            # Empty enrolled_pools or [{}] with default reset stop rejected
            rc_ep, _ = _run_cli(["sprint-init", "--run-dir", str(base / "r_ep"), "--repo-cwd", str(repo)],
                                {"goal": "Missing pools", "enrolled_pools": []})
            self.assertEqual(rc_ep, gov.EXIT_BAD_INPUT)
            rc_ep2, _ = _run_cli(["sprint-init", "--run-dir", str(base / "r_ep2"), "--repo-cwd", str(repo)],
                                 {"goal": "Empty pool obj", "enrolled_pools": [{}]})
            self.assertEqual(rc_ep2, gov.EXIT_BAD_INPUT)
            # Non-positive max_spend_pct rejected
            rc_sp, _ = _run_cli(
                ["sprint-init", "--run-dir", str(base / "r_sp"), "--repo-cwd", str(repo), "--max-spend-pct", "0"],
                {"goal": "Bad spend", "enrolled_pools": [_fresh_pool(80.0, t0, reset_at=reset_iso)]})
            self.assertEqual(rc_sp, gov.EXIT_BAD_INPUT)
            # Overflow +9999...m rejected cleanly with EXIT_BAD_INPUT (no OverflowError)
            rc_ov, _ = _run_cli(
                ["sprint-init", "--run-dir", str(base / "r_ov"), "--repo-cwd", str(repo),
                 "--no-stop-on-reset", "--until", "+" + "9" * 400 + "m"], {"goal": "Overflow"})
            self.assertEqual(rc_ov, gov.EXIT_BAD_INPUT)
            self.assertFalse((base / "r_ov").exists())
            # max_tokens with missing/NaN/negative tokens_total must HOLD then STOP
            wins, _ = sl._build_windows([_fresh_pool(80.0, t0, reset_at=reset_iso, token_metered=True)], 10.0, t0)
            pol = {"stop_on_reset": False, "stop_at_remaining_pct": None, "max_spend_pct": None,
                   "max_tokens": 500, "max_telemetry_age_s": 120.0}
            cp0 = {"init_utc": t0, "deadline_utc": None, "remaining_s": None, "last_wall_utc": t0,
                   "last_mono_s": 1.0, "last_mono_epoch": "e", "clock_hold_since": None,
                   "telemetry_hold_since": None, "windows": wins, "observed_tokens": 0.0,
                   "reserved_tokens": 0.0, "stop_code": None, "stop_mode": None, "stop_reasons": [], "stop_at": None}
            for bad_tok in (None, float("nan"), -5):
                rt = sl.evaluate_stop(pol, cp0, {"pools": [_fresh_pool(80.0, t0 + 5, reset_at=reset_iso)],
                                                 "tokens_total": bad_tok},
                                      {"wall_utc": t0 + 5, "mono_s": 6.0, "mono_epoch": "e"})
                self.assertIn("HOLD_TELEMETRY_STALE", rt["hold_reasons"])
            rt_end = sl.evaluate_stop(pol, rt["checkpoint"],
                                      {"pools": [_fresh_pool(80.0, t0 + 70, reset_at=reset_iso)]},
                                      {"wall_utc": t0 + 70, "mono_s": 71.0, "mono_epoch": "e"})
            self.assertEqual(rt_end["stop_code"], "STOP_TELEMETRY_UNAVAILABLE")

            # Ghost unknown pool, invalid estimates, exclusive on lean pool rejected
            acc, rej = sl._admit_candidates(
                {"goal_key": "g", "done_sigs": [], "exhausted_sigs": [], "candidates": {}},
                [{"id": "c1", "writes": ["a.py"], "evidence": "e", "pool": "ghost"},
                 {"id": "c2", "writes": ["b.py"], "evidence": "e", "pool": "ok", "est_spend_pp": -1},
                 {"id": "c3", "writes": ["c.py"], "evidence": "e", "pool": "ok", "est_tokens": float("nan")},
                 {"id": "c4", "writes": ["d.py"], "evidence": "e", "pool": "ln", "exclusive": True}],
                [{"id": "ok", "tier": "flagship"}, {"id": "ln", "tier": "lean"}],
            )
            self.assertEqual(acc, [])
            self.assertEqual(len(rej), 4)

            # Dead unsatisfiable deps do not block STOP_NO_VALUE_TASKS
            rd_dd = base / "r_dd"
            _, i_dd = _run_cli(
                ["sprint-init", "--run-dir", str(rd_dd), "--repo-cwd", str(repo), "--no-stop-on-reset"],
                {"goal": "Dead dep", "goal_key": "gd", "max_empty_rounds": 1,
                 "candidates": [{"id": "d1", "issue_id": "i1", "writes": ["src/a.py"],
                                 "evidence": "e", "deps": ["s9999"]}]},
            )
            rc_dd, tk_dd = _run_cli(
                ["sprint-tick", "--run-dir", str(rd_dd), "--fence", i_dd["fence"],
                 "--expect-rev", str(i_dd["rev"]), "--repo-cwd", str(repo)],
                {"refill_attempted": True, "capacity": {"target": 2, "slots": {"code_edit": 2}}},
                test_clock=False,
            )
            self.assertEqual(rc_dd, 0, tk_dd)
            self.assertEqual(tk_dd["stop_code"], "STOP_NO_VALUE_TASKS")

    def test_p0_3_home_wt_batch_isolation_p0_5_forged_tail_and_p1_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo, other, rd = base / "repo", base / "other", base / "run_iso"
            _init_repo(repo)
            _init_repo(other)
            home_wt = "/" + "Us" + "ers/alice/wt"
            snap = {"active_map": {"d1": {"sig": "s1"}, "d2": {"sig": "s2"}}}
            _write_cand(rd, "d1", pathlib.Path(home_wt))
            _write_cand(rd, "d2", base / "wt2", summary="gh" + "p_" + "A" * 20)
            acts: list = []
            jobs = sl._stage_prep(rd, snap, [{"dispatch_id": "d1"}, {"dispatch_id": "d2"}], acts)
            self.assertEqual([j[0] for j in jobs], ["d1"])
            self.assertTrue(any(a["dispatch_id"] == "d2" and a["type"] == "candidate_rejected" for a in acts))
            # Cross-repo worktree rejected
            self.assertFalse(sl._same_repo_wt(str(other), str(repo)))
            self.assertTrue(sl._same_repo_wt(str(repo), str(repo)))

            # P0-5: extra forged trailing ledger line triggers EXIT_CORRUPT
            rd_l = base / "run_led"
            _run_cli(["sprint-init", "--run-dir", str(rd_l), "--repo-cwd", str(repo), "--no-stop-on-reset"],
                     {"goal": "Forged tail", "goal_key": "gf"})
            recs = sl._read_ledger(rd_l)
            fake = {"schema": sl.LEDGER_SCHEMA, "seq": len(recs) + 1, "prev": recs[-1]["hash"],
                    "op_id": "evil", "rev": 99, "epoch": 1, "kind": "REFILL", "ts": 1.0,
                    "delta": {"empty_rounds": 99, "at": 1.0}}
            fake["hash"] = sl._rec_hash(fake)
            with open(rd_l / "sprint_ledger.jsonl", "ab") as f:
                f.write((sl._canon(fake) + "\n").encode("utf-8"))
            with self.assertRaises(gov.GovError) as ctx:
                sl._reconcile_outbox(rd_l, gov._load_state(rd_l))
            self.assertEqual(ctx.exception.code, gov.EXIT_CORRUPT)

            # Invalid UTF-8 in ledger triggers EXIT_CORRUPT
            (rd_l / "sprint_ledger.jsonl").write_bytes(b"\xff\xfe\n")
            with self.assertRaises(gov.GovError) as uctx:
                sl._read_ledger(rd_l)
            self.assertEqual(uctx.exception.code, gov.EXIT_CORRUPT)

            # Gitlink (160000) blocked cross-platform via git index
            wt_gl = base / "wt_gl"
            orig_oid = _git(repo, "rev-parse", "HEAD")
            _git(repo, "worktree", "add", "-b", "w_gl", str(wt_gl), orig_oid)
            _git(wt_gl, "update-index", "--add", "--cacheinfo", f"160000,{orig_oid},subm")
            (wt_gl / "subm").mkdir()
            _git(wt_gl, "commit", "-m", "gl")
            ok_gl, _, why_gl = sl._verify_candidate(
                str(wt_gl), orig_oid, ["subm"], max_diff_lines=None,
                forbidden_extra=[], verify_cmds=[], test_timeout_s=30, dispatch_id="d_gl",
            )
            self.assertFalse(ok_gl)
            self.assertEqual(why_gl, "disallowed_git_mode")

            # Production ignores stdin wall_utc without SWARM_IT_ALLOW_TEST_CLOCK=1
            rd_tc = base / "run_tc"
            _, i_tc = _run_cli(["sprint-init", "--run-dir", str(rd_tc), "--repo-cwd", str(repo),
                                "--no-stop-on-reset"], {"goal": "TC gate", "now_utc": 100.0}, test_clock=False)
            snap_tc = json.loads((rd_tc / "sprint.json").read_text(encoding="utf-8"))
            self.assertGreater(snap_tc["clock"]["init_utc"], 1_700_000_000.0)

            # TimeoutError in dispatch returns exit 4 JSON error (no traceback)
            import argparse
            from unittest import mock
            fake_args = argparse.Namespace(action="sprint-status", run_dir=str(rd_tc), fence=None,
                                           wait=0, repo_cwd=None)
            with mock.patch.object(sl, "_sprint_status", side_effect=TimeoutError("lock busy")):
                self.assertEqual(sl.dispatch(fake_args, None), gov.EXIT_FENCE)

    def test_r2_p0_1_two_staged_same_tick_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            repo, rd = base / "repo", base / "run_2s"
            origin = _init_repo(repo)
            t0 = 1_800_000_000.0
            reset_iso = dt.datetime.fromtimestamp(t0 + 7200, tz=dt.timezone.utc).isoformat()
            _, init = _run_cli(
                ["sprint-init", "--run-dir", str(rd), "--repo-cwd", str(repo)],
                {"goal": "2 staged same tick", "goal_key": "g2s", "now_utc": t0,
                 "enrolled_pools": [_fresh_pool(85.0, t0, reset_at=reset_iso)],
                 "candidates": [
                     {"id": "t1", "issue_id": "i1", "writes": ["src/a.py"], "evidence": "e1"},
                     {"id": "t2", "issue_id": "i2", "writes": ["src/b.py"], "evidence": "e2"},
                 ]},
            )
            f, rev = init["fence"], init["rev"]
            obs = {"pools": [_fresh_pool(85.0, t0 + 10, reset_at=reset_iso)]}
            cap = {"target": 2, "slots": {"code_edit": 2}}
            _, tk1 = _run_cli(["sprint-tick", "--run-dir", str(rd), "--fence", f,
                               "--expect-rev", str(rev), "--repo-cwd", str(repo)],
                              {"wall_utc": t0 + 10, "mono_s": 10.0, "observations": obs, "capacity": cap})
            d1, rev = tk1["dispatch"]["dispatch_id"], tk1["rev"]
            _, tk2 = _run_cli(["sprint-tick", "--run-dir", str(rd), "--fence", f,
                               "--expect-rev", str(rev), "--repo-cwd", str(repo)],
                              {"wall_utc": t0 + 11, "mono_s": 11.0, "observations": obs, "capacity": cap})
            d2, rev = tk2["dispatch"]["dispatch_id"], tk2["rev"]

            wt1, wt2 = base / "wt1", base / "wt2"
            _git(repo, "worktree", "add", "-b", "b1", str(wt1), origin)
            (wt1 / "src" / "a.py").write_text("VALUE = 111\n", encoding="utf-8")
            _git(wt1, "add", "src/a.py")
            _git(wt1, "commit", "-m", "c1")
            c1_oid = _git(wt1, "rev-parse", "HEAD")
            _write_cand(rd, d1, wt1)

            _git(repo, "worktree", "add", "-b", "b2", str(wt2), origin)
            (wt2 / "src" / "b.py").write_text("OTHER = 222\n", encoding="utf-8")
            _git(wt2, "add", "src/b.py")
            _git(wt2, "commit", "-m", "c2")
            _write_cand(rd, d2, wt2)

            # Tick A passes BOTH [d1, d2] -> ONLY d1 publishes; d2 deferred for replay
            rc_a, tk_a = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", f,
                 "--expect-rev", str(rev), "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 15, "mono_s": 15.0, "observations": obs, "capacity": cap,
                 "staged": [{"dispatch_id": d1, "worktree": str(wt1)},
                            {"dispatch_id": d2, "worktree": str(wt2)}]},
            )
            self.assertEqual(rc_a, 0, tk_a)
            self.assertEqual(tk_a["expected_oid"], c1_oid)
            self.assertTrue(any(a["type"] == "published" and a["dispatch_id"] == d1 for a in tk_a["actions"]))
            self.assertTrue(any(a["type"] == "deferred_replay" and a["dispatch_id"] == d2 for a in tk_a["actions"]))

            # Tick B replays d2 onto C1 -> final target_ref has BOTH edits and C1 is its ancestor!
            rc_b, tk_b = _run_cli(
                ["sprint-tick", "--run-dir", str(rd), "--fence", f,
                 "--expect-rev", str(tk_a["rev"]), "--repo-cwd", str(repo)],
                {"wall_utc": t0 + 20, "mono_s": 20.0, "observations": obs, "capacity": cap,
                 "staged": [{"dispatch_id": d2, "worktree": str(wt2)}]},
            )
            self.assertEqual(rc_b, 0, tk_b)
            final_oid = tk_b["expected_oid"]
            self.assertNotEqual(final_oid, c1_oid)
            anc = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", c1_oid, final_oid],
                                 check=False)
            self.assertEqual(anc.returncode, 0)
            self.assertIn("111", _git(repo, "show", f"{final_oid}:src/a.py"))
            self.assertIn("222", _git(repo, "show", f"{final_oid}:src/b.py"))
            # No dangling prepared refs left behind
            self.assertEqual(_git(repo, "for-each-ref", "refs/swarm-it/prepared/"), "")


if __name__ == "__main__":
    unittest.main()
