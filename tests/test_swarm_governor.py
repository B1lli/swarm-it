"""Unit tests for CAS-fenced Swarm Governor control plane."""

from __future__ import annotations

import concurrent.futures
import json
import pathlib
import sys
import tempfile
import unittest

SCRIPT_DIR = pathlib.Path(__file__).resolve().parents[1] / "skills" / "swarm-it" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from swarm_it_lib import governor as gov  # noqa: E402


class TestSwarmGovernor(unittest.TestCase):
    def test_decide_thresholds_and_nested_spawn_cap(self) -> None:
        self.assertEqual(gov.gov_decide({"tasks": 1})["mode"], "direct")
        self.assertEqual(gov.gov_decide({"tasks": 2, "wall_min": 15})["mode"], "direct")
        self.assertEqual(gov.gov_decide({"tasks": 5, "writers": 0, "max_task_min": 5})["mode"], "direct")
        d_ded = gov.gov_decide(
            {"tasks": 3, "wall_min": 20, "host": {"top_level_session": True, "nested_spawn": True}}
        )
        self.assertEqual(d_ded["mode"], "dedicated")
        d_cap = gov.gov_decide(
            {"tasks": 3, "wall_min": 20, "host": {"top_level_session": True, "nested_spawn": False}}
        )
        self.assertEqual(d_cap["mode"], "in_session")
        self.assertTrue(d_cap["degraded"])
        self.assertEqual(gov.gov_decide({"tasks": 4, "wall_min": 40, "host": {"headless": True}})["mode"], "headless")

    def test_lifecycle_idempotent_dispatch_and_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rd = str(pathlib.Path(td) / "run1")
            init = gov.gov_init(rd, {"goal": "Refactor client cleanly"}, lang="zh-CN", now_ts=1000)
            f1 = init["fence"]

            # Init refuses existing directory
            with self.assertRaises(gov.GovError) as ctx:
                gov.gov_init(rd, {"goal": "again"})
            self.assertEqual(ctx.exception.code, gov.EXIT_GUARD)

            # Register tasks + test prefix collision (src/a vs src/a/b hits; src/ab passes)
            gov.gov_apply(rd, f1, [
                {"type": "task", "id": "t1", "writes": ["src/a"], "claim": "wrapper"},
                {"type": "task", "id": "t2", "writes": ["src/a/b"], "claim": "wrapper"},
                {"type": "task", "id": "t3", "writes": ["src/ab"], "claim": "wrapper"},
            ], now_ts=1001)
            self.assertTrue(gov.writes_collide("src/a", "src/a/b"))
            self.assertFalse(gov.writes_collide("src/a", "src/ab"))

            r1 = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t1"}], now_ts=1002)
            did1 = r1["results"][0]["dispatch_id"]
            self.assertTrue(r1["results"][0]["spawn"])
            # Duplicate dispatch returns spawn: false
            r1_dup = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t1"}], now_ts=1003)
            self.assertFalse(r1_dup["results"][0]["spawn"])
            self.assertTrue(r1_dup["results"][0]["duplicate"])

            # Colliding task rejected (state unchanged)
            with self.assertRaises(gov.GovError) as col_ctx:
                gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t2"}], now_ts=1004)
            self.assertEqual(col_ctx.exception.code, gov.EXIT_GUARD)
            self.assertIn("WRITE_COLLISION", col_ctx.exception.msg)

            # Disjoint prefix allowed
            r3 = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t3"}], now_ts=1005)
            self.assertTrue(r3["results"][0]["spawn"])
            did3 = r3["results"][0]["dispatch_id"]

            # Acknowledge and transition INIT -> WAVE0_IGNITED -> RAMPING -> DRAINING -> CLOSED
            gov.gov_apply(rd, f1, [
                {"type": "ack", "dispatch_id": did1, "result": "active", "handle": "h1"},
                {"type": "ack", "dispatch_id": did3, "result": "active", "handle": "h3"},
                {"type": "transition", "to": "WAVE0_IGNITED"},
                {"type": "set", "field": "plan_digest", "value": "abc12345"},
                {"type": "transition", "to": "RAMPING"},
                {"type": "report", "dispatch_id": did1, "report": {
                    "schema": gov.REPORT_SCHEMA, "dispatch_id": did1, "outcome": "done",
                    "summary": "t1 done cleanly",
                }},
                {"type": "report", "dispatch_id": did3, "report": {
                    "schema": gov.REPORT_SCHEMA, "dispatch_id": did3, "outcome": "done",
                    "summary": "t3 done cleanly",
                }},
                {"type": "drop", "id": "t2"},
                {"type": "transition", "to": "DRAINING"},
                {"type": "transition", "to": "CLOSED"},
            ], now_ts=1010)
            rc, st = gov.gov_status(rd, fence=f1)
            self.assertEqual(rc, gov.EXIT_OK)
            self.assertEqual(st["status"], "CLOSED")

    def test_dispatch_unknown_triple_barrier_and_dirty_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rd = str(pathlib.Path(td) / "run_unk")
            f1 = gov.gov_init(rd, {"goal": "Test unknown handling"}, now_ts=1000)["fence"]
            gov.gov_apply(rd, f1, [
                {"type": "task", "id": "tw", "writes": ["a.py"], "claim": "wrapper"},
                {"type": "task", "id": "tp", "writes": ["b.py"], "claim": "prompt"},
                {"type": "task", "id": "tn", "writes": ["c.py"], "claim": "none"},
            ], now_ts=1001)
            dw = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "tw"}], now_ts=1002)["results"][0]["dispatch_id"]
            dp = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "tp"}], now_ts=1002)["results"][0]["dispatch_id"]
            dn = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "tn"}], now_ts=1002)["results"][0]["dispatch_id"]

            # Child cannot forge dispatch_unknown
            with self.assertRaises(gov.GovError) as bad_rep:
                gov.gov_apply(rd, f1, [{"type": "report", "dispatch_id": dw, "report": {
                    "schema": gov.REPORT_SCHEMA, "dispatch_id": dw, "outcome": "dispatch_unknown", "summary": "x",
                }}], now_ts=1003)
            self.assertEqual(bad_rep.exception.code, gov.EXIT_BAD_INPUT)

            # Governor marks unknown; none stays unknown without report
            gov.gov_apply(rd, f1, [
                {"type": "ack", "dispatch_id": dw, "result": "unknown"},
                {"type": "ack", "dispatch_id": dp, "result": "unknown"},
                {"type": "ack", "dispatch_id": dn, "result": "unknown"},
            ], now_ts=1004)
            rn = gov.gov_apply(rd, f1, [{"type": "reconcile", "dispatch_id": dn}], now_ts=1005)
            self.assertEqual(rn["results"][0]["resolution"], "stay_unknown")

            # Prompt with absent voids via tombstone
            rp = gov.gov_apply(
                rd, f1, [{"type": "reconcile", "dispatch_id": dp, "observed": "absent"}], now_ts=1005
            )
            self.assertEqual(rp["results"][0]["resolution"], "void_tombstone")
            self.assertTrue((pathlib.Path(rd) / "attempts" / dp / "void").is_file())

            # Wrapper alone voids via tombstone when attempt dir doesn't exist
            rw = gov.gov_apply(rd, f1, [{"type": "reconcile", "dispatch_id": dw}], now_ts=1005)
            self.assertEqual(rw["results"][0]["resolution"], "void_tombstone")

            # Dirty worktree dead observation stays blocked and keeps write lock
            dw2 = gov.gov_apply(
                rd, f1, [{"type": "dispatch", "task": "tw", "attempt": 2}], now_ts=1006
            )["results"][0]["dispatch_id"]
            r_dirty = gov.gov_apply(
                rd, f1, [{"type": "reconcile", "dispatch_id": dw2, "observed": "dead", "worktree_dirty": True}],
                now_ts=1007,
            )
            self.assertEqual(r_dirty["results"][0]["resolution"], "dirty_blocked")

    def test_cas_handoff_12_thread_race_and_cjk_handoff_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rd = str(pathlib.Path(td) / "run_race")
            f1 = gov.gov_init(rd, {"goal": "中文目标测试" * 20}, lang="zh-CN", now_ts=1000)["fence"]
            gov.gov_apply(rd, f1, [
                {"type": "task", "id": f"task-{i}", "writes": [f"dir{i}/"]} for i in range(5)
            ] + [{"type": "note", "kind": "next", "text": "继续推进关键路径任务" * 10}], now_ts=1001)
            for i in range(4):
                gov.gov_apply(rd, f1, [{"type": "dispatch", "task": f"task-{i}"}], now_ts=1002)

            offer = gov.gov_handoff(rd, fence=f1, now_ts=1003)
            self.assertLessEqual(offer["handoff_bytes"], gov.MAX_HANDOFF_BYTES)
            handoff_text = (pathlib.Path(rd) / "HANDOFF.md").read_text(encoding="utf-8")
            self.assertNotIn(f1, handoff_text)

            def _try_accept(_: int) -> bool:
                try:
                    gov.gov_handoff(rd, accept_epoch=1, now_ts=1004)
                    return True
                except gov.GovError as exc:
                    return False if exc.code == gov.EXIT_FENCE else (_ for _ in ()).throw(exc)

            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
                wins = sum(1 for ok in ex.map(_try_accept, range(12)) if ok)
            self.assertEqual(wins, 1)

            # Old fence rejected everywhere
            with self.assertRaises(gov.GovError) as stale:
                gov.gov_status(rd, fence=f1)
            self.assertEqual(stale.exception.code, gov.EXIT_FENCE)

    def test_status_wait_limits_and_corrupt_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rd = str(pathlib.Path(td) / "run_wait")
            f1 = gov.gov_init(rd, {"goal": "Monitor test"}, now_ts=1000)["fence"]
            with self.assertRaises(gov.GovError) as bad:
                gov.gov_status(rd, fence=f1, wait_sec=3001)
            self.assertEqual(bad.exception.code, gov.EXIT_BAD_INPUT)

            # Corrupt state returns exit 5
            (pathlib.Path(rd) / "state.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(gov.GovError) as corr:
                gov.gov_status(rd)
            self.assertEqual(corr.exception.code, gov.EXIT_CORRUPT)

            # No sensitive token/key substrings in freshly generated state.json
            rd2 = str(pathlib.Path(td) / "run_clean")
            gov.gov_init(rd2, {"goal": "Clean keys"}, now_ts=1000)
            st_obj = json.loads((pathlib.Path(rd2) / "state.json").read_text(encoding="utf-8"))
            for k in st_obj:
                self.assertNotIn("token", k.lower())
                self.assertNotIn("key", k.lower())

    def test_p0_5_tombstone_batch_paused_handoff_and_terminal_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rd = str(pathlib.Path(td) / "run_p05")
            f1 = gov.gov_init(rd, {"goal": "P0-5 checks"}, now_ts=1000)["fence"]
            gov.gov_apply(rd, f1, [
                {"type": "task", "id": "t1", "writes": ["a.py"], "claim": "wrapper"},
                {"type": "task", "id": "t2", "writes": ["b.py"], "deps": ["t1"]},
            ], now_ts=1001)
            # Dependency guard blocks t2 before t1 is done
            with self.assertRaises(gov.GovError) as dep_ctx:
                gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t2"}], now_ts=1002)
            self.assertEqual(dep_ctx.exception.code, gov.EXIT_GUARD)

            d1 = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t1"}], now_ts=1002)["results"][0]["dispatch_id"]
            gov.gov_apply(rd, f1, [{"type": "ack", "dispatch_id": d1, "result": "unknown"}], now_ts=1003)

            # Failed batch must not leave void tombstone deadlock on disk
            with self.assertRaises(gov.GovError) as bad_b:
                gov.gov_apply(rd, f1, [
                    {"type": "reconcile", "dispatch_id": d1},
                    {"type": "transition", "to": "CLOSED"},
                ], now_ts=1004)
            self.assertEqual(bad_b.exception.code, gov.EXIT_GUARD)
            self.assertFalse((pathlib.Path(rd) / "attempts" / d1 / "void").exists())
            rec_ok = gov.gov_apply(rd, f1, [{"type": "reconcile", "dispatch_id": d1}], now_ts=1005)
            self.assertEqual(rec_ok["results"][0]["resolution"], "void_tombstone")

            # Terminal attempt guards & no overwrite of tasks with attempts
            d1b = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t1"}], now_ts=1006)["results"][0]["dispatch_id"]
            gov.gov_apply(rd, f1, [
                {"type": "ack", "dispatch_id": d1b, "result": "active"},
                {"type": "report", "dispatch_id": d1b, "report": {
                    "schema": gov.REPORT_SCHEMA, "dispatch_id": d1b, "outcome": "done", "summary": "ok",
                }},
            ], now_ts=1007)
            with self.assertRaises(gov.GovError):
                gov.gov_apply(rd, f1, [{"type": "ack", "dispatch_id": d1b, "result": "active"}], now_ts=1008)
            with self.assertRaises(gov.GovError):
                gov.gov_apply(rd, f1, [{"type": "report", "dispatch_id": d1b, "report": {
                    "schema": gov.REPORT_SCHEMA, "dispatch_id": d1b, "outcome": "failed", "summary": "no",
                }}], now_ts=1008)
            with self.assertRaises(gov.GovError):
                gov.gov_apply(rd, f1, [{"type": "task", "id": "t1", "writes": ["z.py"]}], now_ts=1008)

            # RAMPING -> PAUSED -> handoff -> accept preserves transition back to RAMPING
            gov.gov_apply(rd, f1, [
                {"type": "transition", "to": "WAVE0_IGNITED"},
                {"type": "set", "field": "plan_digest", "value": "dig1"},
                {"type": "transition", "to": "RAMPING"},
                {"type": "transition", "to": "PAUSED"},
            ], now_ts=1009)
            with self.assertRaises(gov.GovError) as dis_p:
                gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t2"}], now_ts=1010)
            self.assertEqual(dis_p.exception.code, gov.EXIT_GUARD)
            gov.gov_handoff(rd, fence=f1, now_ts=1011)
            f2 = gov.gov_handoff(rd, accept_epoch=1, now_ts=1012)["fence"]
            res_r = gov.gov_apply(rd, f2, [{"type": "transition", "to": "RAMPING"}], now_ts=1013)
            self.assertEqual(res_r["status"], "RAMPING")

            # Dispatch rejected in DRAINING / ABORTED
            gov.gov_apply(rd, f2, [{"type": "transition", "to": "DRAINING"}], now_ts=1014)
            with self.assertRaises(gov.GovError):
                gov.gov_apply(rd, f2, [{"type": "dispatch", "task": "t2"}], now_ts=1015)
            gov.gov_apply(rd, f2, [{"type": "transition", "to": "ABORTED"}], now_ts=1016)
            with self.assertRaises(gov.GovError):
                gov.gov_apply(rd, f2, [{"type": "dispatch", "task": "t2"}], now_ts=1017)

    def _symlink_or_skip(self, link: pathlib.Path, target: pathlib.Path) -> None:
        try:
            link.symlink_to(target)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("symlink creation requires elevated privilege on Windows")
            raise

    def test_p0_6_collisions_symlink_secrets_and_handoff_cap(self) -> None:
        self.assertTrue(gov.writes_collide("repo1:src/a", "src/a"))
        self.assertTrue(gov.writes_collide("src/a", "src/x/../a"))
        self.assertTrue(gov.writes_collide("src/**", "src/a.py"))

        with tempfile.TemporaryDirectory() as td:
            rd = str(pathlib.Path(td) / "run_p06")
            f1 = gov.gov_init(rd, {"goal": "P0-6 checks"}, now_ts=1000)["fence"]
            gov.gov_apply(rd, f1, [{"type": "task", "id": "t1", "writes": ["a.py"]}], now_ts=1001)
            did = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t1"}], now_ts=1002)["results"][0]["dispatch_id"]
            gov.gov_apply(rd, f1, [{"type": "ack", "dispatch_id": did, "result": "unknown"}], now_ts=1003)

            # Secret tokens rejected by _validate_report (assembled to keep repo clean)
            for tok in ("gh" + "p_" + "a" * 20, "s" + "k-" + "b" * 24):
                with self.assertRaises(gov.GovError):
                    gov._validate_report(
                        {"schema": gov.REPORT_SCHEMA, "dispatch_id": did, "outcome": "done", "summary": tok}, did
                    )

            # render_handoff_md strictly <= 4096 B with huge CJK task_ids and 600 emojis
            st_big = {
                "run_id": "r" * 200, "epoch": 1, "rev": 1, "status": "RAMPING", "lang": "zh-CN",
                "goal": "\U0001f680" * 600,
                "tasks": {f"中{i}" * 200: {"state": "open"} for i in range(5)},
                "attempts": {f"d{i}": {"task": f"中{i}" * 200, "n": 1, "state": "active"} for i in range(5)},
                "notes": [{"kind": "next", "text": "x" * 300} for _ in range(10)],
            }
            self.assertLessEqual(len(gov.render_handoff_md(st_big).encode("utf-8")), gov.MAX_HANDOFF_BYTES)

            # Dangling symlink rejected by gov_init
            dang = pathlib.Path(td) / "dangling"
            self._symlink_or_skip(dang, pathlib.Path(td) / "nowhere")
            with self.assertRaises(gov.GovError) as dg:
                gov.gov_init(str(dang), {"goal": "x"})
            self.assertEqual(dg.exception.code, gov.EXIT_GUARD)

            # Symlinked report.json rejected cleanly
            att_dir = pathlib.Path(rd) / "attempts" / did
            att_dir.mkdir(parents=True)
            real_big = pathlib.Path(td) / "huge.json"
            real_big.write_text("9" * 10000, encoding="utf-8")
            self._symlink_or_skip(att_dir / "report.json", real_big)
            with self.assertRaises(gov.GovError) as sym_ctx:
                gov.gov_apply(rd, f1, [{"type": "reconcile", "dispatch_id": did}], now_ts=1004)
            self.assertEqual(sym_ctx.exception.code, gov.EXIT_BAD_INPUT)

    def test_r2_p0_6_parent_symlink_extra_secret_and_glob_root(self) -> None:
        self.assertTrue(gov.writes_collide("src/foo*.py", "src/foobar.py"))
        self.assertTrue(gov.writes_collide(".", "src/a.py"))
        self.assertTrue(gov.writes_collide("./", "src/a.py"))
        self.assertFalse(gov.writes_collide("src/foo*.py", "lib/bar.py"))

        with tempfile.TemporaryDirectory() as td:
            rd = str(pathlib.Path(td) / "run_r2")
            f1 = gov.gov_init(rd, {"goal": "R2 checks"}, now_ts=1000)["fence"]
            gov.gov_apply(rd, f1, [{"type": "task", "id": "t1", "writes": ["a.py"]}], now_ts=1001)
            did = gov.gov_apply(rd, f1, [{"type": "dispatch", "task": "t1"}], now_ts=1002)["results"][0]["dispatch_id"]
            gov.gov_apply(rd, f1, [{"type": "ack", "dispatch_id": did, "result": "unknown"}], now_ts=1003)

            # P0-6b: extra field & secret inside allowed field rejected
            secret_tok = "gh" + "p_" + "Z" * 20
            with self.assertRaises(gov.GovError):
                gov._validate_report({
                    "schema": gov.REPORT_SCHEMA, "dispatch_id": did, "outcome": "done",
                    "summary": "ok", "credentials": secret_tok,
                }, did)
            with self.assertRaises(gov.GovError):
                gov._validate_report({
                    "schema": gov.REPORT_SCHEMA, "dispatch_id": did, "outcome": "done",
                    "summary": "ok", "notes": None,
                }, did)
            with self.assertRaises(gov.GovError):
                gov._validate_report({
                    "schema": gov.REPORT_SCHEMA, "dispatch_id": did, "outcome": "done",
                    "summary": "ok", "files": [secret_tok],
                }, did)

            # P0-6a: symlinked attempts/<did> parent directory rejected
            ext = pathlib.Path(td) / "ext"
            ext.mkdir()
            (ext / "report.json").write_text(json.dumps({
                "schema": gov.REPORT_SCHEMA, "dispatch_id": did, "outcome": "done", "summary": "forged",
            }), encoding="utf-8")
            self._symlink_or_skip(pathlib.Path(rd) / "attempts" / did, ext)
            with self.assertRaises(gov.GovError) as sym_p:
                gov.gov_apply(rd, f1, [{"type": "reconcile", "dispatch_id": did}], now_ts=1004)
            self.assertEqual(sym_p.exception.code, gov.EXIT_BAD_INPUT)

    def test_governor_cli_end_to_end(self) -> None:
        import subprocess
        cli = SCRIPT_DIR / "swarm_it.py"

        def _run_cli(args: list, payload: object = None) -> tuple:
            inp = json.dumps(payload) if payload is not None else None
            proc = subprocess.run(
                [sys.executable, "-B", str(cli), "governor", *args],
                input=inp,
                capture_output=True,
                text=True,
                check=False,
            )
            data = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}
            return (proc.returncode, data)

        rc, dec = _run_cli(["decide"], {
            "tasks": 3, "wall_min": 25, "host": {"top_level_session": True, "nested_spawn": True},
        })
        self.assertEqual(rc, 0)
        self.assertEqual(dec["mode"], "dedicated")

        with tempfile.TemporaryDirectory() as td:
            rd = str(pathlib.Path(td) / "cli_run")
            rc, init = _run_cli(["init", "--run-dir", rd, "--lang", "en"], {"goal": "CLI E2E check"})
            self.assertEqual(rc, 0)
            f1 = init["fence"]

            rc, app = _run_cli(["apply", "--run-dir", rd, "--fence", f1], [
                {"type": "task", "id": "t1", "writes": ["src/cli.py"]},
                {"type": "dispatch", "task": "t1"},
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(app["results"][1]["spawn"])

            rc, st = _run_cli(["status", "--run-dir", rd, "--fence", f1])
            self.assertEqual(rc, 0)
            self.assertEqual(st["live_attempts"], 1)

            rc, off = _run_cli(["handoff", "--run-dir", rd, "--fence", f1])
            self.assertEqual(rc, 0)
            self.assertEqual(off["status"], "HANDOFF_PENDING")

            rc, acc = _run_cli(["handoff", "--run-dir", rd, "--accept", "1"])
            self.assertEqual(rc, 0)
            self.assertEqual(acc["epoch"], 2)
            self.assertNotEqual(acc["fence"], f1)

            rc_stale, _ = _run_cli(["status", "--run-dir", rd, "--fence", f1])
            self.assertEqual(rc_stale, gov.EXIT_FENCE)


if __name__ == "__main__":
    unittest.main()
