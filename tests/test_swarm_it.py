"""Comprehensive unit tests for all 8 swarm_it.py subcommands."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_DIR = pathlib.Path(__file__).resolve().parents[1] / "skills" / "swarm-it" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import swarm_it as si  # noqa: E402


class TestHelpers(unittest.TestCase):
    def test_active_span_strips_idle_gaps(self) -> None:
        # 10m active, 2h idle gap, 5m active -> 15m active, 135m wall
        ts = [0.0, 300.0, 600.0, 7800.0, 8100.0]
        active, wall = si.active_span_sec(ts, idle_gap_sec=1800.0)
        self.assertAlmostEqual(active, 900.0, places=2)
        self.assertAlmostEqual(wall, 8100.0, places=2)

    def test_normalize_model_family_uses_public_labels(self) -> None:
        self.assertEqual(si.normalize_model_family("claude-opus-latest"), "claude-opus")
        self.assertEqual(si.normalize_model_family("claude-sonnet"), "claude-sonnet")
        self.assertEqual(si.normalize_model_family("claude-haiku"), "claude-haiku")
        self.assertEqual(si.normalize_model_family("gpt-5"), "openai-flagship")
        self.assertEqual(si.normalize_model_family("o3"), "openai-flagship")
        self.assertEqual(si.normalize_model_family("gemini-flash"), "gemini-flash")
        self.assertEqual(si.normalize_model_family("gemini-pro"), "gemini-pro")


class TestCapacity(unittest.TestCase):
    def test_healthy_vs_high_vs_critical_and_cpu_hog(self) -> None:
        healthy = si.compute_machine_capacity(
            cpu_cores=12,
            load_1m=2.0,
            load_5m=2.0,
            load_15m=1.8,
            total_ram_gb=32.0,
            avail_ram_gb=18.0,
            swap_used_gb=0.0,
            disk_free_gb=120.0,
            process_summary=si._parse_ps_summary("  %CPU    RSS COMM\n185.0 2097152 chromium\n12.0 100000 python3\n"),
        )
        self.assertEqual(healthy["pressure_level"], "healthy")
        self.assertGreater(healthy["safe_additional_workers"]["code_edit"], 1)
        self.assertEqual(len(healthy["processes"]["cpu_hogs"]), 1)
        self.assertEqual(healthy["processes"]["cpu_hogs"][0]["proc"], "chromium")
        self.assertIn("cpu_hogs_detected:1", healthy["reasons"])

        high = si.compute_machine_capacity(
            cpu_cores=8,
            load_1m=9.5,
            load_5m=9.0,
            load_15m=8.0,
            total_ram_gb=16.0,
            avail_ram_gb=5.0,
            swap_used_gb=2.5,
            disk_free_gb=40.0,
        )
        self.assertEqual(high["pressure_level"], "high")
        self.assertTrue(high["remote_overflow_recommended"])
        self.assertEqual(high["safe_additional_workers"]["heavy_build"], 0)
        self.assertLessEqual(high["safe_additional_workers"]["code_edit"], 1)

        critical = si.compute_machine_capacity(
            cpu_cores=8,
            load_1m=2.0,
            load_5m=2.0,
            load_15m=2.0,
            total_ram_gb=16.0,
            avail_ram_gb=10.0,
            swap_used_gb=0.0,
            disk_free_gb=12.0,
        )
        self.assertEqual(critical["pressure_level"], "critical")
        self.assertEqual(critical["safe_additional_workers"]["llm_io"], 0)
        self.assertEqual(critical["wave0_vanguard_budget"]["max_local_workers"], 0)
        self.assertGreater(critical["safe_additional_workers"]["remote_offload"], 0)

    def test_macos_and_linux_parsers(self) -> None:
        vm_sample = (
            "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            "Pages free:                               10000.\n"
            "Pages inactive:                           20000.\n"
            "Pages speculative:                         5000.\n"
            "Pages purgeable:                           5000.\n"
        )
        self.assertAlmostEqual(si._parse_macos_vm_stat(vm_sample, 16.0), 0.61, places=2)
        self.assertAlmostEqual(si._parse_macos_swap_gb("vm.swapusage: used = 2048.0M"), 2.0, places=2)
        tot, avail, swap = si._parse_linux_meminfo(
            "MemTotal:       16777216 kB\nMemAvailable:    8388608 kB\n"
            "SwapTotal:       4194304 kB\nSwapFree:        3145728 kB\n"
        )
        self.assertEqual((tot, avail, swap), (16.0, 8.0, 1.0))


class TestQuickstart(unittest.TestCase):
    def test_wave0_speed_prioritizes_fanout_and_avoids_collisions(self) -> None:
        cap = si.compute_machine_capacity(
            cpu_cores=16, load_1m=1.0, load_5m=1.0, load_15m=1.0,
            total_ram_gb=32.0, avail_ram_gb=20.0, swap_used_gb=0.0, disk_free_gb=100.0,
        )
        tasks = [
            {"id": "leaf-fast", "ev": 5.0, "p50_min": 2.0, "p90_min": 4.0, "read_only": True},
            {"id": "root-blocker", "ev": 4.0, "p50_min": 5.0, "p90_min": 10.0, "write_scope": ["src/core.py"]},
            {"id": "child-1", "depends_on": ["root-blocker"], "ev": 8.0, "p50_min": 3.0, "p90_min": 6.0},
            {"id": "child-2", "depends_on": ["root-blocker"], "ev": 8.0, "p50_min": 3.0, "p90_min": 6.0},
            {"id": "clash-root", "ev": 4.0, "p50_min": 5.0, "p90_min": 10.0, "write_scope": ["src/core.py"]},
            {"id": "unmounted", "ev": 9.0, "gates_mounted": False},
        ]
        qs = si.run_quickstart(tasks, capacity=cap, mode="speed", max_wave0=4)
        ids = [x["id"] for x in qs["wave0_launch_now"]]
        self.assertEqual(ids[0], "root-blocker")
        self.assertNotIn("clash-root", ids)
        self.assertNotIn("child-1", ids)
        self.assertNotIn("unmounted", ids)
        self.assertIn("plan --tasks", " ".join(qs["parallel_analysis_commands"]))
        self.assertIn("--mode speed", " ".join(qs["parallel_analysis_commands"]))


class TestCensus(unittest.TestCase):
    def test_policies_stale_reset_and_fallback_hints(self) -> None:
        now_ts = si.parse_ts("2026-06-01T12:00:00Z")
        with tempfile.TemporaryDirectory() as td:
            pools_path = pathlib.Path(td) / "pools.json"
            pools_path.write_text(
                json.dumps(
                    {
                        "pools": [
                            {
                                "id": "codex-low",
                                "provider": "local-codex",
                                "pool_type": "cli",
                                "models": ["codex"],
                                "remaining_pct": 18.0,
                                "reserve_pct": 10.0,
                                "minutes_to_reset": 120,
                            },
                            {
                                "id": "stale-pool",
                                "provider": "api",
                                "models": ["gpt-5"],
                                "remaining_pct": 40.0,
                                "reset_at": "2026-06-01T11:00:00Z",
                            },
                            {
                                "id": "paid-blocked",
                                "provider": "api",
                                "models": ["o3"],
                                "remaining_pct": 100.0,
                                "is_metered_paid": True,
                                "authorized_paid": False,
                                "peak_hour_multiplier": 2.0,
                            },
                            {
                                "id": "healthy-expiring",
                                "provider": "local-claude",
                                "pool_type": "cli",
                                "models": ["claude-opus"],
                                "remaining_pct": 75.0,
                                "minutes_to_reset": 90,
                                "api_key": "must-be-stripped",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            cen = si.run_census(
                skip_remote=True,
                skip_local=True,
                pools_json=str(pools_path),
                reserve_pct=10.0,
                reserve_hint_pct=15.0,
                now_ts=now_ts,
            )
            self.assertTrue(cen["policies"]["no_reset_forever"])
            self.assertFalse(cen["policies"]["allow_unapproved_paid"])
            self.assertEqual(cen["warnings"], [])
            by_id = {p["id"]: p for p in cen["pools"]}
            self.assertIn("stale", by_id["stale-pool"]["reasons"])
            self.assertFalse(by_id["stale-pool"]["eligible"])
            self.assertIn("paid_not_authorized", by_id["paid-blocked"]["reasons"])
            self.assertEqual(by_id["paid-blocked"]["peak_hour_multiplier"], 2.0)
            self.assertNotIn("api_key", by_id["healthy-expiring"])
            self.assertTrue(by_id["healthy-expiring"]["is_expiring"])
            self.assertEqual(len(cen["fallback_hints"]), 1)
            self.assertIn("codex-low", cen["fallback_hints"][0])

    def test_optional_remote_cli_skipped_when_unset_and_parsed_when_mocked(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(si.REMOTE_CLI_ENV, None)
            cen = si.run_census(skip_local=True)
            self.assertEqual(cen["warnings"], [])
            self.assertEqual(cen["pools"], [])

        payload = {
            "global_policy": {"stop_dispatch_below_pct": 10},
            "machines": [
                {
                    "id": "node-a",
                    "online": True,
                    "quotas": [{"provider": "claude-sonnet", "remaining_pct": 60, "reset_at": "2026-06-01T16:00:00Z"}],
                }
            ],
        }
        parsed = si.parse_remote_queue_payload(payload)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["id"], "remote-node-a-claude-sonnet")
        self.assertTrue(parsed[0]["supports_remote"])
        self.assertEqual((parsed[0]["initial_concurrency"], parsed[0]["max_concurrency"]), (2, 4))

        payload_conc = {
            "global_policy": {"stop_dispatch_below_pct": 10},
            "machines": [
                {
                    "id": "m-busy", "online": True,
                    "metadata": {"max_concurrent": 3, "active_claims": 1},
                    "quotas": [{"provider": "codex", "remaining_pct": 60, "reset_at": "2026-06-01T22:00:00Z"}],
                },
                {
                    "id": "m-one", "online": True,
                    "metadata": {"max_concurrent": 1, "active_claims": 0},
                    "quotas": [{"provider": "claude-sonnet", "remaining_pct": 50, "reset_at": "2026-06-01T22:00:00Z"}],
                },
                {
                    "id": "m-avail", "online": True,
                    "metadata": {"max_concurrent": 5, "available_slots": 2},
                    "quotas": [{"provider": "codex", "remaining_pct": 50, "reset_at": "2026-06-01T22:00:00Z"}],
                },
                {
                    "id": "m-full", "online": True,
                    "metadata": {"max_concurrent": 3, "active_claims": 3},
                    "quotas": [{"provider": "codex", "remaining_pct": 50, "reset_at": "2026-06-01T22:00:00Z"}],
                },
            ],
        }
        by_id = {p["id"]: p for p in si.parse_remote_queue_payload(payload_conc)}
        self.assertEqual((by_id["remote-m-busy-codex"]["initial_concurrency"],
                          by_id["remote-m-busy-codex"]["max_concurrency"]), (2, 3))
        self.assertEqual((by_id["remote-m-one-claude-sonnet"]["initial_concurrency"],
                          by_id["remote-m-one-claude-sonnet"]["max_concurrency"]), (1, 1))
        self.assertEqual((by_id["remote-m-avail-codex"]["initial_concurrency"],
                          by_id["remote-m-avail-codex"]["max_concurrency"]), (2, 5))
        self.assertTrue(by_id["remote-m-full-codex"]["blocked"])
        norm_full = si._enrich_pool(by_id["remote-m-full-codex"], 1780315200.0, 10.0)
        self.assertEqual((norm_full["concurrency_advice"]["initial"], norm_full["concurrency_advice"]["max"]), (0, 0))


class TestProfileAndPlan(unittest.TestCase):
    def test_profile_custom_jsonl_and_plan_dual_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            jl = pathlib.Path(td) / "hist.jsonl"
            rows = [
                {"category": "fast_edit_or_check", "duration_min": 4.0, "tokens_k": 50, "model": "claude-sonnet"},
                {"category": "fast_edit_or_check", "duration_min": 6.0, "tokens_k": 70, "model": "claude-sonnet"},
                {"category": "fast_edit_or_check", "duration_min": 10.0, "tokens_k": 90, "model": "claude-sonnet"},
                {"category": "fast_edit_or_check", "duration_min": 18.0, "tokens_k": 110, "model": "claude-sonnet"},
            ]
            jl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            prof = si.run_profile(sources=[], custom_jsonl=[str(jl)])
            self.assertEqual(prof["sample_count"], 4)
            self.assertEqual(prof["by_category"]["fast_edit_or_check"]["p50_min"], 8.0)

            # Mode A: speed + endless-quota works with zero census and orders critical path first
            tasks = [
                {"id": "cp-root", "tier": "T2", "ev": 5.0, "p50_min": 10.0, "p90_min": 20.0, "write_scope": ["a.py"]},
                {"id": "cp-leaf", "tier": "T2", "ev": 5.0, "p50_min": 25.0, "p90_min": 50.0, "depends_on": ["cp-root"]},
                {"id": "short-side", "tier": "T4", "ev": 5.0, "p50_min": 2.0, "p90_min": 4.0, "read_only": True},
                {"id": "redline-reset", "tier": "T3", "ev": 9.0, "requires_quota_reset": True},
                {"id": "redline-holdout", "tier": "T3", "ev": 9.0, "touches_holdout": True},
                {"id": "unmounted", "tier": "T3", "ev": 9.0, "gates_mounted": False},
                {"id": "cyc-a", "depends_on": ["cyc-b"], "ev": 5.0},
                {"id": "cyc-b", "depends_on": ["cyc-a"], "ev": 5.0},
            ]
            cap = si.compute_machine_capacity(
                cpu_cores=16, load_1m=1.0, load_5m=1.0, load_15m=1.0,
                total_ram_gb=32.0, avail_ram_gb=20.0, swap_used_gb=0.0, disk_free_gb=100.0,
            )
            sp = si.run_plan(tasks, capacity=cap, mode="speed", endless_quota=True)
            self.assertEqual(sp["mode"], "speed")
            self.assertTrue(sp["endless_quota"])
            order = [x["id"] for x in sp["execution_plan"]]
            self.assertEqual(order[0], "cp-root")
            hold_map = {h["id"]: h["reason"] for h in sp["hold_list"]}
            self.assertEqual(hold_map["redline-reset"], "red_line_no_reset_forever")
            self.assertEqual(hold_map["redline-holdout"], "red_line_data_boundary")
            self.assertEqual(hold_map["unmounted"], "gates_not_mounted")
            self.assertEqual(hold_map["cyc-a"], "dependency_cycle")

            # Mode B: quota mode enforces peak avoidance, T1 flagship-only, T4 lean preference, queue_wait gate 5
            cen = {
                "pools": [
                    {
                        "id": "flag-peak", "model_tier": "flagship", "eligible": True, "usable_pct": 80.0,
                        "minutes_to_reset": 120.0, "peak_hour_multiplier": 2.0, "queue_wait_p90_min": 0.0,
                        "supports_local": True, "supports_remote": True, "token_capacity_k": 3000.0,
                        "concurrency_advice": {"initial": 2, "max": 4},
                    },
                    {
                        "id": "flag-offpeak", "model_tier": "flagship", "eligible": True, "usable_pct": 80.0,
                        "minutes_to_reset": 120.0, "peak_hour_multiplier": 1.0, "queue_wait_p90_min": 5.0,
                        "supports_local": True, "supports_remote": True, "token_capacity_k": 3000.0,
                        "concurrency_advice": {"initial": 2, "max": 4},
                    },
                    {
                        "id": "lean-offpeak", "model_tier": "lean", "eligible": True, "usable_pct": 80.0,
                        "minutes_to_reset": 120.0, "peak_hour_multiplier": 1.0, "queue_wait_p90_min": 0.0,
                        "supports_local": True, "supports_remote": True, "token_capacity_k": 3000.0,
                        "concurrency_advice": {"initial": 4, "max": 6},
                    },
                    {
                        "id": "slow-queue-std", "model_tier": "standard", "eligible": True, "usable_pct": 80.0,
                        "minutes_to_reset": 60.0, "peak_hour_multiplier": 1.0, "queue_wait_p90_min": 25.0,
                        "supports_local": False, "supports_remote": True, "token_capacity_k": 3000.0,
                        "concurrency_advice": {"initial": 2, "max": 4},
                    },
                ]
            }
            q_tasks = [
                {
                    "id": "t1-audit", "tier": "T1", "ev": 9.0, "urgency": 1.0,
                    "p50_min": 8.0, "p90_min": 15.0, "read_only": True,
                },
                {
                    "id": "t4-chore", "tier": "T4", "ev": 2.0, "urgency": 1.0,
                    "p50_min": 1.0, "p90_min": 3.0, "read_only": True,
                },
                {
                    "id": "t3-reroute-fast-queue", "tier": "T3", "ev": 4.0,
                    "p50_min": 15.0, "p90_min": 20.0, "read_only": True,
                },
                {
                    "id": "t3-queue-blocked", "tier": "T3", "ev": 4.0,
                    "p50_min": 15.0, "p90_min": 22.0, "queue_wait_p90_min": 5.0, "read_only": True,
                },
            ]
            qp = si.run_plan(q_tasks, census=cen, mode="quota", window_min=30.0)
            pmap = {x["id"]: x["assigned_pool"] for x in qp["execution_plan"]}
            self.assertEqual(pmap["t1-audit"], "flag-offpeak")
            self.assertEqual(pmap["t4-chore"], "lean-offpeak")
            self.assertEqual(pmap["t3-reroute-fast-queue"], "flag-offpeak")
            self.assertIn("t3-queue-blocked", {h["id"] for h in qp["hold_list"]})

            # Running wave-0 task blocks colliding file in wave 0 subwave 0
            collide_tasks = [
                {"id": "w0-live", "ev": 8.0, "p50_min": 4.0, "p90_min": 8.0, "write_scope": ["src/app.py"]},
                {"id": "w0-collide", "ev": 8.0, "p50_min": 4.0, "p90_min": 8.0, "write_scope": ["src/app.py"]},
            ]
            rp = si.run_plan(collide_tasks, census=cen, running_task_ids=["w0-live"], mode="quota", window_min=60.0)
            self.assertEqual(rp["execution_plan"][0]["subwave"], 1)


class TestFillersPaceReport(unittest.TestCase):
    def test_suggest_fillers_scans_structure_and_skips_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "src").mkdir()
            # Large untested file with TODO/FIXME markers
            lines = (
                ["# header\n"]
                + [f"x_{i} = {i}\n" for i in range(410)]
                + ["# TO" + "DO: check\n", "# FIX" + "ME: edge\n"]
            )
            (root / "src" / "big_mod.py").write_text("".join(lines), encoding="utf-8")
            (root / ".env").write_text("SECRET_VALUE=do_not_read_me\n", encoding="utf-8")
            (root / "src" / "a.py").write_text("val = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("val = 2\n", encoding="utf-8")

            res = si.suggest_fillers(str(root), window_min=25.0, tier="flagship")
            self.assertEqual(res["recommendation"], "run_fillers")
            self.assertGreaterEqual(res["repo_summary"]["skipped_sensitive"], 1)
            self.assertEqual(res["repo_summary"]["total_todo_markers"], 1)
            self.assertEqual(res["repo_summary"]["total_fixme_markers"], 1)
            self.assertNotIn("do_not_read_me", json.dumps(res))
            # Directly feedable into plan
            pl = si.run_plan(res["tasks"], mode="speed", endless_quota=True, window_min=25.0)
            self.assertGreater(len(pl["execution_plan"]), 0)

            # Too-tiny window -> leave_unspent
            tiny = si.suggest_fillers(str(root), window_min=2.0, tier="flagship")
            self.assertEqual(tiny["recommendation"], "leave_unspent")
            self.assertEqual(tiny["tasks"], [])

    def test_pace_all_directives_and_cache_keepalive(self) -> None:
        prev = {
            "generated_at": "2026-06-01T12:00:00Z",
            "pools": [
                {
                    "id": "p-track", "remaining_pct": 70.0, "usable_pct": 60.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 120.0, "target_burn_pct_per_hr": 30.0,
                },
                {
                    "id": "p-under", "remaining_pct": 70.0, "usable_pct": 60.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 120.0, "target_burn_pct_per_hr": 30.0,
                },
                {
                    "id": "p-over", "remaining_pct": 70.0, "usable_pct": 60.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 120.0, "target_burn_pct_per_hr": 30.0,
                },
                {
                    "id": "p-stall", "remaining_pct": 70.0, "usable_pct": 60.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 120.0, "target_burn_pct_per_hr": 30.0,
                },
                {
                    "id": "p-reset", "remaining_pct": 20.0, "usable_pct": 10.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 10.0, "target_burn_pct_per_hr": 60.0,
                },
                {
                    "id": "p-empty", "remaining_pct": 12.0, "usable_pct": 2.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 60.0, "target_burn_pct_per_hr": 2.0,
                },
                {"id": "p-blocked", "eligible": False, "remaining_pct": 100.0, "usable_pct": 90.0},
            ],
        }
        curr = {
            "generated_at": "2026-06-01T12:30:00Z",
            "pools": [
                {
                    "id": "p-track", "remaining_pct": 55.0, "usable_pct": 45.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 90.0,
                },
                {
                    "id": "p-under", "remaining_pct": 65.0, "usable_pct": 55.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 90.0,
                },
                {
                    "id": "p-over", "remaining_pct": 40.0, "usable_pct": 30.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 90.0,
                },
                {
                    "id": "p-stall", "remaining_pct": 70.0, "usable_pct": 60.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 90.0,
                },
                {
                    "id": "p-reset", "remaining_pct": 95.0, "usable_pct": 85.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 300.0,
                },
                {
                    "id": "p-empty", "remaining_pct": 10.0, "usable_pct": 0.0,
                    "reserve_pct": 10.0, "minutes_to_reset": 30.0,
                },
                {"id": "p-blocked", "eligible": False, "remaining_pct": 100.0, "usable_pct": 90.0},
            ],
        }
        pace = si.run_pace(prev, curr)
        actions = {p["id"]: p["action"] for p in pace["pools"]}
        self.assertEqual(actions["p-track"], "ON_TRACK")
        self.assertEqual(actions["p-under"], "UNDER_BURNING_RAMP_UP")
        self.assertEqual(actions["p-over"], "OVER_BURNING_THROTTLE")
        self.assertEqual(actions["p-stall"], "POOL_STALLED_REBALANCE")
        self.assertEqual(actions["p-reset"], "RESET_DETECTED")
        self.assertEqual(actions["p-empty"], "EXHAUSTED_OR_RESERVE")
        self.assertEqual(actions["p-blocked"], "UNAVAILABLE")
        self.assertTrue(pace["wake_monitor_session"])
        self.assertEqual(pace["recommended_next_check_min"], 30)
        self.assertIn("60m", pace["cache_note"])

        # 50m elapsed triggers cache keepalive even when ON_TRACK
        prev_ok = {"generated_at": "2026-06-01T12:00:00Z", "pools": [prev["pools"][0]]}
        curr_ok = {
            "generated_at": "2026-06-01T12:50:00Z",
            "pools": [{
                "id": "p-track", "remaining_pct": 45.0, "usable_pct": 35.0,
                "reserve_pct": 10.0, "minutes_to_reset": 70.0,
            }],
        }
        pk = si.run_pace(prev_ok, curr_ok)
        self.assertEqual(pk["overall_action"], "ON_TRACK")
        self.assertTrue(pk["cache_keepalive_due"])
        self.assertTrue(pk["wake_monitor_session"])

    def test_report_saved_from_expiry_and_idempotent_ledger(self) -> None:
        before = {
            "pools": [
                {
                    "id": "exp-pool", "remaining_pct": 70.0, "is_expiring": True,
                    "minutes_to_reset": 90.0, "token_capacity_k": 2000.0,
                },
                {
                    "id": "reset-pool", "remaining_pct": 15.0, "is_expiring": True,
                    "minutes_to_reset": 10.0, "token_capacity_k": 2000.0,
                },
            ]
        }
        after = {
            "pools": [
                {"id": "exp-pool", "remaining_pct": 30.0},
                {"id": "reset-pool", "remaining_pct": 95.0},
            ]
        }
        outcomes = [
            {
                "id": "t1", "status": "completed", "category": "research_or_audit", "model": "gpt-5",
                "actual_min": 10.0, "pred_p50_min": 8.0, "pred_p90_min": 15.0, "ev": 8.0,
                "tokens_k": 100, "ended_at": "2026-06-01T13:00:00Z",
            },
            {
                "id": "t2", "status": "completed", "category": "research_or_audit", "model": "claude-sonnet",
                "actual_min": 18.0, "pred_p50_min": 8.0, "pred_p90_min": 15.0, "ev": 6.0,
                "tokens_k": 120, "ended_at": "2026-06-01T13:10:00Z",
            },
            {
                "id": "t3", "status": "completed", "category": "micro_qa", "model": "gemini-flash",
                "actual_min": 2.0, "pred_p50_min": 2.0, "pred_p90_min": 5.0, "ev": 3.0,
                "tokens_k": 30, "ended_at": "2026-06-01T13:15:00Z",
            },
            {
                "id": "t4", "status": "timeout", "category": "code_fix_and_test", "model": "codex",
                "actual_min": 30.0, "ev": 4.0, "tokens_k": 100, "ended_at": "2026-06-01T13:20:00Z",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            ledger = pathlib.Path(td) / "ledger.jsonl"
            rep1 = si.run_report(outcomes, before_census=before, after_census=after, append_ledger_path=str(ledger))
            self.assertEqual(rep1["saved_from_expiry"]["expiring_pct_saved"], 40.0)
            self.assertEqual(rep1["saved_from_expiry"]["estimated_saved_tokens_k"], 800.0)
            self.assertEqual(rep1["saved_from_expiry"]["reset_detected_pools"], ["reset-pool"])
            self.assertEqual(rep1["outcomes_summary"]["completed"], 3)
            self.assertEqual(rep1["outcomes_summary"]["timeout"], 1)
            self.assertEqual(rep1["outcomes_summary"]["waste_rate_pct"], 25.0)
            self.assertEqual(rep1["calibration"]["p90_overrun_count"], 1)
            self.assertEqual(rep1["calibration"]["verdict"], "underestimated_p90")
            self.assertEqual(rep1["ledger_update"]["appended"], 3)

            # Re-running same outcomes deduplicates cleanly and feeds straight into profile
            rep2 = si.run_report(outcomes, append_ledger_path=str(ledger))
            self.assertEqual(rep2["ledger_update"]["appended"], 0)
            self.assertEqual(rep2["ledger_update"]["skipped_duplicates"], 3)

            ledger_text = ledger.read_text(encoding="utf-8")
            self.assertNotIn('"t1"', ledger_text)
            prof = si.run_profile(sources=[], custom_jsonl=[str(ledger)])
            self.assertEqual(prof["sample_count"], 3)


    def test_windows_compat_missing_loadavg_and_py_remote_cli(self) -> None:
        from swarm_it_lib import probes_2d as p2d

        with mock.patch.object(os, "getloadavg", None, create=True):
            self.assertEqual(p2d.safe_getloadavg(), (0.0, 0.0, 0.0))
            cap = si.probe_machine_capacity()
            doc = p2d.run_doctor()
        self.assertEqual(cap["schema_version"], "swarm-it.capacity.v1")
        self.assertEqual(doc["schema_version"], "swarm-it.doctor.v1")

        with tempfile.TemporaryDirectory() as td:
            stub = pathlib.Path(td) / "remote_stub.py"
            stub.write_text("import json; print(json.dumps({'machines': []}))\n", encoding="utf-8")
            # Intentionally non-executable to confirm .py runs via sys.executable -B
            os.chmod(stub, 0o644)
            pools, warns = si.probe_remote_queue_quota(str(stub))
            self.assertEqual(pools, [])
            self.assertEqual(warns, [])


class TestCLISmoke(unittest.TestCase):
    def test_help_lists_all_eight_subcommands(self) -> None:
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run(
            [sys.executable, "-B", str(SCRIPT_DIR / "swarm_it.py"), "--help"],
            capture_output=True, text=True, env=env, check=True,
        )
        for cmd in ("capacity", "quickstart", "census", "profile", "plan", "suggest-fillers", "pace", "report"):
            self.assertIn(cmd, r.stdout)

    def test_skill_docs_use_portable_script_paths_and_safe_mkdir(self) -> None:
        import re

        skill_dir = SCRIPT_DIR.parent
        repo_root = skill_dir.parents[1]
        doc_paths = [skill_dir / "SKILL.md", *sorted((skill_dir / "references").glob("*.md"))]
        link_rx = re.compile(r"\]\((\.\.?/(?:scripts|references)/[^)#]+)\)")
        for doc in doc_paths:
            text = doc.read_text(encoding="utf-8")
            self.assertNotIn("skills/swarm-it/scripts/swarm_it.py", text, f"Clone-relative path in {doc}")
            for rel in link_rx.findall(text):
                self.assertTrue((doc.parent / rel).resolve().is_file(), f"Broken link {rel} in {doc}")
        for readme_name in ("README.md", "README.zh-CN.md"):
            for idx, line in enumerate((repo_root / readme_name).read_text(encoding="utf-8").splitlines(), 1):
                if "cp -R" in line and "skills/" in line:
                    self.assertIn("mkdir -p", line, f"{readme_name}:{idx} missing mkdir -p before cp -R")
                    self.assertLess(line.index("mkdir -p"), line.index("cp -R"), f"{readme_name}:{idx} bad order")

    def test_conflict_release_edges_router_hotspot_and_md_notes(self) -> None:
        tasks = [
            {
                "id": "t1", "tier": "T3", "ev": 7.0, "p50_min": 2.0, "p90_min": 4.0,
                "write_scope": ["src/app/router.py"], "gates_mounted": True,
            },
            {
                "id": "t2", "tier": "T3", "ev": 7.0, "p50_min": 2.0, "p90_min": 4.0,
                "write_scope": ["src/app/router.py"], "gates_mounted": True,
            },
            {
                "id": "t3", "tier": "T3", "ev": 6.0, "p50_min": 3.0, "p90_min": 6.0,
                "write_scope": ["src/app/router_utils.py"], "gates_mounted": True,
            },
        ]
        plan = si.run_plan(tasks, mode="speed", endless_quota=True)
        by_id = {r["id"]: r for r in plan["execution_plan"]}
        self.assertEqual(by_id["t1"]["serialized_after"], [])
        self.assertEqual(by_id["t2"]["serialized_after"], ["t1"])
        self.assertEqual(by_id["t3"]["serialized_after"], [])
        self.assertEqual(plan["summary"]["conflict_serialized_tasks"], 1)
        # Conflict chain t1 (4m) -> t2 (4m) = 8m exceeds longest standalone task t3 (6m)
        self.assertEqual(plan["estimated_critical_path_p90_min"], 8.0)
        # router.py is detected as a hotspot; router_utils.py is not (non-hotspot merges first)
        self.assertEqual(len(plan["shared_hotspot_warnings"]), 1)
        self.assertEqual(plan["shared_hotspot_warnings"][0]["tasks"], ["t1", "t2"])
        self.assertEqual(plan["merge_order"], ["t3", "t1", "t2"])
        md = si.render_plan_md(plan)
        self.assertIn("## Conflict & Hotspot Notes", md)
        self.assertIn("`t2` waits on: `t1`", md)
        self.assertIn("Hotspot `router`: `t1`, `t2` -> `serialize_merge`", md)


if __name__ == "__main__":
    unittest.main()
