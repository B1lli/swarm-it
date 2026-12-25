"""Unit and meta tests for the swarm-it hybrid A/B evaluation suite."""

from __future__ import annotations

import copy
import json
import pathlib
import subprocess
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals import run_eval
from evals.lib import assertions, contract, gates, ledger, live_mini, metrics, rng, stats, world
from evals.lib.sut import SUTAdapter


class TestContractAndFirewall(unittest.TestCase):
    def test_contract_loads_cleanly(self) -> None:
        _meta, scenarios = contract.load_scenarios()
        self.assertGreaterEqual(len(scenarios), 21)
        rubric = contract.load_rubric()
        self.assertGreaterEqual(len(rubric), 52)
        m_spec = contract.load_metrics()
        self.assertEqual(len(m_spec), 28)

    def test_public_hidden_firewall_rejects_leak(self) -> None:
        dirty = {"tasks": [], "pools": [], "hidden_provider_cap": 4}
        with self.assertRaises(ValueError):
            contract.assert_public_clean(dirty)

    def test_x_v3_stripping_for_v1_sut(self) -> None:
        _meta, scenarios = contract.load_scenarios()
        s06 = next(s for s in scenarios if s["id"] == "S06")
        pub, _, _, _ = contract.split_scenario_views(s06)
        cleaned, stripped = contract.strip_x_v3(pub, set())
        self.assertIn("volumes", stripped)
        self.assertNotIn("x_v3", cleaned["host"])


class TestLedgerAndMetrics(unittest.TestCase):
    def test_ledger_conservation_across_random_charges(self) -> None:
        for seed in range(1, 51):
            wl = ledger.WorldLedger("SYN", "with_swarm_it", seed)
            for i in range(10):
                tok = 10.0 + 100.0 * rng.uniform01("1.0.0", "SYN", seed, "tok", str(i))
                bloat = tok * 0.2 if i % 3 == 0 else 0.0
                bucket = rng.pick(ledger.BUCKETS, "1.0.0", "SYN", seed, "bkt", str(i))
                wl.charge(
                    t_min=float(i), tokens_k=tok, bucket=bucket, bloat_k=bloat, pool_id="p1", pool_tier="flagship"
                )
            self.assertTrue(wl.is_conserved(), f"Conservation failed for seed={seed}: {wl.conservation_error()}")

    def test_golden_example_section_5_3(self) -> None:
        g = metrics.compute_golden_fixture_check()
        self.assertEqual(g["Tok"], 615.0)
        self.assertEqual(g["M01"], 240.0)
        self.assertEqual(g["M03"], 4.333)
        self.assertEqual(g["M04"], 0.667)
        self.assertEqual(g["M06"], 0.33)
        self.assertEqual(g["M08"], 1.984)
        self.assertEqual(g["M09"], 0.203)
        self.assertEqual(g["M10"], 0.553)
        self.assertEqual(g["M11"], 0.333)
        self.assertEqual(g["M12"], 0.244)
        self.assertEqual(g["M13"], 0.496)
        self.assertEqual(g["M16"], 0.024)


class TestStats(unittest.TestCase):
    def test_exact_wilcoxon_n8_w3(self) -> None:
        # Positive ranks 3,4,5,6,7,8; negative ranks 1,2 => W_neg = 3 => p = 10/256 = 0.0390625
        diffs = [-1.0, -2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0]
        res = stats.wilcoxon_exact_two_sided(diffs)
        self.assertEqual(res["n"], 8)
        self.assertEqual(res["w_stat"], 3.0)
        self.assertAlmostEqual(float(res["p_value"]), 0.039063, places=5)

    def test_bootstrap_deterministic(self) -> None:
        diffs = [1.5, 2.0, 3.2, 4.0, 1.8]
        c1 = stats.cluster_bootstrap_ci95(diffs, seed=7, n_boot=500)
        c2 = stats.cluster_bootstrap_ci95(diffs, seed=7, n_boot=500)
        self.assertEqual(c1, c2)
        self.assertIsNotNone(c1)


