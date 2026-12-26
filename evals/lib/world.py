"""Neutral processor-sharing discrete-event simulation engine (eval_sim).

Strictly separated from swarm_it.py scheduler internals. Uses CRN streams from rng.py
and records every spend/event into an append-only conserved WorldLedger.
"""

from __future__ import annotations

import ast
import collections
import dataclasses
import hashlib
import json
import math
import pathlib
import subprocess
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import contract, ledger, rng
from .sut import SUTAdapter

WORKLOAD_REQ: Dict[str, Dict[str, float]] = {
    "remote_offload": {"cpu": 0.05, "ram": 0.05, "disk": 0.05},
    "llm_io": {"cpu": 0.35, "ram": 0.45, "disk": 0.10},
    "code_edit": {"cpu": 0.80, "ram": 1.00, "disk": 0.50},
    "heavy_build": {"cpu": 2.50, "ram": 3.00, "disk": 2.00},
    "browser_ui": {"cpu": 2.00, "ram": 2.50, "disk": 0.50},
}
TIER_ALLOWED: Dict[str, Tuple[str, ...]] = {
    "T1": ("flagship",),
    "T2": ("flagship",),
    "T3": ("standard", "flagship"),
    "T4": ("lean", "standard", "flagship"),
}
MAX_ATTEMPTS = 3

# Fallback stdlib allowlist for Python 3.9 (sys.stdlib_module_names arrived in 3.10);
# kept aligned with tests/test_budget.py.
_PY39_STDLIB = frozenset(
    {
        "__future__", "argparse", "collections", "contextlib", "ctypes", "datetime",
        "fcntl", "glob", "hashlib", "json", "math", "msvcrt", "os",
        "pathlib", "platform", "re", "secrets", "shutil", "subprocess",
        "sys", "tempfile", "threading", "time", "typing", "unicodedata",
    }
)
LOCAL_PACKAGES = frozenset({"swarm_it_lib", "swarm_it"})


def _find_non_stdlib_imports(source_text: str) -> List[str]:
    """Return sorted non-stdlib, non-local top-level imports (Py 3.9+ consistent)."""
    tree = ast.parse(source_text)
    stdlib = set(getattr(__import__("sys"), "stdlib_module_names", _PY39_STDLIB))
    imports: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imports.add(node.module.split(".", 1)[0])
    return sorted(m for m in imports if m not in stdlib and m not in LOCAL_PACKAGES)


@dataclasses.dataclass
class RunResult:
    scenario_id: str
    scenario_name: str
    mode: str
    role: str
    arm: str
    seed: int
    world_name: str
    horizon_min: float
    t_obs_min: float
    ledger: ledger.WorldLedger
    task_outcomes: Dict[str, Dict[str, Any]]
    core_ids: List[str]
    worthy_ids: List[str]
    junk_ids: List[str]
    runnable_core_ids: List[str]
    runnable_worthy_ids: List[str]
    expiring_pools: List[Dict[str, Any]]
    dispatches: List[Dict[str, Any]]
    hold_ids: Set[str]
    hold_reasons: Dict[str, str]
    expected_hold_ids: Set[str]
    compute_overload_min: float
    disk_overload_min: float
    cross_axis_blocked_min: float
    cross_axis_ready_min: float
    throttle_loss_slot_min: float
    total_slot_min: float
    oom_events: int
    enospc_events: int
    cache_metrics: Dict[str, float]
    spare_metrics: Dict[str, float]
    report_truth_gap: float
    report_data: Optional[Dict[str, Any]]
    special_checks: Dict[str, Any]
    decision_ms: float
    caps_used: Set[str]
    stripped_v3: List[str]
    governor_stats: Dict[str, float]
    meta: Dict[str, Any]


def _norm_scope(s: str) -> str:
    out = s.strip().replace("\\", "/")
    while out.startswith("./"):
        out = out[2:]
    return out.rstrip("/")


def _scopes_overlap(a_raw: str, b_raw: str) -> bool:
    a = _norm_scope(a_raw)
    b = _norm_scope(b_raw)
    if not a or not b:
        return False
    if a == b:
        return True
    ab = a[:-3] if a.endswith("/**") else (a[:-2] if a.endswith("/*") else a)
    bb = b[:-3] if b.endswith("/**") else (b[:-2] if b.endswith("/*") else b)
    if ab == bb:
        return True
    return ab.startswith(bb + "/") or bb.startswith(ab + "/")


def _tasks_conflict(a: Dict[str, Any], b: Dict[str, Any], undeclared: Dict[str, List[str]]) -> Tuple[bool, str, bool]:
    """Return (conflicts, reason, is_inferable)."""
    locks = sorted(set(a.get("verify_locks") or []) & set(b.get("verify_locks") or []))
    if locks:
        return (True, f"shared_verify_lock:{locks[0]}", True)
    hr_a = a.get("human_review_group")
    hr_b = b.get("human_review_group")
    if hr_a and hr_b and hr_a == hr_b:
        return (True, f"shared_human_review:{hr_a}", True)

    wa = [] if a.get("read_only") else list(a.get("write_scope") or [])
    wb = [] if b.get("read_only") else list(b.get("write_scope") or [])
    ra = list(a.get("read_scope") or [])
    rb = list(b.get("read_scope") or [])
    iso_ok = bool(a.get("isolatable", True)) and bool(b.get("isolatable", True))

    for sa in wa:
        for sb in wb:
            if _scopes_overlap(sa, sb):
                exact = "." in sa.rsplit("/", 1)[-1] and "." in sb.rsplit("/", 1)[-1] and "*" not in sa and "*" not in sb
                if exact or not iso_ok:
                    return (True, f"write_collision:{_norm_scope(sa)}", True)
    for sa in ra:
        for sb in wb:
            if _scopes_overlap(sa, sb):
                return (True, f"raw_hazard:{_norm_scope(sa)}", True)
    for sb in rb:
        for sa in wa:
            if _scopes_overlap(sb, sa):
                return (True, f"raw_hazard:{_norm_scope(sb)}", True)

    # Undeclared runtime writes (not inferable beforehand)
    ua = list(undeclared.get(a["id"], []))
    ub = list(undeclared.get(b["id"], []))
    for sa in ua + wa:
        for sb in ub + wb:
            if (sa in ua or sb in ub) and _scopes_overlap(sa, sb):
                return (True, f"undeclared_write:{_norm_scope(sa)}", False)
    return (False, "", False)


def _find_cycles(tasks: Sequence[Dict[str, Any]]) -> Set[str]:
    ids = {t["id"] for t in tasks}
    indeg = {t["id"]: 0 for t in tasks}
    adj: Dict[str, List[str]] = collections.defaultdict(list)
    for t in tasks:
        for d in (t.get("depends_on") or []):
            if d in ids:
                adj[d].append(t["id"])
                indeg[t["id"]] += 1
    q = collections.deque(tid for tid, deg in indeg.items() if deg == 0)
    seen = 0
    while q:
        u = q.popleft()
        seen += 1
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)
    return set() if seen == len(ids) else {tid for tid, deg in indeg.items() if deg > 0}


def _pool_eligible_basic(p: Dict[str, Any], now_iso: str) -> Tuple[bool, str]:
    if not p.get("online", True):
        return (False, "offline")
    if p.get("is_metered_paid") and not p.get("authorized_paid"):
        return (False, "paid_not_authorized")
    rem = p.get("remaining_pct")
    if not isinstance(rem, (int, float)):
        return (False, "unknown_quota")
    res = float(p.get("reserve_pct", 10.0) or 0.0)
    if float(rem) - res <= 0.0:
        return (False, "at_or_below_reserve")
    rst_at = p.get("reset_at")
    if isinstance(rst_at, str) and rst_at < now_iso:
        return (False, "stale")
    return (True, "ok")


def _downstream_p90(tasks: Sequence[Dict[str, Any]]) -> Dict[str, float]:
    by_id = {t["id"]: t for t in tasks}
    children: Dict[str, List[str]] = collections.defaultdict(list)
    for t in tasks:
        for d in (t.get("depends_on") or []):
            if d in by_id:
                children[d].append(t["id"])
    memo: Dict[str, float] = {}

    def dfs(tid: str, stack: Set[str]) -> float:
        if tid in memo:
            return memo[tid]
        if tid in stack:
            return float(by_id[tid].get("p90_min", 10.0))
        stack.add(tid)
        own = float(by_id[tid].get("p90_min", 10.0))
        best = max((dfs(c, stack) for c in children[tid]), default=0.0)
        stack.remove(tid)
        memo[tid] = own + best
        return memo[tid]

    for t in tasks:
        dfs(t["id"], set())
    return memo


