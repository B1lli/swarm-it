"""Deterministic positive & negative controls for missed-parallelism & bottleneck audit."""

from __future__ import annotations

import pathlib
import sys
import unittest

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[1] / "skills" / "swarm-it" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import swarm_it as si  # noqa: E402
from swarm_it_lib import ops as _ops  # noqa: E402
from swarm_it_lib import parallel_audit as _pa  # noqa: E402


class TestParallelAudit(unittest.TestCase):
    def test_positive_missed_parallelism_hotspots_and_counterfactual(self) -> None:
        tasks = [
            {
                "id": "eng-1", "tier": "T1", "ev": 10.0, "p50_min": 9.0, "p90_min": 18.0,
                "write_scope": ["forge/engine.py"], "gates_mounted": True,
            },
            {
                "id": "eng-2", "tier": "T1", "ev": 9.0, "p50_min": 11.0, "p90_min": 24.0,
                "write_scope": ["forge/engine.py"], "gates_mounted": True,
            },
            {
                "id": "eng-3", "tier": "T2", "ev": 8.0, "p50_min": 7.0, "p90_min": 15.0,
                "write_scope": ["forge/engine.py"], "gates_mounted": True,
            },
            {
                "id": "gates-1", "tier": "T2", "ev": 9.0, "p50_min": 6.0, "p90_min": 14.0,
                "write_scope": ["forge/gates.py"], "gates_mounted": True,
            },
            {
                "id": "rca-tail", "tier": "T2", "ev": 9.5, "p50_min": 14.0, "p90_min": 48.0,
                "read_only": True, "read_scope": ["forge/gates.py"], "depends_on": ["gates-1"],
                "gates_mounted": True,
            },
            {
                "id": "docs-dep", "tier": "T4", "ev": 4.0, "p50_min": 2.0, "p90_min": 5.0,
                "write_scope": ["docs/notes.md"], "depends_on": ["eng-1"], "gates_mounted": True,
            },
            {
                "id": "rev-ro", "tier": "T3", "ev": 5.0, "p50_min": 2.0, "p90_min": 4.0,
                "read_only": True, "read_scope": ["forge/gates.py"], "gates_mounted": True,
            },
            {
                "id": "lock-a", "tier": "T3", "ev": 6.0, "p50_min": 3.0, "p90_min": 8.0,
                "write_scope": ["tests/test_a.py"], "verify_locks": ["pytest-suite"], "gates_mounted": True,
            },
            {
                "id": "lock-b", "tier": "T3", "ev": 6.0, "p50_min": 3.0, "p90_min": 7.0,
                "write_scope": ["tests/test_b.py"], "verify_locks": ["pytest-suite"], "gates_mounted": True,
            },
            {
                "id": "misclass", "tier": "T3", "category": "async_pack_review", "ev": 5.0,
                "p50_min": 3.0, "p90_min": 6.0, "write_scope": ["docs/audit.md"], "gates_mounted": True,
            },
            {
                "id": "noscope", "tier": "T3", "ev": 4.0, "p50_min": 2.0, "p90_min": 4.0,
                "gates_mounted": True,
            },
            {
                "id": "dir-a", "tier": "T3", "ev": 5.0, "p50_min": 2.0, "p90_min": 5.0,
                "write_scope": ["src/pkg/"], "gates_mounted": True,
            },
            {
                "id": "dir-b", "tier": "T3", "ev": 5.0, "p50_min": 2.0, "p90_min": 5.0,
                "write_scope": ["src/pkg/"], "gates_mounted": True,
            },
        ]
        plan = si.run_plan(tasks, mode="speed", endless_quota=True)
        sm = plan["schedule_metrics"]
        mp = plan["missed_parallelism"]
        bn = plan["bottlenecks"]

        # Critical path is gates-1 (14) -> rca-tail (48) = 62m; engine chain is 18+24+15 = 57m
        self.assertEqual(sm["makespan_p90_min"], 62.0)
        self.assertEqual([c["id"] for c in bn["critical_path_tasks"]], ["gates-1", "rca-tail"])
        # Exact counterfactual: halving rca-tail (48 -> 24) hits secondary 57m chain, so saving is 5.0m, not 24.0m
        top = bn["top_bottleneck"]
        self.assertEqual(top["id"], "rca-tail")
        self.assertEqual(top["makespan_saved_min"], 5.0)

        kinds = {(it["kind"], it["task"]) for it in mp["items"]}
        self.assertIn(("conflict_serialized", "eng-1"), kinds)
        self.assertIn(("conflict_serialized", "eng-3"), kinds)
        self.assertIn(("conflict_serialized", "rev-ro"), kinds)
        self.assertIn(("disjoint_dep_candidate", "docs-dep"), kinds)
        self.assertNotIn(("disjoint_dep_candidate", "rca-tail"), kinds)  # read_scope overlaps gates-1 write_scope
        self.assertIn(("wave_barrier_delay", "docs-dep"), kinds)
        self.assertIn(("workload_misclass_risk", "misclass"), kinds)
        self.assertIn(("missing_write_scope", "noscope"), kinds)
        self.assertIn(("coarse_dir_scope", "dir-b"), kinds)

        rev_item = next(it for it in mp["items"] if it["task"] == "rev-ro" and it["kind"] == "conflict_serialized")
        self.assertEqual(rev_item["unlock_action"], "allow_stale_read")

        hs_by_name = {h["hotspot"]: h for h in bn["hotspots"]}
        self.assertIn("forge/engine.py", hs_by_name)
        # Distinct blockers on forge/engine.py: eng-1 (18m) + eng-2 (24m) = 42m (no double count)
        self.assertEqual(hs_by_name["forge/engine.py"]["serial_wait_min"], 42.0)
        self.assertIn("lock:pytest-suite", hs_by_name)
        self.assertIn("src/pkg", hs_by_name)

        md = si.render_plan_md(plan)
        dry = _ops.render_dry_run_card(plan)
        for text in (md, dry):
            self.assertIn("## Missed Parallelism", text)
            self.assertIn("## Time Bottlenecks & Hotspots", text)
            self.assertIn("rca-tail", text)

    def test_bun_lock_static_hotspot_and_build_dep_no_false_positive(self) -> None:
        tasks = [
            {
                "id": "dep-a", "tier": "T3", "ev": 6.0, "p50_min": 4.0, "p90_min": 10.0,
                "write_scope": ["bun.lock"], "gates_mounted": True,
            },
            {
                "id": "dep-b", "tier": "T3", "ev": 6.0, "p50_min": 4.0, "p90_min": 12.0,
                "write_scope": ["bun.lock"], "gates_mounted": True,
            },
            {
                "id": "build", "tier": "T3", "category": "heavy_build", "ev": 7.0,
                "p50_min": 5.0, "p90_min": 15.0, "write_scope": ["scripts/build.ts"], "gates_mounted": True,
            },
            {
                "id": "smoke", "tier": "T3", "category": "browser_ui", "ev": 7.0,
                "p50_min": 4.0, "p90_min": 10.0, "read_only": True, "depends_on": ["build"], "gates_mounted": True,
            },
        ]
        plan = si.run_plan(tasks, mode="speed", endless_quota=True)
        self.assertTrue(any(w["hotspot"] == "bun.lock" for w in plan["shared_hotspot_warnings"]))
        disjoint = [it for it in plan["missed_parallelism"]["items"] if it["kind"] == "disjoint_dep_candidate"]
        self.assertEqual(disjoint, [])

    def test_negative_control_already_max_parallel(self) -> None:
        tasks = [
            {
                "id": "a", "tier": "T3", "ev": 6.0, "p50_min": 3.0, "p90_min": 6.0,
                "write_scope": ["src/a.py"], "gates_mounted": True,
            },
            {
                "id": "b", "tier": "T3", "ev": 6.0, "p50_min": 3.0, "p90_min": 6.0,
                "write_scope": ["src/b.py"], "gates_mounted": True,
            },
            {
                "id": "c", "tier": "T3", "ev": 6.0, "p50_min": 3.0, "p90_min": 6.0,
                "write_scope": ["src/c.py"], "gates_mounted": True,
            },
        ]
        plan = si.run_plan(tasks, mode="speed", endless_quota=True)
        mp = plan["missed_parallelism"]
        sm = plan["schedule_metrics"]
        self.assertEqual(mp["status"], "max_parallel")
        self.assertEqual(mp["items"], [])
        self.assertEqual(mp["releasable_concurrency"], 0)
        self.assertEqual(mp["estimated_savable_min"], 0.0)
        self.assertEqual(sm["conflict_overhead_min"], 0.0)
        self.assertEqual(sm["barrier_waste_min"], 0.0)
        self.assertEqual(sm["speedup_vs_sequential"], 3.0)
        self.assertEqual(plan["bottlenecks"]["hotspots"], [])

    def test_negative_control_single_and_empty_and_cycle_safe(self) -> None:
        one = si.run_plan(
            [{"id": "solo", "tier": "T3", "ev": 5.0, "p50_min": 5.0, "p90_min": 15.0,
              "write_scope": ["src/solo.py"], "gates_mounted": True}],
            mode="speed", endless_quota=True,
        )
        self.assertEqual(one["missed_parallelism"]["status"], "max_parallel")
        self.assertEqual(one["missed_parallelism"]["items"], [])
        self.assertEqual(one["missed_parallelism"]["estimated_savable_min"], 0.0)
        self.assertEqual(one["bottlenecks"]["top_bottleneck"]["kind"], "single_task_floor")
        self.assertEqual(one["bottlenecks"]["top_bottleneck"]["makespan_saved_min"], 0.0)
        self.assertEqual(one["bottlenecks"]["hotspots"], [])

        empty = si.run_plan([], mode="speed", endless_quota=True)
        self.assertEqual(empty["missed_parallelism"]["status"], "max_parallel")
        self.assertIsNone(empty["bottlenecks"]["top_bottleneck"])

        cyc_plan = {
            "execution_plan": [
                {"id": "x", "wave": 0, "p90_min": 5.0, "depends_on": ["y"], "write_scope": ["a.py"]},
                {"id": "y", "wave": 0, "p90_min": 5.0, "depends_on": ["x"], "write_scope": ["b.py"]},
            ],
            "summary": {},
        }
        _pa.annotate_plan(cyc_plan)
        self.assertGreater(cyc_plan["schedule_metrics"]["makespan_p90_min"], 0.0)

    def test_host_throttle_note_emitted_under_high_pressure(self) -> None:
        cap = si.compute_machine_capacity(
            cpu_cores=12, load_1m=16.0, load_5m=14.0, load_15m=10.0,
            total_ram_gb=16.0, avail_ram_gb=5.0, swap_used_gb=0.0, disk_free_gb=18.5,
        )
        tasks = [
            {
                "id": "edit", "tier": "T3", "ev": 6.0, "p50_min": 3.0, "p90_min": 8.0,
                "write_scope": ["src/a.py"], "gates_mounted": True,
            },
            {
                "id": "ro", "tier": "T3", "ev": 5.0, "p50_min": 2.0, "p90_min": 5.0,
                "read_only": True, "gates_mounted": True,
            },
        ]
        plan = si.run_plan(tasks, capacity=cap, mode="speed", endless_quota=True)
        self.assertEqual(plan["summary"]["p0_burst"], 0)
        note = plan["bottlenecks"]["host_throttle_note"]
        self.assertIsNotNone(note)
        self.assertIn("1/2 tasks", note)


if __name__ == "__main__":
    unittest.main()