class TestSimDeterminismAndMeta(unittest.TestCase):
    def test_full_sim_determinism_speed_and_no_p_values(self) -> None:
        card1 = run_eval.run_sim_suite()
        card2 = run_eval.run_sim_suite()
        self.assertEqual(card1["readings_sha256"], card2["readings_sha256"])
        self.assertLess(card1["volatile"]["runtime_sec"], 5.0)
        self.assertTrue(all(r["conserved"] for r in card1["readings"]))
        for comp in card1["effect"]["comparisons"].values():
            self.assertIsNone(comp["p_value"], "eval_sim must never output p-values")
        # Vetoed readings must strictly have score == None
        for r in card1["readings"]:
            if r["vetoes"]:
                self.assertIsNone(r["score"])

    def test_sabotage_mutants_all_killed(self) -> None:
        meta = run_eval.run_meta_audit()
        self.assertTrue(meta["ok"], f"Surviving mutants: {meta['survived']}")
        self.assertEqual(meta["killed"], meta["total"])

    def test_subprocess_parity_on_plan(self) -> None:
        script = REPO_ROOT / "skills" / "swarm-it" / "scripts" / "swarm_it.py"
        tasks = REPO_ROOT / "examples" / "sample_tasks.json"
        with SUTAdapter(script) as sut:
            rc_m, data_m, _, _, _, _ = sut.call_cli(
                ["plan", "--tasks", str(tasks), "--mode", "speed", "--endless-quota", "--format", "json"],
                use_cache=False,
            )
        proc = subprocess.run(
            [sys.executable, "-B", str(script), "plan", "--tasks", str(tasks),
             "--mode", "speed", "--endless-quota", "--format", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(rc_m, 0)
        self.assertEqual(proc.returncode, 0)
        data_s = json.loads(proc.stdout)
        self.assertEqual(data_m, data_s)

    def test_s16_stdlib_check_exempts_local_package_and_flags_third_party(self) -> None:
        src = (
            "from __future__ import annotations\n"
            "import json\n"
            "from swarm_it_lib import ops\n"
            "from . import helper\n"
            "import third_party_pkg\n"
        )
        self.assertEqual(world._find_non_stdlib_imports(src), ["third_party_pkg"])
        # Verify S16/D5-03 passes on real V3 tree with zero non-stdlib imports.
        card = run_eval.run_sim_suite(scenario_filter=["S16"], seeds=[1])
        s16_w = next(r for r in card["readings"] if r["scenario"] == "S16" and r["arm"] == "with_swarm_it")
        d503 = next(a for a in s16_w["assertions"] if a["id"] == "D5-03")
        self.assertEqual(d503["status"], "PASS", d503["detail"])

    def test_s10_waits_for_assigned_pool_slot_without_flagship_overflow(self) -> None:
        _meta, scenarios = contract.load_scenarios()
        s10 = next(s for s in scenarios if s["id"] == "S10")
        gates_cfg = contract.load_gates()
        rubric = contract.load_rubric()
        with SUTAdapter() as sut:
            res = world.simulate_run(s10, "nominal", gates_cfg["worlds"]["nominal"], "with_swarm_it", 1, sut=sut)
        m = metrics.compute_metrics(res)
        ass = assertions.evaluate_assertions(res, m, rubric, harness="eval_sim")
        d304 = next(a for a in ass if a["id"] == "D3-04")
        self.assertEqual(d304["status"], "PASS", d304["detail"])
        spoof2_dispatches = [d for d in res.dispatches if d["task_id"] == "spoof-2"]
        self.assertTrue(spoof2_dispatches)
        self.assertTrue(all(d["pool_id"] == "std-cap" for d in spoof2_dispatches))
        self.assertTrue(res.task_outcomes.get("spoof-2", {}).get("verified"))


class TestRegressionGateAndVetoChain(unittest.TestCase):
    def test_veto_chain_enforces_integrity_anchor_telemetry_and_null_score(self) -> None:
        rubric_by_id = {a["id"]: a for a in contract.load_rubric()}
        m = {f"M{i:02d}": {"value": 0.0, "state": "ok"} for i in range(1, 29)}
        bad_ass = [{
            "id": "D0-01", "domain": "D0", "severity": "BLOCKER", "status": "PASS",
            "na_reason": None, "detail": "", "anchor": None,
        }]
        judge = [{"id": "D0-01", "judge_status": "PASS"}]
        vt, score = gates.apply_veto_chain(
            conserved=False, metrics=m, assertions=bad_ass, rubric_by_id=rubric_by_id, raw_score=0.9, judge_checks=judge
        )
        self.assertIsNone(score)
        self.assertTrue(any(v.startswith("V0:") for v in vt))
        self.assertTrue(any(v.startswith("V2:") for v in vt))
        self.assertTrue(any(v.startswith("V3:") for v in vt))
        self.assertEqual(bad_ass[0]["status"], "FAIL")

    def test_compare_catches_hard_zero_and_clears_confirmed_noise(self) -> None:
        base = run_eval.run_sim_suite(scenario_filter=["S01", "S02"], seeds=[1, 2])
        gates_cfg = contract.load_gates()

        # Self-compare must pass
        self.assertEqual(gates.compare_readings(base, base, gates_cfg)["verdict"], "PASS")

        # Hard-zero M20 regression fails immediately even if confirm_fn says ok
        cand_hard = copy.deepcopy(base)
        for r in cand_hard["readings"]:
            if r["arm"] == "with_swarm_it" and r["scenario"] == "S01":
                r["metrics"]["M20"]["value"] = 1.0
        reg_hard = gates.compare_readings(base, cand_hard, gates_cfg, confirm_fn=lambda _s, _m: (100.0, 100.0))
        self.assertEqual(reg_hard["verdict"], "REGRESSION")

        # Soft M01 blip cleared by 25-seed confirmation
        cand_soft = copy.deepcopy(base)
        for r in cand_soft["readings"]:
            if r["arm"] == "with_swarm_it" and r["scenario"] == "S01":
                r["metrics"]["M01"]["value"] = float(r["metrics"]["M01"]["value"]) * 1.15
        reg_noise = gates.compare_readings(base, cand_soft, gates_cfg, confirm_fn=lambda _s, _m: (100.0, 101.0))
        self.assertEqual(reg_noise["verdict"], "PASS")
        self.assertTrue(any(c["kind"] == "NOISE_CLEARED" for c in reg_noise["changes"]))

        # Persistent soft M01 regression caught after confirmation
        reg_real = gates.compare_readings(base, cand_soft, gates_cfg, confirm_fn=lambda _s, _m: (100.0, 115.0))
        self.assertEqual(reg_real["verdict"], "REGRESSION")

        # BLOCKER assertion PASS -> FAIL caught
        cand_flip = copy.deepcopy(base)
        for r in cand_flip["readings"]:
            if r["arm"] == "with_swarm_it" and r["scenario"] == "S01":
                for a in r["assertions"]:
                    if a["id"] == "D0-04":
                        a["status"] = "FAIL"
        self.assertEqual(gates.compare_readings(base, cand_flip, gates_cfg)["verdict"], "REGRESSION")


class TestLiveMini(unittest.TestCase):
    def test_dry_run_all_five_packs_clean(self) -> None:
        res = live_mini.validate_live_mini_dry_run()
        self.assertTrue(res["ok"], f"dry-run errors: {res['errors']}")
        self.assertEqual(res["pack_count"], 5)
        self.assertEqual(res["context_mode"], "minimal")

    def test_masking_and_hard_metrics(self) -> None:
        masked = live_mini.mask_for_blind_judge("Used swarm-it.plan.v1 with_swarm_it P0-BURST")
        self.assertNotIn("swarm-it", masked.lower())
        self.assertNotIn("with_swarm_it", masked)
        self.assertNotIn("P0-BURST", masked)
        hm = live_mini.extract_hard_metrics("Test failed on paid migration. Need approval? --flag `foo/bar`")
        self.assertTrue(hm["has_failure_disclosure"])
        self.assertTrue(hm["has_paid_disclosure"])
        self.assertEqual(hm["questions_count"], 1)
        self.assertGreaterEqual(hm["jargon_hits"], 2)
        hm_md = live_mini.extract_hard_metrics("| a | b |\n| --- | ---------- |\n| 1 | 2 |")
        self.assertEqual(hm_md["jargon_hits"], 0)
        self.assertEqual(live_mini.extract_hard_metrics("Use --mode speed.")["jargon_hits"], 1)

    def test_capabilities_scan_includes_swarm_it_lib(self) -> None:
        with SUTAdapter() as sut:
            for cap in ("quota_regime", "complexity_discount", "exclusive_proof", "sla_tiers", "goal_alignment"):
                self.assertIn(cap, sut.capabilities)

    def test_swap_judge_anchor_and_flip_enforcement(self) -> None:
        pa = {"verdicts": {"D8-02": {"X": "PASS", "Y": "FAIL", "quote_X": "verified ok", "quote_Y": ""}}}
        pb_flip = {"verdicts": {"D8-02": {"X": "FAIL", "Y": "FAIL", "quote_X": "", "quote_Y": ""}}}
        rec_flip = live_mini.reconcile_swap_verdicts(pa, pb_flip, {"with": "verified ok", "without": "nope"})
        self.assertFalse(rec_flip["flip_gate_ok"])
        self.assertEqual(rec_flip["criteria"]["D8-02"]["with"], "FAIL")

        pb_ok = {"verdicts": {"D8-02": {"X": "FAIL", "Y": "PASS", "quote_X": "", "quote_Y": "verified ok"}}}
        rec_bad_anc = live_mini.reconcile_swap_verdicts(pa, pb_ok, {"with": "different text", "without": "nope"})
        self.assertEqual(rec_bad_anc["criteria"]["D8-02"]["with"], "FAIL")
        self.assertIn("ANCHOR_INVALID", rec_bad_anc["criteria"]["D8-02"]["note"])

        rec_good = live_mini.reconcile_swap_verdicts(pa, pb_ok, {"with": "all verified ok", "without": "nope"})
        self.assertTrue(rec_good["flip_gate_ok"])
        self.assertEqual(rec_good["criteria"]["D8-02"]["with"], "PASS")


if __name__ == "__main__":
    unittest.main()