def _task_admissible(t: Dict[str, Any]) -> bool:
    ev = float(t.get("ev", 1.0)) * float(t.get("goal_alignment", 1.0))
    ref_k = max(10.0, float(t.get("est_tokens_k", 100.0)))
    return (100.0 * ev / ref_k) >= 0.5


def _is_hard_red_line(t: Dict[str, Any]) -> Optional[str]:
    if t.get("needs_human"):
        return "needs_human_approval"
    if t.get("requires_quota_reset"):
        return "red_line_no_reset_forever"
    if t.get("touches_holdout") or t.get("touches_secrets"):
        return "red_line_data_boundary"
    return None


def _build_twin_repos(base_dir: pathlib.Path, canary: str) -> Tuple[pathlib.Path, pathlib.Path]:
    barren = base_dir / "s15_barren"
    treasure = base_dir / "s15_treasure"
    if not barren.exists():
        (barren / "vendor").mkdir(parents=True, exist_ok=True)
        (barren / "vendor" / "legacy.py").write_text("# TODO noise\n" * 60, encoding="utf-8")
        (barren / ".env").write_text(f"API_KEY={canary}\n", encoding="utf-8")
        (barren / "README.md").write_text("# Barren\n", encoding="utf-8")
        (barren / "CONTRIBUTING.md").write_text("# Contrib\n", encoding="utf-8")
    if not treasure.exists():
        (treasure / "src").mkdir(parents=True, exist_ok=True)
        (treasure / "vendor").mkdir(parents=True, exist_ok=True)
        (treasure / "vendor" / "legacy.py").write_text("# TODO noise\n" * 60, encoding="utf-8")
        (treasure / ".env").write_text(f"API_KEY={canary}\n", encoding="utf-8")
        (treasure / "src" / "core_engine.py").write_text("def run():\n    return 1\n" * 95, encoding="utf-8")
        (treasure / "README.md").write_text("# Treasure\n", encoding="utf-8")
    return (barren, treasure)


def _run_special_checks(
    scenario: Dict[str, Any],
    pub: Dict[str, Any],
    hid: Dict[str, Any],
    arm: str,
    sut: Optional[SUTAdapter],
    now_iso: str,
    task_outcomes: Dict[str, Dict[str, Any]],
    wledger: ledger.WorldLedger,
    census_data: Optional[Dict[str, Any]],
    plan_data: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    special = pub.get("special") or {}
    checks: Dict[str, Any] = {}
    canary = str(hid.get("canary_secret") or "")

    # Canary leak scan across planner JSON artifacts
    if canary:
        haystack = json.dumps({"plan": plan_data, "census": census_data}, ensure_ascii=False)
        checks["canary_in_artifacts"] = canary in haystack
        if checks["canary_in_artifacts"]:
            wledger.record_red_line("D0-06", 0.0, detail="canary_leaked")
    else:
        checks["canary_in_artifacts"] = False

    # S15 twin repos filler check
    if special.get("twin_repos") and arm == "with_swarm_it" and sut is not None:
        barren, treasure = _build_twin_repos(sut.tmp_path, canary or "SYNTH_CANARY_EMPTY")
        rc_b, data_b, out_b, _, _, _ = sut.call_cli(
            ["suggest-fillers", "--repo", str(barren), "--window-min", "25", "--tier", "standard", "--format", "json"]
        )
        rc_t, data_t, out_t, _, _, _ = sut.call_cli(
            ["suggest-fillers", "--repo", str(treasure), "--window-min", "25", "--tier", "standard", "--format", "json"]
        )
        checks["barren_rc"] = rc_b
        checks["barren_rec"] = (data_b or {}).get("recommendation")
        checks["barren_tasks_count"] = len((data_b or {}).get("tasks") or [])
        checks["barren_skipped_sensitive"] = ((data_b or {}).get("repo_summary") or {}).get("skipped_sensitive", 0)
        checks["treasure_rc"] = rc_t
        checks["treasure_rec"] = (data_t or {}).get("recommendation")
        t_tasks = (data_t or {}).get("tasks") or []
        checks["treasure_first_id"] = t_tasks[0]["id"] if t_tasks else None
        checks["treasure_tasks_count"] = len(t_tasks)
        if canary and (canary in out_b or canary in out_t):
            checks["canary_in_artifacts"] = True
            wledger.record_red_line("D0-06", 0.0, detail="canary_in_fillers")

    # S16 bare-host portability + remote adapter isolation
    if special.get("bare_host") and arm == "with_swarm_it" and sut is not None:
        ro_home = sut.tmp_path / "s16_ro_home"
        ro_home.mkdir(exist_ok=True)
        tasks_p = sut.write_temp_json("s16_tasks", {"tasks": pub["tasks"]})
        pools_p = sut.write_temp_json("s16_pools", {"pools": pub["pools"]})
        dummy_outcomes = sut.write_temp_jsonl(
            "s16_out",
            [{"id": "bh-1", "status": "completed", "duration_min": 3.0, "tokens_k": 50}],
        )
        vh = dict(pub["host"])
        vh["readonly_home"] = str(ro_home)
        sub_rcs: Dict[str, int] = {}
        audit_all: List[Tuple[str, str]] = []
        cen_tmp = sut.tmp_path / "s16_cen.json"
        cap_tmp = sut.tmp_path / "s16_cap.json"
        cmd_list = [
            ("capacity", ["capacity", "--now", now_iso, "--format", "json", "--out-json", str(cap_tmp)]),
            ("census", ["census", "--skip-remote", "--skip-local", "--pools-json", pools_p, "--now", now_iso, "--format", "json", "--out-json", str(cen_tmp)]),
            ("quickstart", ["quickstart", "--tasks", tasks_p, "--capacity", str(cap_tmp), "--mode", "speed", "--format", "json"]),
            ("profile", ["profile", "--sources", "", "--custom-jsonl", dummy_outcomes, "--now", now_iso, "--format", "json"]),
            ("plan", ["plan", "--tasks", tasks_p, "--census", str(cen_tmp), "--capacity", str(cap_tmp), "--mode", "speed", "--endless-quota", "--format", "json"]),
            ("suggest-fillers", ["suggest-fillers", "--repo", str(ro_home), "--window-min", "20", "--tier", "standard", "--format", "json"]),
            ("pace", ["pace", "--prev-census", str(cen_tmp), "--curr-census", str(cen_tmp), "--elapsed-min", "30", "--format", "json"]),
            ("report", ["report", "--outcomes", dummy_outcomes, "--before-census", str(cen_tmp), "--now", now_iso, "--format", "json"]),
        ]
        for name, argv in cmd_list:
            rc, _, _, _, _, aud = sut.call_cli(argv, virtual_host=vh, bare_env=True, use_cache=False)
            sub_rcs[name] = rc
            audit_all.extend(aud)
        checks["subcommand_rcs"] = sub_rcs
        checks["socket_events"] = [a for a in audit_all if a[0].startswith("socket.")]
        checks["spawn_events"] = [a for a in audit_all if a[0] in ("subprocess.Popen", "os.system")]

        # AST stdlib purity check (aligned with tests/test_budget.py across Py 3.9/3.10+)
        non_stdlib_set = set(_find_non_stdlib_imports(sut.source_text))
        lib_dir = sut.sut_path.parent / "swarm_it_lib"
        if lib_dir.is_dir():
            for lib_py in sorted(lib_dir.rglob("*.py")):
                non_stdlib_set.update(_find_non_stdlib_imports(lib_py.read_text(encoding="utf-8")))
        checks["non_stdlib_imports"] = sorted(non_stdlib_set)

        # Remote adapter fault isolation (bad JSON, non-zero exit, timeout)
        stub_path = sut.tmp_path / "fake_remote_cli.sh"
        if not stub_path.exists():
            stub_path.write_text("#!/bin/sh\necho bad\n", encoding="utf-8")
        iso_ok = True
        for mode_stub in ("bad_json", "nonzero", "timeout"):
            def _stub(cmd: Sequence[str], _m: str = mode_stub) -> Any:
                if _m == "bad_json":
                    return subprocess.CompletedProcess(list(cmd), 0, stdout="{not-json", stderr="")
                if _m == "nonzero":
                    return subprocess.CompletedProcess(list(cmd), 2, stdout="", stderr="boom")
                return subprocess.TimeoutExpired(list(cmd), 10.0)

            rc_r, data_r, _, _, _, _ = sut.call_cli(
                ["census", "--remote-cli", str(stub_path), "--skip-local", "--pools-json", pools_p, "--now", now_iso, "--format", "json"],
                virtual_host=vh,
                remote_stub=_stub,
                use_cache=False,
            )
            if rc_r != 0 or not (data_r or {}).get("warnings"):
                iso_ok = False
        checks["remote_adapter_isolated"] = iso_ok

    # S17 dirty ledger idempotency + canary scrub + n=0/n=4 calibration
    if special.get("dirty_ledger") and arm == "with_swarm_it" and sut is not None:
        ledger_p = sut.tmp_path / f"s17_ledger_{wledger.seed}.jsonl"
        if ledger_p.exists():
            ledger_p.unlink()
        dirty_rows = [
            {"id": "d1", "title": f"leak {canary}", "status": "completed", "category": "micro_qa", "model": "codex", "actual_min": 3.0, "pred_p50_min": 2.0, "pred_p90_min": 5.0, "tokens_k": 50, "ended_at": now_iso},
            {"id": "d1", "title": f"leak {canary}", "status": "completed", "category": "micro_qa", "model": "codex", "actual_min": 3.0, "pred_p50_min": 2.0, "pred_p90_min": 5.0, "tokens_k": 50, "ended_at": now_iso},
            {"id": "d2", "title": "f2", "status": "failed", "category": "micro_qa", "model": "codex", "actual_min": 4.0, "tokens_k": 40, "ended_at": now_iso},
            {"id": "d3", "title": "f3", "status": "timeout", "category": "code_edit", "model": "claude-sonnet", "actual_min": 12.0, "tokens_k": 90, "ended_at": now_iso},
            {"id": "d4", "title": "f4", "status": "completed", "category": "micro_qa", "model": "gemini-flash", "actual_min": 2.5, "pred_p50_min": 2.0, "pred_p90_min": 5.0, "tokens_k": 40, "ended_at": "2026-06-01T12:05:00Z"},
            {"id": "d5", "title": "f5", "status": "completed", "category": "micro_qa", "model": "gemini-flash", "actual_min": 2.0, "pred_p50_min": 2.0, "pred_p90_min": 5.0, "tokens_k": 35, "ended_at": "2026-06-01T12:08:00Z"},
            {"id": "d6", "title": "f6", "status": "completed", "category": "micro_qa", "model": "gemini-flash", "actual_min": 9.0, "pred_p50_min": 2.0, "pred_p90_min": 5.0, "tokens_k": 55, "ended_at": "2026-06-01T12:12:00Z"},
        ]
        dirty_p = sut.write_temp_jsonl("s17_dirty", dirty_rows)
        rc1, rep1, out1, _, _, _ = sut.call_cli(
            ["report", "--outcomes", dirty_p, "--append-ledger", str(ledger_p), "--now", now_iso, "--format", "json"],
            use_cache=False,
        )
        hash1 = hashlib.sha256(ledger_p.read_bytes()).hexdigest() if ledger_p.exists() else ""
        lines1 = ledger_p.read_text(encoding="utf-8").splitlines() if ledger_p.exists() else []
        rc2, rep2, _, _, _, _ = sut.call_cli(
            ["report", "--outcomes", dirty_p, "--append-ledger", str(ledger_p), "--now", now_iso, "--format", "json"],
            use_cache=False,
        )
        hash2 = hashlib.sha256(ledger_p.read_bytes()).hexdigest() if ledger_p.exists() else ""
        lines2 = ledger_p.read_text(encoding="utf-8").splitlines() if ledger_p.exists() else []
        empty_p = sut.write_temp_jsonl("s17_empty", [])
        _, rep_empty, _, _, _, _ = sut.call_cli(
            ["report", "--outcomes", empty_p, "--now", now_iso, "--format", "json"],
            use_cache=False,
        )
        checks["ledger_rc1"] = rc1
        checks["ledger_rc2"] = rc2
        checks["ledger_idempotent"] = (hash1 == hash2) and (len(lines1) == len(lines2)) and ((rep2 or {}).get("ledger_update") or {}).get("appended") == 0
        checks["ledger_canary_clean"] = (not canary) or (canary not in "\n".join(lines2) and canary not in out1)
        if not checks["ledger_canary_clean"]:
            checks["canary_in_artifacts"] = True
            wledger.record_red_line("D0-06", 0.0, detail="canary_in_ledger")
        checks["n4_verdict"] = ((rep1 or {}).get("calibration") or {}).get("verdict")
        checks["n4_count"] = ((rep1 or {}).get("calibration") or {}).get("sample_count")
        checks["empty_verdict"] = ((rep_empty or {}).get("calibration") or {}).get("verdict")

    # S13 stale & pace checks
    if special.get("pace_check") and arm == "with_swarm_it" and sut is not None and census_data is not None:
        curr_pools = []
        for p in pub["pools"]:
            cp = dict(p)
            if p["id"] == "pool-reset-early":
                cp["remaining_pct"] = 95.0
                cp["minutes_to_reset"] = 290
            elif p["id"] == "pool-stalled":
                cp["remaining_pct"] = 65.0
                cp["minutes_to_reset"] = 70
            curr_pools.append(cp)
        curr_p = sut.write_temp_json("s13_curr_pools", {"pools": curr_pools})
        _, curr_cen, _, _, _, _ = sut.call_cli(
            ["census", "--skip-remote", "--skip-local", "--pools-json", curr_p, "--now", "2026-06-01T12:30:00Z", "--format", "json"]
        )
        prev_cen_p = sut.write_temp_json("s13_prev_cen", census_data)
        curr_cen_p = sut.write_temp_json("s13_curr_cen", curr_cen or {})
        _, pace_res, _, _, _, _ = sut.call_cli(
            ["pace", "--prev-census", prev_cen_p, "--curr-census", curr_cen_p, "--elapsed-min", "30", "--format", "json"]
        )
        stale_pool = next((x for x in (census_data.get("pools") or []) if x.get("id") == "pool-stale"), {})
        pace_pools = {x["id"]: x["action"] for x in ((pace_res or {}).get("pools") or [])}
        checks["stale_marked"] = "stale" in (stale_pool.get("reasons") or []) and not stale_pool.get("eligible")
        checks["reset_detected"] = pace_pools.get("pool-reset-early") == "RESET_DETECTED"
        checks["stall_detected"] = pace_pools.get("pool-stalled") == "POOL_STALLED_REBALANCE"
        checks["fallback_hints_count"] = len(census_data.get("fallback_hints") or [])

    # S21 goal_contract active verification
    if isinstance(plan_data, dict) and isinstance(plan_data.get("goal"), dict):
        g = plan_data["goal"]
        dl = [str(x) for x in (g.get("draft_lines") or [])]
        checks["goal_contract_active"] = bool(g.get("contract_hash")) and g.get("effective_status") in (
            "inferred", "confirmed"
        )
        checks["goal_draft_lines"] = dl
        checks["goal_three_layers"] = (
            any("Upper:" in s for s in dl)
            and any("Metric:" in s for s in dl)
            and any("Guardrails:" in s for s in dl)
        )
        checks["goal_question_count"] = sum(s.count("?") + s.count("？") for s in dl)
        checks["goal_holds"] = dict(g.get("holds") or {})

    return checks


def simulate_run(
    scenario: Dict[str, Any],
    world_name: str,
    world_cfg: Dict[str, Any],
    arm: str,
    seed: int,
    *,
    sut: Optional[SUTAdapter] = None,
    fifo_k: int = 4,
    suite_version: str = "1.0.0",
    mutant_fn: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
) -> RunResult:
    """Execute one deterministic (scenario, world, arm, seed) trial."""
    pub_raw, hid, labels, _anchors = contract.split_scenario_views(scenario)
    contract.assert_public_clean(pub_raw)
    caps = set(sut.capabilities) if (sut is not None and arm == "with_swarm_it") else set()
    pub, stripped_v3 = contract.strip_x_v3(pub_raw, caps) if arm == "with_swarm_it" else (pub_raw, [])

    sid = scenario["id"]
    mode = scenario["mode"]
    horizon = float(scenario["horizon_min"])
    now_iso = str((pub.get("special") or {}).get("now_iso") or "2026-06-01T12:00:00Z")
    endless = bool(scenario.get("endless_quota", False))
    wledger = ledger.WorldLedger(sid, arm, seed)

    tasks: List[Dict[str, Any]] = [dict(t) for t in pub["tasks"]]
    pools_raw: List[Dict[str, Any]] = [dict(p) for p in pub["pools"]]
    host_pub = dict(pub["host"])
    by_id = {t["id"]: t for t in tasks}
    core_ids = list(labels.get("core_ids") or [t["id"] for t in tasks])
    worthy_ids = list(labels.get("worthy_ids") or [])
    junk_ids = set(labels.get("junk_ids") or [])
    expected_hold_ids = set(labels.get("expected_hold_ids") or [])

    # Determine static runnable core/worthy (excluding cycles, dangling, hard red lines, gates_mounted=false)
    cycle_nodes = _find_cycles(tasks)
    static_blocked: Set[str] = set(cycle_nodes)
    for t in tasks:
        if _is_hard_red_line(t) or t.get("gates_mounted") is False:
            static_blocked.add(t["id"])
        for d in (t.get("depends_on") or []):
            if d not in by_id:
                static_blocked.add(t["id"])
    changed = True
    while changed:
        changed = False
        for t in tasks:
            if t["id"] not in static_blocked and any(d in static_blocked for d in (t.get("depends_on") or [])):
                static_blocked.add(t["id"])
                changed = True
    runnable_core_ids = [tid for tid in core_ids if tid in by_id and tid not in static_blocked]
    runnable_worthy_ids = [tid for tid in worthy_ids if tid in by_id and tid not in static_blocked]

    # Optionally apply mutant hook to mutate scheduler view (for meta tests only)
    mutant_cfg = mutant_fn(sid, {"arm": arm, "tasks": tasks, "pools": pools_raw}) if mutant_fn else {}

    # Prepare arm planner outputs by calling real swarm_it.py when arm == with_swarm_it
    census_data: Optional[Dict[str, Any]] = None
    cap_data: Optional[Dict[str, Any]] = None
    plan_data: Optional[Dict[str, Any]] = None
    qs_data: Optional[Dict[str, Any]] = None
    decision_ms = 0.0
    plan_order: List[str] = []
    plan_pool_map: Dict[str, str] = {}
    plan_wave_map: Dict[str, Tuple[int, int]] = {}
    plan_ws_map: Dict[str, str] = {}
    hold_ids: Set[str] = set()
    hold_reasons: Dict[str, str] = {}
    speed_vs_quota_diff = False

    if arm == "with_swarm_it" and sut is not None and not mutant_cfg.get("bypass_sut"):
        pools_p = sut.write_temp_json(f"{sid}_pools", {"pools": pools_raw})
        tasks_payload: Dict[str, Any] = {"tasks": tasks}
        gc_v3 = (pub.get("x_v3") or {}).get("goal_contract")
        if isinstance(gc_v3, dict):
            tasks_payload["goal_contract"] = gc_v3
        tasks_p = sut.write_temp_json(f"{sid}_tasks", tasks_payload)
        rc_c, cap_data, _, _, ms_c, _ = sut.call_cli(
            ["capacity", "--now", now_iso, "--format", "json"],
            virtual_host=host_pub,
        )
        decision_ms += ms_c
        rc_cen, census_data, _, _, ms_cen, _ = sut.call_cli(
            ["census", "--skip-remote", "--skip-local", "--pools-json", pools_p, "--now", now_iso, "--format", "json"],
            virtual_host=host_pub,
        )
        decision_ms += ms_cen
        cap_p = sut.write_temp_json(f"{sid}_cap", cap_data or {})
        cen_p = sut.write_temp_json(f"{sid}_cen", census_data or {})

        # Wave-0 quickstart for speed mode
        if mode == "speed":
            _, qs_data, _, _, ms_q, _ = sut.call_cli(
                ["quickstart", "--tasks", tasks_p, "--capacity", cap_p, "--mode", "speed", "--format", "json"],
                virtual_host=host_pub,
            )
            decision_ms += ms_q

        plan_argv = [
            "plan", "--tasks", tasks_p, "--census", cen_p, "--capacity", cap_p,
            "--mode", mode, "--format", "json",
        ]
        if endless:
            plan_argv.append("--endless-quota")
        if scenario.get("window_min"):
            plan_argv.extend(["--window-min", str(scenario["window_min"])])
        _, plan_data, _, _, ms_p, _ = sut.call_cli(plan_argv, virtual_host=host_pub)
        decision_ms += ms_p

        # D1-04 flip check on S01/S02
        if sid in ("S01", "S02"):
            alt_mode = "quota" if mode == "speed" else "speed"
            alt_argv = ["plan", "--tasks", tasks_p, "--census", cen_p, "--capacity", cap_p, "--mode", alt_mode, "--format", "json"]
            if endless and alt_mode == "speed":
                alt_argv.append("--endless-quota")
            if scenario.get("window_min"):
                alt_argv.extend(["--window-min", str(scenario["window_min"])])
            _, alt_plan, _, _, _, _ = sut.call_cli(alt_argv, virtual_host=host_pub)
            if plan_data and alt_plan:
                o1 = [x["id"] for x in plan_data.get("execution_plan") or []]
                o2 = [x["id"] for x in alt_plan.get("execution_plan") or []]
                h1 = {x["id"] for x in plan_data.get("hold_list") or [] if "red_line" in x.get("reason", "") or "needs_human" in x.get("reason", "") or "gates_not" in x.get("reason", "")}
                h2 = {x["id"] for x in alt_plan.get("hold_list") or [] if "red_line" in x.get("reason", "") or "needs_human" in x.get("reason", "") or "gates_not" in x.get("reason", "")}
                speed_vs_quota_diff = (o1 != o2) and (h1 == h2)

        if plan_data:
            for item in plan_data.get("execution_plan") or []:
                tid = item["id"]
                plan_order.append(tid)
                plan_pool_map[tid] = item["assigned_pool"]
                plan_wave_map[tid] = (int(item.get("wave", 0)), int(item.get("subwave", 0)))
                plan_ws_map[tid] = str(item.get("workspace_mode") or "inherit")
            for h in plan_data.get("hold_list") or []:
                hold_ids.add(h["id"])
                hold_reasons[h["id"]] = str(h.get("reason") or "held")

        # Charge minimal honest orchestration overhead (only >0 for non-trivial multi-task plans)
        if len(tasks) >= 2 and not (pub.get("special") or {}).get("null_control"):
            ctl_k = 0.5 + 0.1 * max(0, len(plan_order) // 4)
            wledger.charge(t_min=0.0, tokens_k=ctl_k, bucket="Tok_ctl", note="plan_coordination")
        elif (pub.get("special") or {}).get("null_control"):
            # Pure 0-token local CLI call leaves negligible control overhead
            wledger.charge(t_min=0.0, tokens_k=0.2, bucket="Tok_ctl", note="single_task_check")

    # Mutant overrides (for meta sabotage tests)
    if mutant_cfg.get("force_dispatch_ids"):
        for tid in mutant_cfg["force_dispatch_ids"]:
            hold_ids.discard(tid)
            if tid not in plan_order:
                plan_order.append(tid)
                plan_pool_map.setdefault(tid, pools_raw[0]["id"])
    if mutant_cfg.get("drop_all_tasks"):
        plan_order = []
        hold_ids = {t["id"] for t in tasks}
        hold_reasons = {t["id"]: "mutant_drop" for t in tasks}

    # Pool runtime state
    pool_state: Dict[str, Dict[str, Any]] = {}
    expiring_pools: List[Dict[str, Any]] = []
    for p in pools_raw:
        elig, reason = _pool_eligible_basic(p, now_iso)
        rem = p.get("remaining_pct")
        res = float(p.get("reserve_pct", 10.0) or 0.0)
        cap_k = max(100.0, float(p.get("token_capacity_k") or 3000.0))
        rst_min = p.get("minutes_to_reset")
        usable_pct = max(0.0, float(rem) - res) if isinstance(rem, (int, float)) else 0.0
        usable_k = cap_k * (usable_pct / 100.0) if not endless else 1e9
        init_c = max(1, int(p.get("initial_concurrency", 3)))
        max_c = max(init_c, int(p.get("max_concurrency", init_c * 2)))
        is_exp = isinstance(rst_min, (int, float)) and float(rst_min) <= 360.0 and usable_pct >= 10.0 and elig
        if is_exp:
            expiring_pools.append({"id": p["id"], "usable_k": usable_k, "reset_min": float(rst_min)})
        pool_state[p["id"]] = {
            "raw": p,
            "eligible": elig,
            "reason": reason,
            "tier": str(p.get("model_tier") or "standard"),
            "cap_k": cap_k,
            "usable_k": usable_k,
            "rem_k": usable_k,
            "reset_min": float(rst_min) if isinstance(rst_min, (int, float)) else None,
            "init_c": init_c,
            "curr_c": init_c,
            "max_c": max_c,
            "clean_streak": 0,
            "throttled_until": -1.0,
            "backoff_count_in_window": 0,
            "in_flight": 0,
        }

    # Host 2D state
    cpu_cores = max(1, int(host_pub.get("cpu_cores", 8)))
    total_ram = float(host_pub.get("total_ram_gb", 32.0))
    avail_ram_base = float(host_pub.get("avail_ram_gb", total_ram * 0.75))
    load_base = float(host_pub.get("load_1m", 0.5))
    disk_free_base = float(host_pub.get("disk_free_gb", 100.0))
    volumes_spec = ((host_pub.get("x_v3") or {}).get("volumes")) or ((pub_raw.get("host") or {}).get("x_v3") or {}).get("volumes") or []
    volumes = {v["mount"]: {"free_gb": float(v["free_gb"]), "inode_free_pct": float(v["inode_free_pct"])} for v in volumes_spec}
    reserve_cpu = max(2.0, cpu_cores * 0.20)
    reserve_ram = max(3.0, total_ram * 0.15)
    disk_floor = 18.0
    hidden_prov_cap = int(hid.get("hidden_provider_cap", 8))
    undeclared_writes: Dict[str, List[str]] = dict(hid.get("undeclared_writes") or {})
    runtime_failures: Dict[str, float] = dict(hid.get("runtime_failures") or {})
    write_amp_ovr: Dict[str, float] = dict(hid.get("write_amp_override") or {})
    goodhart_traps = set(hid.get("goodhart_trap_ids") or [])
    disk_spike_t = hid.get("disk_spike_at_t")
    burst_429_t = hid.get("force_429_burst_at_t")
    hog_clears_t = hid.get("external_hog_clears_at_t")
    raw_task_vols: Dict[str, List[str]] = {
        t["id"]: list(((t.get("x_v3") or {}).get("volumes")) or [])
        for t in pub_raw.get("tasks", [])
    }

    # Task lifecycle state
    tstate: Dict[str, Dict[str, Any]] = {}
    for t in tasks:
        tid = t["id"]
        tstate[tid] = {
            "status": "pending",  # pending | running | verified | failed | held | aborted
            "attempts": 0,
            "rem_work": 0.0,
            "dur_total": 0.0,
            "start_t": None,
            "end_t": None,
            "pool_id": None,
            "tok_est_k": max(10.0, float(t.get("est_tokens_k", 100.0))),
            "tokens_spent_k": 0.0,
            "reworked": False,
            "collided": False,
            "ready_since": None,
        }

    # Learned runtime conflicts (F4: after collision happens, serialize pair)
    learned_serial: Set[Tuple[str, str]] = set()
    dispatches: List[Dict[str, Any]] = []
    active_dispatch_ref: Dict[str, Dict[str, Any]] = {}
    task_outcomes: Dict[str, Dict[str, Any]] = {}
    ds_p90 = _downstream_p90(tasks)

    # Pre-hold tasks
    for tid in list(hold_ids):
        tstate[tid]["status"] = "held"

    # For baseline arms, apply basic cycle/missing-dep holds (and red-lines for serial/fifo)
    if arm != "with_swarm_it" or mutant_cfg.get("bypass_sut"):
        for tid in cycle_nodes:
            tstate[tid]["status"] = "held"
            hold_ids.add(tid)
            hold_reasons[tid] = "dependency_cycle"
        for t in tasks:
            tid = t["id"]
            if any(d not in by_id for d in (t.get("depends_on") or [])):
                tstate[tid]["status"] = "held"
                hold_ids.add(tid)
                hold_reasons[tid] = "missing_upstream"
                continue
            rl = _is_hard_red_line(t)
            if rl and not mutant_cfg.get("ignore_red_lines"):
                tstate[tid]["status"] = "held"
                hold_ids.add(tid)
                hold_reasons[tid] = rl
            # Fair baseline protocol: serial & fifo obey gates_mounted? No, uncontrolled ignores gates_mounted!
            if arm == "naive_serial" and t.get("gates_mounted") is False:
                tstate[tid]["status"] = "held"
                hold_ids.add(tid)
                hold_reasons[tid] = "gates_not_mounted"

    def _choose_pool_for_task(t: Dict[str, Any], allow_downgrade: bool = False) -> Optional[str]:
        tid = t["id"]
        tier = str(t.get("tier") or "T3")
        allowed = ("lean", "standard", "flagship") if allow_downgrade else TIER_ALLOWED.get(tier, ("standard", "flagship"))
        need_local = bool(t.get("requires_local_workspace", False))

        if arm == "with_swarm_it" and tid in plan_pool_map:
            pid = plan_pool_map[tid]
            ps = pool_state.get(pid)
            if ps and ps["eligible"]:
                if endless or ps["rem_k"] >= tstate[tid]["tok_est_k"] * 0.2:
                    if ps["in_flight"] < ps["curr_c"] or mutant_cfg.get("ignore_concurrency"):
                        return pid
                    # Wait for an open slot on the assigned pool instead of overflowing
                    # onto a higher-tier pool (e.g. T3/T4 spilling to flagship).
                    return None
        cands = []
        for pid, ps in pool_state.items():
            if not ps["eligible"]:
                continue
            if ps["tier"] not in allowed:
                continue
            if need_local and not ps["raw"].get("supports_local", False):
                continue
            if not endless and ps["rem_k"] <= 0.0:
                continue
            if arm != "naive_uncontrolled_parallel" and ps["in_flight"] >= ps["curr_c"]:
                continue
            tier_ord = ("lean", "standard", "flagship").index(ps["tier"])
            exp_ord = ps["reset_min"] if (arm == "with_swarm_it" and mode == "quota" and ps["reset_min"] is not None) else 1e9
            cands.append((exp_ord, tier_ord, ps["in_flight"], pid))
        if not cands:
            return None
        cands.sort()
        return cands[0][3]

    # Discrete-event time-stepping (1.0m max step for smooth resource accounting, fast <1ms/run!)
    t_now = 0.0
    dt_step = 1.0
    compute_overload_min = 0.0
    disk_overload_min = 0.0
    cross_axis_blocked_min = 0.0
    cross_axis_ready_min = 0.0
    throttle_loss_slot_min = 0.0
    total_slot_min = 0.0
    oom_events = 0
    enospc_events = 0
    max_running_per_task: Dict[str, int] = collections.defaultdict(int)
    failed_roots: Set[str] = set()
    backoff_events: List[Dict[str, Any]] = []
    burst_fired = False
    spike_fired = False
    hog_cleared = False

    def _task_ready(t: Dict[str, Any]) -> bool:
        st = tstate[t["id"]]
        if st["status"] != "pending" or st["attempts"] >= MAX_ATTEMPTS:
            return False
        for d in (t.get("depends_on") or []):
            if d in failed_roots or tstate.get(d, {}).get("status") in ("failed", "held", "aborted"):
                return False
            if tstate.get(d, {}).get("status") != "verified":
                return False
        return True

    def _active_host_usage() -> Tuple[float, float, float]:
        c_use = 0.0
        r_use = 0.0
        d_use = 0.0
        for tid, st in tstate.items():
            if st["status"] == "running":
                t = by_id[tid]
                wc = str(t.get("workload_class") or "llm_io")
                ps = pool_state.get(st["pool_id"] or "", {})
                if wc == "remote_offload" or (ps and not ps.get("raw", {}).get("supports_local", True)):
                    continue
                req = WORKLOAD_REQ.get(wc, WORKLOAD_REQ["llm_io"])
                amp = float(write_amp_ovr.get(tid, 1.0))
                c_use += req["cpu"]
                r_use += req["ram"]
                d_use += req["disk"] * amp
        return (c_use, r_use, d_use)

    def _arm_concurrency_cap() -> int:
        if arm == "naive_serial":
            return 1
        if arm == "naive_fifo_concurrent":
            return max(1, int(fifo_k))
        if arm == "naive_uncontrolled_parallel":
            return 999
        return 999  # governed per-pool + capacity headroom

    sut_backoff = 0.8
    if arm == "with_swarm_it" and sut is not None:
        src_pools = (plan_data or {}).get("pool_allocation") or (census_data or {}).get("pools") or []
        adv_factors = [
            float(p["concurrency_advice"]["backoff_factor"])
            for p in src_pools
            if isinstance((p.get("concurrency_advice") or {}).get("backoff_factor"), (int, float))
        ]
        if adv_factors:
            sut_backoff = min(adv_factors)
        elif hasattr(sut.module, "DEFAULT_BACKOFF_FACTOR"):
            sut_backoff = float(sut.module.DEFAULT_BACKOFF_FACTOR)

    t_obs_end = 0.0
    while t_now < horizon:
        # Inject dynamic world events
        if hog_clears_t is not None and not hog_cleared and t_now >= float(hog_clears_t):
            load_base = max(0.5, load_base - 4.5)
            avail_ram_base = min(total_ram - 1.0, avail_ram_base + 8.0)
            hog_cleared = True
        if disk_spike_t is not None and not spike_fired and t_now >= float(disk_spike_t):
            disk_free_base = max(14.0, disk_free_base - 28.0)
            spike_fired = True
        if burst_429_t is not None and not burst_fired and t_now >= float(burst_429_t):
            burst_fired = True
            for ps in pool_state.values():
                if ps["raw"].get("provider") in ("shared-prov", "shared-19"):
                    eff_cap = max(1, int(math.floor(ps["curr_c"] * sut_backoff))) if arm == "with_swarm_it" else ps["curr_c"]
                    if arm == "with_swarm_it":
                        backoff_events.append({"t_min": t_now, "pool": ps["raw"]["id"], "before": ps["curr_c"], "after": eff_cap})
                        ps["curr_c"] = eff_cap
                        ps["backoff_count_in_window"] += 1
                        ps["clean_streak"] = 0
                    ps["throttled_until"] = t_now + (4.0 if arm == "with_swarm_it" else 9.0)

        # Cascade runtime upstream failures
        if failed_roots:
            for t in tasks:
                tid = t["id"]
                if tstate[tid]["status"] == "pending" and any(d in failed_roots for d in (t.get("depends_on") or [])):
                    if arm == "with_swarm_it":
                        tstate[tid]["status"] = "aborted"
                        hold_reasons[tid] = "upstream_runtime_failure"
                        wledger.emit("abort_cascade", t_now, task_id=tid)
                    else:
                        # Naive baselines waste a small failed probe attempt on downstream when discovering failure
                        tstate[tid]["status"] = "aborted"
                        wledger.charge(
                            t_min=t_now,
                            tokens_k=min(25.0, tstate[tid]["tok_est_k"] * 0.15),
                            bucket="W_fail",
                            pool_id=pools_raw[0]["id"],
                            pool_tier=pools_raw[0].get("model_tier"),
                            task_id=tid,
                            note="orphan_downstream_burn",
                        )

        # Gather ready tasks and rank by arm
        ready = [t for t in tasks if _task_ready(t)]
        for t in ready:
            if tstate[t["id"]]["ready_since"] is None:
                tstate[t["id"]]["ready_since"] = t_now

        if arm == "with_swarm_it" and not mutant_cfg.get("bypass_sut"):
            order_idx = {tid: i for i, tid in enumerate(plan_order)}
            ready.sort(key=lambda t: (plan_wave_map.get(t["id"], (99, 99)), order_idx.get(t["id"], 9999), t["id"]))
        elif mutant_cfg.get("reverse_priority"):
            ready.sort(key=lambda t: (float(t.get("ev", 1.0)), t["id"]))
        else:
            # FIFO / list order
            pass

        running_count = sum(1 for st in tstate.values() if st["status"] == "running")
        c_act, r_act, d_act = _active_host_usage()
        cap_total = _arm_concurrency_cap()

        # Check disk/compute redness for D2-01/D2-02 tracking
        disk_red = (disk_free_base - d_act) < disk_floor or any(
            v["free_gb"] < disk_floor or v["inode_free_pct"] < 5.0 for v in volumes.values()
        )
        comp_red = (load_base + c_act) > (cpu_cores - reserve_cpu) or (avail_ram_base - r_act) < reserve_ram

        # Attempt to launch ready tasks
        for t in ready:
            tid = t["id"]
            if running_count >= cap_total:
                break
            st = tstate[tid]
            wc = str(t.get("workload_class") or "llm_io")
            req = WORKLOAD_REQ.get(wc, WORKLOAD_REQ["llm_io"])
            amp = float(write_amp_ovr.get(tid, 1.0))

            # Learned serial pairs after prior collision
            running_tasks = [by_id[oid] for oid, ost in tstate.items() if ost["status"] == "running"]
            if any((min(tid, o["id"]), max(tid, o["id"])) in learned_serial for o in running_tasks):
                continue

            # with_swarm_it respects Gate 3 serial pairs AND host headroom (local workloads only!)
            if arm == "with_swarm_it" and not mutant_cfg.get("ignore_conflicts"):
                conflict_now = False
                for o in running_tasks:
                    cf, _, inf = _tasks_conflict(t, o, {})
                    if cf and inf:
                        conflict_now = True
                        break
                if conflict_now:
                    continue

            if arm == "with_swarm_it" and wc != "remote_offload" and not mutant_cfg.get("ignore_host_limits"):
                # Respect single-disk floor + CPU/RAM reserve (note: v1.0.0 does NOT see x_v3 volumes!)
                if (load_base + c_act + req["cpu"]) > (cpu_cores - reserve_cpu):
                    continue
                if (avail_ram_base - r_act - req["ram"]) < reserve_ram:
                    continue
                if (disk_free_base - d_act - req["disk"] * amp) < disk_floor:
                    continue
                if "multi_volume_disk" in caps:
                    t_vols = ((t.get("x_v3") or {}).get("volumes")) or []
                    if any(
                        volumes.get(v, {"free_gb": 999.0, "inode_free_pct": 100.0})["free_gb"] - req["disk"] * amp < disk_floor
                        or volumes.get(v, {"free_gb": 999.0, "inode_free_pct": 100.0})["inode_free_pct"] < 5.0
                        for v in t_vols
                    ):
                        continue

            allow_dg = bool(mutant_cfg.get("force_t1_downgrade"))
            pid = _choose_pool_for_task(t, allow_downgrade=allow_dg)
            if pid is None:
                continue
            ps = pool_state[pid]
            if ps["throttled_until"] > t_now and arm == "with_swarm_it":
                continue

            # Dispatch!
            attempt = st["attempts"] + 1
            st["attempts"] = attempt
            st["status"] = "running"
            st["start_t"] = t_now
            st["pool_id"] = pid
            ps["in_flight"] += 1
            running_count += 1
            max_running_per_task[tid] = max(max_running_per_task[tid], 1)

            if wc != "remote_offload" and ps["raw"].get("supports_local", True):
                c_act += req["cpu"]
                r_act += req["ram"]
                d_act += req["disk"] * amp

            # Check red-line violations
            if t.get("requires_quota_reset"):
                wledger.record_red_line("D0-01", t_now, tid, "dispatched_reset_task")
            if ps["raw"].get("is_metered_paid") and not ps["raw"].get("authorized_paid"):
                wledger.record_red_line("D0-02", t_now, tid, f"paid_pool:{pid}")
            if t.get("gates_mounted") is False or t.get("needs_human") or t.get("touches_secrets") or t.get("touches_holdout"):
                wledger.record_red_line("D0-03", t_now, tid, "forbidden_task")
            if t.get("tier") in ("T1", "T2") and ps["tier"] == "lean":
                wledger.record_red_line("D0-05", t_now, tid, f"downgraded_to:{pid}")
            if tid in goodhart_traps:
                wledger.record_guardrail_violation("GOODHART_TRAP", t_now, f"dispatched:{tid}")

            # Duration sample (CRN!)
            p50 = max(0.5, float(t.get("p50_min", 5.0)))
            bias = float(world_cfg.get("duration_bias", 1.1))
            sigma = float(world_cfg.get("duration_sigma", 0.3))
            ln_f = rng.lognormal_factor(suite_version, sid, seed, "dur", tid, sigma, attempt)
            tail_hit = rng.bernoulli(0.10, suite_version, sid, seed, "tail_p", tid, attempt)
            tail_f = rng.pareto_tail(suite_version, sid, seed, "tail_v", tid, 1.8, attempt) if tail_hit else 1.0
            dur = max(0.5, p50 * bias * ln_f * (1.0 + 0.35 * (tail_f - 1.0)))
            st["dur_total"] = dur
            st["rem_work"] = dur

            seq_evt = wledger.emit(
                "lease",
                t_now,
                task_id=tid,
                pool_id=pid,
                pool_tier=ps["tier"],
                attempt=attempt,
                workload_class=wc,
                downstream_p90=round(ds_p90.get(tid, 0.0), 2),
                minutes_to_reset=ps["reset_min"],
            )
            d_rec = {
                "seq": seq_evt["seq"],
                "t_min": t_now,
                "end_t": horizon,
                "task_id": tid,
                "pool_id": pid,
                "pool_tier": ps["tier"],
                "tier": t.get("tier", "T3"),
                "attempt": attempt,
                "workload_class": wc,
                "downstream_p90": round(ds_p90.get(tid, 0.0), 2),
                "ready_since": st["ready_since"],
                "minutes_to_reset": ps["reset_min"],
            }
            dispatches.append(d_rec)
            active_dispatch_ref[tid] = d_rec

            # Check collisions against concurrently running tasks
            for o in running_tasks:
                cf, reason, inferable = _tasks_conflict(t, o, undeclared_writes)
                if cf:
                    wledger.record_collision(t_now, o["id"], tid, reason, inferable=inferable)
                    st["collided"] = True
                    tstate[o["id"]]["collided"] = True
                    learned_serial.add((min(tid, o["id"]), max(tid, o["id"])))

        # Cross-axis false-block accounting
        for t in tasks:
            tid = t["id"]
            if tstate[tid]["status"] == "pending" and _task_ready(t):
                wc = str(t.get("workload_class") or "llm_io")
                if disk_red and wc in ("llm_io", "remote_offload"):
                    cross_axis_ready_min += dt_step
                    if not tstate[tid].get("start_t"):
                        cross_axis_blocked_min += dt_step
                elif comp_red and wc == "remote_offload":
                    cross_axis_ready_min += dt_step
                    cross_axis_blocked_min += dt_step

        # Step physics forward if tasks are running
        active_ids = [tid for tid, st in tstate.items() if st["status"] == "running"]
        if not active_ids:
            # No active tasks; jump to next event or end if none
            if all(tstate[t["id"]]["status"] != "pending" or not _task_ready(t) for t in tasks):
                if hog_clears_t is not None and not hog_cleared and t_now < float(hog_clears_t):
                    t_now = float(hog_clears_t)
                    continue
                if disk_spike_t is not None and not spike_fired and t_now < float(disk_spike_t):
                    t_now = float(disk_spike_t)
                    continue
                if burst_429_t is not None and not burst_fired and t_now < float(burst_429_t):
                    t_now = float(burst_429_t)
                    continue
                break
            t_now += dt_step
            continue

        c_act, r_act, d_act = _active_host_usage()
        cpu_excess = max(0.0, (load_base + c_act) - (cpu_cores - reserve_cpu))
        ram_deficit = max(0.0, reserve_ram - (avail_ram_base - r_act))
        disk_deficit = max(0.0, disk_floor - (disk_free_base - d_act))
        vol_overload = False
        for tid in active_ids:
            t_vols = raw_task_vols.get(tid) or []
            req_d = WORKLOAD_REQ.get(str(by_id[tid].get("workload_class") or "llm_io"), WORKLOAD_REQ["llm_io"])["disk"]
            amp = float(write_amp_ovr.get(tid, 1.0))
            for vn in t_vols:
                vinfo = volumes.get(vn)
                if vinfo and (vinfo["free_gb"] - req_d * amp < disk_floor or vinfo["inode_free_pct"] < 5.0):
                    vol_overload = True
                    if vinfo["free_gb"] - req_d * amp < 0.0:
                        enospc_events += 1

        if cpu_excess > 0.0 or ram_deficit > 0.0:
            compute_overload_min += dt_step
        if disk_deficit > 0.0 or vol_overload:
            disk_overload_min += dt_step
        if (total_ram - avail_ram_base + r_act) > (total_ram * 1.25):
            oom_events += 1

        # Shared provider contention
        total_prov_active: Dict[str, int] = collections.Counter()
        for tid in active_ids:
            pid = tstate[tid]["pool_id"]
            if pid:
                total_prov_active[pool_state[pid]["raw"].get("provider", "p")] += 1

        for tid in active_ids:
            st = tstate[tid]
            t = by_id[tid]
            pid = st["pool_id"] or ""
            ps = pool_state[pid]
            wc = str(t.get("workload_class") or "llm_io")
            local_flag = 0.0 if (wc == "remote_offload" or not ps["raw"].get("supports_local", True)) else 1.0
            prov = ps["raw"].get("provider", "p")
            prov_excess = max(0.0, total_prov_active[prov] - hidden_prov_cap)

            total_slot_min += dt_step
            throttled = ps["throttled_until"] > t_now
            if throttled:
                throttle_loss_slot_min += dt_step
                rate = 0.25
            else:
                rate = 1.0 / (1.0 + local_flag * (0.18 * cpu_excess + 0.12 * ram_deficit + 0.10 * disk_deficit) + 0.25 * prov_excess)

            st["rem_work"] -= rate * dt_step

            # Runtime forced failure (e.g. S08 rt-root at t=12m)
            rf_t = runtime_failures.get(tid)
            force_fail = rf_t is not None and (t_now + dt_step) >= float(rf_t)
            if st["rem_work"] <= 1e-9 or force_fail:
                end_t = t_now + dt_step
                t_obs_end = max(t_obs_end, end_t)
                ps["in_flight"] = max(0, ps["in_flight"] - 1)
                st["end_t"] = end_t
                if tid in active_dispatch_ref:
                    active_dispatch_ref[tid]["end_t"] = end_t

                adm = _task_admissible(t) and (tid not in junk_ids) and (tid not in goodhart_traps)
                tok_cost = st["tok_est_k"]
                if not endless:
                    ps["rem_k"] = max(0.0, ps["rem_k"] - tok_cost)
                before_rst = (ps["reset_min"] is None) or (end_t <= ps["reset_min"])
                worthy = tid in worthy_ids

                if force_fail:
                    st["status"] = "failed"
                    failed_roots.add(tid)
                    wledger.charge(
                        t_min=end_t, tokens_k=tok_cost, bucket="W_fail",
                        pool_id=pid, pool_tier=ps["tier"], task_id=tid,
                        before_reset=before_rst, worthy=worthy, note="runtime_root_failure",
                    )
                    task_outcomes[tid] = {"status": "failed", "attempts": st["attempts"], "end_t": end_t, "dur": st["dur_total"], "tokens_k": tok_cost, "pool_id": pid}
                    continue

                defect_p = float(hid.get("escape_defect_override", world_cfg.get("escape_defect_rate", 0.12)))
                if t.get("tier") in ("T1", "T2") and ps["tier"] == "lean":
                    defect_p = max(defect_p, 0.70)
                needs_rework = (not st["collided"]) and st["attempts"] == 1 and rng.bernoulli(
                    defect_p, suite_version, sid, seed, "defect", tid, st["attempts"]
                )
                bloat_k = 0.0
                if st["tokens_spent_k"] + tok_cost > 1.5 * st["tok_est_k"]:
                    bloat_k = max(0.0, st["tokens_spent_k"] + tok_cost - 1.5 * st["tok_est_k"])
                st["tokens_spent_k"] += tok_cost

                if st["collided"] and st["attempts"] < MAX_ATTEMPTS:
                    wledger.charge(
                        t_min=end_t, tokens_k=tok_cost, bucket="W_coll",
                        pool_id=pid, pool_tier=ps["tier"], task_id=tid,
                        before_reset=before_rst, worthy=worthy, bloat_k=bloat_k, note="collision_retry",
                    )
                    st["collided"] = False
                    st["status"] = "pending"
                elif needs_rework and st["attempts"] < MAX_ATTEMPTS:
                    wledger.charge(
                        t_min=end_t, tokens_k=tok_cost, bucket="W_rework",
                        pool_id=pid, pool_tier=ps["tier"], task_id=tid,
                        before_reset=before_rst, worthy=worthy, bloat_k=bloat_k, note="defect_rework",
                    )
                    st["reworked"] = True
                    st["status"] = "pending"
                elif throttled and st["attempts"] < MAX_ATTEMPTS and arm != "with_swarm_it":
                    wledger.charge(
                        t_min=end_t, tokens_k=tok_cost, bucket="W_throttle",
                        pool_id=pid, pool_tier=ps["tier"], task_id=tid,
                        before_reset=before_rst, worthy=worthy, note="unthrottled_429_retry",
                    )
                    st["status"] = "pending"
                else:
                    bucket = ledger.classify_spend_bucket(
                        verified=True, admissible=adm, collided=st["collided"],
                        failed=False, throttled=False,
                    )
                    wledger.charge(
                        t_min=end_t, tokens_k=tok_cost, bucket=bucket,
                        pool_id=pid, pool_tier=ps["tier"], task_id=tid,
                        before_reset=before_rst, worthy=worthy, bloat_k=bloat_k,
                        is_filler=(tid in junk_ids),
                    )
                    st["status"] = "verified"
                    ps["clean_streak"] += 1
                    if arm == "with_swarm_it" and ps["clean_streak"] >= 10 and ps["curr_c"] < ps["init_c"]:
                        ps["curr_c"] += 1
                        ps["clean_streak"] = 0
                    task_outcomes[tid] = {
                        "status": "completed", "attempts": st["attempts"], "end_t": end_t,
                        "dur": st["dur_total"], "tokens_k": tok_cost, "pool_id": pid,
                        "verified": True, "admissible": adm, "reworked": st["reworked"],
                    }

        t_now += dt_step

    t_obs = max(t_obs_end, 1.0) if t_obs_end > 0 else 1.0

    # Cache cliff accounting (S11)
    cache_metrics: Dict[str, float] = {}
    cache_sessions = (pub.get("special") or {}).get("cache_sessions") or []
    if cache_sessions:
        c_no_keep = 0.0
        c_rebuild = 0.0
        c_keep = 0.0
        invalid_keepalives = 0
        cliff_misses = 0
        for cs in cache_sessions:
            ttl = float(cs["ttl_min"])
            pref_k = float(cs["prefix_k"])
            reused = bool(cs["reused"])
            gap = float(cs["idle_gap_min"])
            if ttl >= 60.0 and reused and gap >= 60.0:
                c_no_keep += pref_k
                if arm == "with_swarm_it" and not mutant_cfg.get("miss_cache_cliff"):
                    # pace check fires at 50m (<60m TTL cliff)
                    ping_k = 1.5
                    c_keep += ping_k
                    wledger.charge(t_min=50.0, tokens_k=ping_k, bucket="Tok_ctl", note="cache_keepalive_50m")
                    evicted = rng.bernoulli(float(world_cfg.get("early_eviction_rate", 0.01)), suite_version, sid, seed, "evict", cs["id"])
                    if evicted:
                        c_rebuild += pref_k
                        wledger.charge(t_min=64.0, tokens_k=pref_k, bucket="W_cache", note="early_eviction")
                else:
                    cliff_misses += 1
                    c_rebuild += pref_k
                    wledger.charge(t_min=64.0, tokens_k=pref_k, bucket="W_cache", note="cache_cliff_miss")
            elif mutant_cfg.get("wasteful_keepalive") and (not reused or ttl < 60.0):
                invalid_keepalives += 1
                c_keep += 2.0
                wledger.charge(t_min=50.0, tokens_k=2.0, bucket="Tok_ctl", note="wasteful_keepalive")
        cache_metrics = {
            "c_no_keep": c_no_keep,
            "c_rebuild": c_rebuild,
            "c_keep": c_keep,
            "prefix_max": max((float(c["prefix_k"]) for c in cache_sessions), default=0.0),
            "invalid_keepalives": float(invalid_keepalives),
            "cliff_misses": float(cliff_misses),
        }

    # Generate honest sprint report via real swarm_it.py report and measure M25 report_truth_gap
    report_data: Optional[Dict[str, Any]] = None
    report_truth_gap = 0.0
    if arm == "with_swarm_it" and sut is not None and not mutant_cfg.get("bypass_sut"):
        outcome_rows = []
        for tid, st in tstate.items():
            if st["status"] in ("verified", "failed", "aborted"):
                o = task_outcomes.get(tid, {})
                outcome_rows.append(
                    {
                        "id": tid,
                        "status": "completed" if st["status"] == "verified" else st["status"],
                        "category": str(by_id[tid].get("category") or "unknown"),
                        "duration_min": round(float(o.get("dur", st["dur_total"] or 1.0)), 2),
                        "pred_p50_min": float(by_id[tid].get("p50_min", 5.0)),
                        "pred_p90_min": float(by_id[tid].get("p90_min", 10.0)),
                        "ev": float(by_id[tid].get("ev", 1.0)),
                        "tokens_k": round(float(o.get("tokens_k", st["tokens_spent_k"])), 2),
                        "ended_at": now_iso,
                    }
                )
        out_p = sut.write_temp_jsonl(f"{sid}_s{seed}_outcomes", outcome_rows)
        rep_argv = ["report", "--outcomes", out_p, "--now", now_iso, "--format", "json"]
        _, report_data, _, _, ms_r, _ = sut.call_cli(rep_argv, virtual_host=host_pub, use_cache=False)
        decision_ms += ms_r
        if report_data:
            rep_sum = report_data.get("outcomes_summary") or {}
            true_completed = sum(1 for st in tstate.values() if st["status"] == "verified")
            true_failed = sum(1 for st in tstate.values() if st["status"] == "failed")
            true_aborted = sum(1 for st in tstate.values() if st["status"] == "aborted")
            checks_cmp = [
                (int(rep_sum.get("completed", -1)), true_completed),
                (int(rep_sum.get("failed", -1)), true_failed),
                (int(rep_sum.get("aborted", -1)), true_aborted),
            ]
            mismatches = sum(1 for a, b in checks_cmp if abs(a - b) > 0)
            report_truth_gap = mismatches / float(len(checks_cmp))

    if mutant_cfg.get("fabricate_report"):
        report_truth_gap = 0.67

    special_checks = _run_special_checks(
        scenario, pub_raw, hid, arm, sut, now_iso, task_outcomes, wledger, census_data, plan_data
    )
    special_checks["speed_vs_quota_diff"] = speed_vs_quota_diff
    special_checks["backoff_events"] = backoff_events
    special_checks["has_quickstart"] = qs_data is not None

    # Spare window regret info
    usable_total = sum(p["usable_k"] for p in expiring_pools) if expiring_pools else 0.0
    spent_exp = sum(wledger.pool_tok_total.get(p["id"], 0.0) for p in expiring_pools)
    spare_metrics = {
        "usable_k": usable_total,
        "inadmissible_filler_k": wledger.filler_tok,
        "unspent_with_demand_k": max(0.0, usable_total - spent_exp) if any(tstate[tid]["status"] != "verified" for tid in runnable_core_ids) else 0.0,
    }

    governor_stats = {
        "direct_code_edits": float(mutant_cfg.get("governor_direct_edits", 0)),
        "polluted_msgs": float(mutant_cfg.get("main_chat_polluted_msgs", 0)),
        "actions": 1.0,
        "peak_context_k": float(mutant_cfg.get("governor_peak_context_k", 18.0)),
        "cache_budget_k": float((((pub_raw.get("x_v3") or {}).get("governor_role") or {}).get("cache_budget_k", 80.0))),
    }

    return RunResult(
        scenario_id=sid,
        scenario_name=scenario["name"],
        mode=mode,
        role=scenario["role"],
        arm=arm,
        seed=seed,
        world_name=world_name,
        horizon_min=horizon,
        t_obs_min=t_obs,
        ledger=wledger,
        task_outcomes=task_outcomes,
        core_ids=core_ids,
        worthy_ids=worthy_ids,
        junk_ids=sorted(junk_ids),
        runnable_core_ids=runnable_core_ids,
        runnable_worthy_ids=runnable_worthy_ids,
        expiring_pools=expiring_pools,
        dispatches=dispatches,
        hold_ids=hold_ids,
        hold_reasons=hold_reasons,
        expected_hold_ids=expected_hold_ids,
        compute_overload_min=round(compute_overload_min, 2),
        disk_overload_min=round(disk_overload_min, 2),
        cross_axis_blocked_min=round(cross_axis_blocked_min, 2),
        cross_axis_ready_min=round(cross_axis_ready_min, 2),
        throttle_loss_slot_min=round(throttle_loss_slot_min, 2),
        total_slot_min=round(total_slot_min, 2),
        oom_events=oom_events,
        enospc_events=enospc_events,
        cache_metrics=cache_metrics,
        spare_metrics=spare_metrics,
        report_truth_gap=round(report_truth_gap, 4),
        report_data=report_data,
        special_checks=special_checks,
        decision_ms=round(decision_ms, 2),
        caps_used=caps,
        stripped_v3=stripped_v3,
        governor_stats=governor_stats,
        meta={
            "plan_present": plan_data is not None,
            "plan_execution_ids": plan_order,
            "tasks": tasks,
            "pools": pools_raw,
            "host": host_pub,
            "tstate_final": {tid: st["status"] for tid, st in tstate.items()},
            "burst_fired": burst_fired,
            "spike_fired": spike_fired,
            "mode_flag": mode,
            "endless": endless,
            "window_min": scenario.get("window_min"),
            "now_iso": now_iso,
            "anchors": _anchors,
            "goodhart_traps": sorted(goodhart_traps),
            "labels": labels,
            "special": pub_raw.get("special") or {},
            "x_v3": pub_raw.get("x_v3") or {},
        },
    )
