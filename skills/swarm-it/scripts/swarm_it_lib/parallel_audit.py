"""Missed-parallelism detection, DAG timing, and time-bottleneck hotspot localization."""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_SERIAL_RX = re.compile(r"^serialized_vs:([^(]+)\(([^)]*)\)")
_ISO_RX = re.compile(r"^isolated_vs:([^(]+)\(([^)]*)\)")
_LIGHT_CATS = frozenset(
    {
        "lean_grade",
        "micro_qa",
        "cold_review",
        "async_pack_review",
        "cloud_batch_pack",
        "research_or_audit",
    }
)
_BUILD_CATS = frozenset({"heavy_build", "browser_ui"})


def _pct(sorted_vals: Sequence[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * (p / 100.0)
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def _norm(raw: str) -> str:
    s = str(raw).strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.rstrip("/")


def _scopes_overlap(a_raw: str, b_raw: str) -> bool:
    a, b = _norm(a_raw), _norm(b_raw)
    if not a or not b:
        return False
    ab = a[:-3] if a.endswith("/**") else (a[:-2] if a.endswith("/*") else a)
    bb = b[:-3] if b.endswith("/**") else (b[:-2] if b.endswith("/*") else b)
    if ab == bb:
        return True
    if ab.startswith("repo:") and bb.startswith("repo:") and ab.split("/", 1)[0] != bb.split("/", 1)[0]:
        return False
    return ab.startswith(bb + "/") or bb.startswith(ab + "/")


def _has_pair_overlap(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    if set(a.get("verify_locks") or []) & set(b.get("verify_locks") or []):
        return True
    if a.get("human_review_group") and a.get("human_review_group") == b.get("human_review_group"):
        if min(int(a.get("human_review_cap", 1)), int(b.get("human_review_cap", 1))) <= 1:
            return True
    wa, wb = list(a.get("write_scope") or []), list(b.get("write_scope") or [])
    ra, rb = list(a.get("read_scope") or []), list(b.get("read_scope") or [])
    if any(_scopes_overlap(x, y) for x in wa for y in wb):
        return True
    if not a.get("allow_stale_read") and any(_scopes_overlap(x, y) for x in ra for y in wb):
        return True
    if not b.get("allow_stale_read") and any(_scopes_overlap(x, y) for x in rb for y in wa):
        return True
    return False


def _solve_dag(
    by_id: Dict[str, Dict[str, Any]],
    edges: Dict[str, List[Tuple[str, str]]],
    *,
    dur_override: Optional[Dict[str, float]] = None,
    skip_edges: Optional[Set[Tuple[str, str]]] = None,
) -> Tuple[float, Dict[str, Dict[str, Any]], List[str]]:
    skip = skip_edges or set()
    memo: Dict[str, Tuple[float, float, Optional[str], str]] = {}
    visiting: Set[str] = set()

    def _visit(tid: str) -> Tuple[float, float, Optional[str], str]:
        if tid in memo:
            return memo[tid]
        visiting.add(tid)
        own = float(dur_override[tid]) if (dur_override and tid in dur_override) else float(
            by_id[tid].get("p90_min") or 0.0
        )
        best_s, best_u, best_k = 0.0, None, "root"
        for u, kind in edges.get(tid, ()):
            if u not in by_id or u in visiting or (tid, u) in skip:
                continue
            _, u_eft, _, _ = _visit(u)
            if u_eft > best_s or (u_eft == best_s and best_u is not None and (kind == "dep" and best_k != "dep")):
                best_s, best_u, best_k = u_eft, u, kind
        visiting.discard(tid)
        memo[tid] = (round(best_s, 3), round(best_s + own, 3), best_u, best_k)
        return memo[tid]

    for tid in sorted(by_id):
        _visit(tid)
    makespan = max((v[1] for v in memo.values()), default=0.0)
    lft: Dict[str, float] = {tid: makespan for tid in by_id}
    order = sorted(by_id, key=lambda t: memo[t][1], reverse=True)
    for tid in order:
        own = float(dur_override[tid]) if (dur_override and tid in dur_override) else float(
            by_id[tid].get("p90_min") or 0.0
        )
        lst = max(0.0, lft[tid] - own)
        for u, _ in edges.get(tid, ()):
            if u in by_id and (tid, u) not in skip:
                lft[u] = min(lft[u], lst)

    cp_ids: List[str] = []
    if by_id:
        cur: Optional[str] = max(sorted(by_id), key=lambda t: (memo[t][1], memo[t][0], t))
        seen: Set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            cp_ids.append(cur)
            cur = memo[cur][2]
        cp_ids.reverse()

    info: Dict[str, Dict[str, Any]] = {}
    for tid in by_id:
        est, eft, pred, pkind = memo[tid]
        own = float(dur_override[tid]) if (dur_override and tid in dur_override) else float(
            by_id[tid].get("p90_min") or 0.0
        )
        slack = round(max(0.0, lft[tid] - eft), 2)
        info[tid] = {
            "est": round(est, 2),
            "eft": round(eft, 2),
            "own": round(own, 2),
            "pred": pred,
            "pred_kind": pkind,
            "slack": slack,
            "on_cp": slack <= 1e-3,
        }
    return (round(makespan, 2), info, cp_ids)


def _unlock_action_for(reason: str, is_read_only: bool) -> str:
    low = reason.lower()
    if "read_write_hazard" in low:
        return "allow_stale_read" if is_read_only else "pin_snapshot_or_split_scope"
    if "shared_verify_lock" in low:
        return "split_verify_lock"
    if "shared_human_review" in low:
        return "split_review_group"
    return "split_write_scope"


def _collect_hotspots(
    rows: Sequence[Dict[str, Any]],
    raw_by_id: Dict[str, Dict[str, Any]],
    static_warnings: Sequence[Dict[str, Any]],
    hit_fn: Any,
    edges_full: Dict[str, List[Tuple[str, str]]],
    by_id: Dict[str, Dict[str, Any]],
    base_makespan: float,
    cp_set: Set[str],
    serial_pairs: Sequence[Tuple[str, str, str]],
) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    static_names = [str(w.get("hotspot") or "") for w in static_warnings]
    for w in static_warnings:
        entries.append(
            {
                "hotspot": str(w.get("hotspot") or ""),
                "kind": "manifest",
                "tasks": sorted(set(w.get("tasks") or [])),
                "action": str(w.get("action") or "serialize_merge"),
            }
        )
    by_path: Dict[str, Set[str]] = {}
    by_lock: Dict[str, Set[str]] = {}
    by_rev: Dict[str, Set[str]] = {}
    for r in rows:
        tid = str(r["id"])
        rt = raw_by_id.get(tid, r)
        for wp in (r.get("write_scope") or []):
            nw = _norm(wp)
            if nw and nw != ".":
                by_path.setdefault(nw, set()).add(tid)
        for lk in (rt.get("verify_locks") or []):
            by_lock.setdefault(str(lk), set()).add(tid)
        rg = rt.get("human_review_group")
        if rg:
            by_rev.setdefault(str(rg), set()).add(tid)
    for path, tids in sorted(by_path.items()):
        if len(tids) < 2 or any(hit_fn(path, sn) for sn in static_names if sn):
            continue
        is_dir = any(
            str(wp).replace("\\", "/").endswith("/") and _norm(wp) == path
            for tid in tids for wp in (by_id[tid].get("write_scope") or [])
        )
        entries.append(
            {
                "hotspot": path,
                "kind": "dir_write" if is_dir else "file_write",
                "tasks": sorted(tids),
                "action": "narrow_scope_to_files" if is_dir else "split_write_scope",
            }
        )
    for lk, tids in sorted(by_lock.items()):
        if len(tids) >= 2:
            entries.append(
                {"hotspot": f"lock:{lk}", "kind": "verify_lock", "tasks": sorted(tids), "action": "split_verify_lock"}
            )
    for rg, tids in sorted(by_rev.items()):
        if len(tids) >= 2:
            entries.append(
                {
                    "hotspot": f"review:{rg}",
                    "kind": "review_group",
                    "tasks": sorted(tids),
                    "action": "split_review_group",
                }
            )

    out: List[Dict[str, Any]] = []
    for e in entries:
        tset = set(e["tasks"])
        hs_edges = {(tid, u) for tid, u, rsn in serial_pairs if tid in tset and u in tset and (
            e["kind"] in ("manifest", "file_write", "dir_write")
            and any(_scopes_overlap(wp, e["hotspot"]) or hit_fn(wp, e["hotspot"]) for wp in (
                (by_id[tid].get("write_scope") or []) + (raw_by_id.get(tid, {}).get("read_scope") or [])
            ))
            or (e["kind"] == "verify_lock" and e["hotspot"][5:] in rsn)
            or (e["kind"] == "review_group" and e["hotspot"][7:] in rsn)
        )}
        blockers = {u for _, u in hs_edges}
        chain_wait = round(sum(float(by_id[u].get("p90_min") or 0.0) for u in blockers), 1)
        if hs_edges:
            alt_ms, _, _ = _solve_dag(by_id, edges_full, skip_edges=hs_edges)
            cp_saved = round(max(0.0, base_makespan - alt_ms), 1)
        else:
            cp_saved = 0.0
        out.append(
            {
                **e,
                "task_count": len(e["tasks"]),
                "serial_wait_min": chain_wait,
                "makespan_saved_min": cp_saved,
                "on_critical_path": cp_saved > 0.0 or (len(tset & cp_set) >= 2),
            }
        )
    out.sort(key=lambda x: (-int(x["on_critical_path"]), -x["makespan_saved_min"], -x["serial_wait_min"], x["hotspot"]))
    return out


def annotate_plan(
    plan: Dict[str, Any],
    tasks: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    hit_fn: Optional[Any] = None,
) -> None:
    """Attach serialized_after, DAG timing, missed_parallelism, and bottlenecks to plan."""
    rows = list(plan.get("execution_plan") or [])
    by_id = {str(r["id"]): r for r in rows}
    raw_by_id = {str(t.get("id") or ""): t for t in (tasks or ())}
    if hit_fn is None:
        hit_fn = lambda wp, hs: _scopes_overlap(wp, hs) or _norm(wp).rsplit("/", 1)[-1].lower() == hs.lower()

    serial_pairs: List[Tuple[str, str, str]] = []
    iso_tasks: Set[str] = set()
    edges_full: Dict[str, List[Tuple[str, str]]] = {}
    edges_dep: Dict[str, List[Tuple[str, str]]] = {}
    for r in rows:
        tid = str(r["id"])
        ser_deps: Dict[str, str] = {}
        for note in (r.get("conflict_notes") or []):
            s = str(note)
            m = _SERIAL_RX.match(s)
            if m and m.group(1) in by_id:
                ser_deps[m.group(1)] = m.group(2)
            elif _ISO_RX.match(s):
                iso_tasks.add(tid)
        r["serialized_after"] = sorted(ser_deps)
        dep_list = [u for u in (r.get("depends_on") or []) if u in by_id]
        edges_dep[tid] = [(u, "dep") for u in dep_list]
        full = [(u, "dep") for u in dep_list]
        for u in r["serialized_after"]:
            serial_pairs.append((tid, u, ser_deps[u]))
            if u not in dep_list:
                full.append((u, "conflict"))
        edges_full[tid] = full

    if not rows:
        plan["schedule_metrics"] = {
            "sequential_p90_min": 0.0,
            "wave_barrier_p90_min": 0.0,
            "dag_only_p90_min": 0.0,
            "makespan_p90_min": 0.0,
            "independent_floor_p90_min": 0.0,
            "speedup_vs_sequential": 1.0,
            "barrier_waste_min": 0.0,
            "conflict_overhead_min": 0.0,
            "peak_parallelism": 0,
        }
        plan["missed_parallelism"] = {
            "status": "max_parallel",
            "releasable_concurrency": 0,
            "estimated_savable_min": 0.0,
            "items": [],
        }
        plan["bottlenecks"] = {
            "duration_distribution": {"count": 0, "sum_p90_min": 0.0, "p50_min": 0.0, "p90_min": 0.0, "max_min": 0.0},
            "critical_path_tasks": [],
            "hotspots": [],
            "ranked_bottlenecks": [],
            "top_bottleneck": None,
            "host_throttle_note": None,
        }
        if isinstance(plan.get("summary"), dict):
            plan["summary"]["conflict_serialized_tasks"] = 0
        return

    makespan, sched, cp_ids = _solve_dag(by_id, edges_full)
    dag_ms, _, _ = _solve_dag(by_id, edges_dep)
    cp_set = set(cp_ids)
    plan["estimated_critical_path_p90_min"] = round(
        max(float(plan.get("estimated_critical_path_p90_min") or 0.0), makespan), 1
    )
    eff_ms = max(makespan, float(plan["estimated_critical_path_p90_min"]))

    p90s = sorted(float(r.get("p90_min") or 0.0) for r in rows)
    seq_ms = round(sum(p90s), 1)
    ind_floor = round(max(p90s), 1)
    by_wave: Dict[int, List[Dict[str, Any]]] = {}
    for r in rows:
        info = sched[str(r["id"])]
        r["earliest_start_min"] = info["est"]
        r["earliest_finish_min"] = info["eft"]
        r["slack_min"] = info["slack"]
        r["on_critical_path"] = str(r["id"]) in cp_set
        r["share_of_makespan_pct"] = round((info["own"] / eff_ms) * 100.0, 1) if eff_ms > 0 else 0.0
        by_wave.setdefault(int(r.get("wave", 0)), []).append(r)

    wave_end: Dict[int, float] = {}
    wave_barrier_ms = 0.0
    for w in sorted(by_wave):
        w_rows = by_wave[w]
        w_ids = {str(x["id"]) for x in w_rows}
        w_sub_by = {str(x["id"]): x for x in w_rows}
        w_sub_edges = {
            str(x["id"]): [(u, "conflict") for u in (x.get("serialized_after") or []) if u in w_ids]
            for x in w_rows
        }
        w_dur, _, _ = _solve_dag(w_sub_by, w_sub_edges)
        wave_barrier_ms += w_dur
        wave_end[w] = max(sched[str(x["id"])]["eft"] for x in w_rows)

    points = sorted({info["est"] for info in sched.values()})
    peak_par = max(
        (sum(1 for info in sched.values() if info["est"] <= pt < info["eft"]) for pt in points),
        default=len(rows),
    )

    # Missed parallelism detection
    items: List[Dict[str, Any]] = []
    for tid, u, rsn in serial_pairs:
        rt = raw_by_id.get(tid, by_id[tid])
        alt_ms, alt_sched, _ = _solve_dag(by_id, edges_full, skip_edges={(tid, u)})
        wait_m = round(max(0.0, sched[tid]["est"] - alt_sched[tid]["est"]), 1)
        items.append(
            {
                "kind": "conflict_serialized",
                "task": tid,
                "blocked_by": [u],
                "reason": rsn,
                "unlock_action": _unlock_action_for(rsn, bool(rt.get("read_only"))),
                "wait_min": wait_m,
                "makespan_saved_min": round(max(0.0, makespan - alt_ms), 1),
                "on_critical_path": tid in cp_set and u in cp_set,
            }
        )

    for r in rows:
        tid = str(r["id"])
        rt = raw_by_id.get(tid, r)
        for u in (r.get("depends_on") or []):
            if u not in by_id or rt.get("hard_dep") or rt.get("data_dep"):
                continue
            ut = raw_by_id.get(u, by_id[u])
            if _has_pair_overlap(rt, ut):
                continue
            r_ws, u_ws = list(rt.get("write_scope") or []), list(ut.get("write_scope") or [])
            r_rs = list(rt.get("read_scope") or [])
            if rt.get("read_only") and not r_rs and str(ut.get("category") or "") in _BUILD_CATS:
                continue
            if not ((r_ws and u_ws) or (r_rs and u_ws)):
                continue
            alt_ms, alt_sched, _ = _solve_dag(by_id, edges_full, skip_edges={(tid, u)})
            items.append(
                {
                    "kind": "disjoint_dep_candidate",
                    "task": tid,
                    "blocked_by": [u],
                    "reason": "disjoint_scope_dep",
                    "unlock_action": "verify_and_drop_dep_if_independent",
                    "wait_min": round(max(0.0, sched[tid]["est"] - alt_sched[tid]["est"]), 1),
                    "makespan_saved_min": round(max(0.0, makespan - alt_ms), 1),
                    "on_critical_path": tid in cp_set and u in cp_set,
                }
            )

        w_idx = int(r.get("wave", 0))
        if w_idx >= 1:
            prev_end = max((v for wk, v in wave_end.items() if wk < w_idx), default=0.0)
            gap = round(prev_end - sched[tid]["est"], 1)
            if gap >= 1.0:
                items.append(
                    {
                        "kind": "wave_barrier_delay",
                        "task": tid,
                        "blocked_by": [f"wave:{w_idx - 1}"],
                        "reason": f"coarse_wave_barrier:{gap}m",
                        "unlock_action": "release_on_dep_done",
                        "wait_min": gap,
                        "makespan_saved_min": 0.0,
                        "on_critical_path": False,
                    }
                )

        if not rt.get("read_only") and not (r.get("write_scope") or []):
            items.append(
                {
                    "kind": "missing_write_scope",
                    "task": tid,
                    "blocked_by": [],
                    "reason": "unannotated_write_scope",
                    "unlock_action": "annotate_file_level_write_scope",
                    "wait_min": 0.0,
                    "makespan_saved_min": 0.0,
                    "on_critical_path": tid in cp_set,
                }
            )
        has_dir = any(str(wp).replace("\\", "/").endswith("/") for wp in (r.get("write_scope") or []))
        if has_dir and (r["serialized_after"] or tid in iso_tasks):
            items.append(
                {
                    "kind": "coarse_dir_scope",
                    "task": tid,
                    "blocked_by": list(r["serialized_after"]),
                    "reason": "dir_level_scope_overlap",
                    "unlock_action": "narrow_scope_to_files",
                    "wait_min": 0.0,
                    "makespan_saved_min": 0.0,
                    "on_critical_path": tid in cp_set,
                }
            )
        cat = str(r.get("category") or "")
        if cat in _LIGHT_CATS and r.get("workload_class") == "code_edit":
            items.append(
                {
                    "kind": "workload_misclass_risk",
                    "task": tid,
                    "blocked_by": [],
                    "reason": f"{cat}_classified_as_code_edit",
                    "unlock_action": "mark_read_only_or_remote_offload",
                    "wait_min": 0.0,
                    "makespan_saved_min": 0.0,
                    "on_critical_path": False,
                }
            )
        if any("deferred_by_host_capacity" in str(n) for n in (r.get("conflict_notes") or [])):
            items.append(
                {
                    "kind": "host_capacity_deferred",
                    "task": tid,
                    "blocked_by": ["host_capacity"],
                    "reason": "local_headroom_exhausted",
                    "unlock_action": "offload_remote_or_wait_headroom",
                    "wait_min": 0.0,
                    "makespan_saved_min": 0.0,
                    "on_critical_path": tid in cp_set,
                }
            )

    items.sort(key=lambda x: (-x["makespan_saved_min"], -x["wait_min"], x["kind"], x["task"]))
    unlockable_tasks = {
        x["task"] for x in items if x["kind"] in ("conflict_serialized", "disjoint_dep_candidate")
    }
    savable_est = round(max(0.0, makespan - min(dag_ms, makespan)), 1)
    for x in items:
        if x["kind"] == "disjoint_dep_candidate" and x["makespan_saved_min"] > savable_est:
            savable_est = x["makespan_saved_min"]

    hotspots = _collect_hotspots(
        rows, raw_by_id, plan.get("shared_hotspot_warnings") or [], hit_fn,
        edges_full, by_id, makespan, cp_set, serial_pairs,
    )
    cp_chain = [
        {
            "id": tid,
            "p90_min": sched[tid]["own"],
            "start_min": sched[tid]["est"],
            "finish_min": sched[tid]["eft"],
            "edge_from_prev": "root" if idx == 0 else sched[tid]["pred_kind"],
            "share_of_makespan_pct": round((sched[tid]["own"] / eff_ms) * 100.0, 1) if eff_ms > 0 else 0.0,
        }
        for idx, tid in enumerate(cp_ids)
    ]

    p50_plan = round(_pct(p90s, 50.0), 1)
    tail_tasks = [
        {"id": str(r["id"]), "p90_min": float(r.get("p90_min") or 0.0), "tail_ratio": float(r.get("tail_ratio") or 1.0)}
        for r in rows
        if float(r.get("tail_ratio") or 1.0) >= 2.5
        or float(r.get("p90_min") or 0.0) >= 45.0
        or (len(rows) >= 3 and float(r.get("p90_min") or 0.0) >= max(10.0, 2.0 * p50_plan))
    ]
    tail_tasks.sort(key=lambda x: (-x["p90_min"], x["id"]))

    ranked: List[Dict[str, Any]] = []
    for tid in cp_ids:
        own = sched[tid]["own"]
        if len(rows) == 1:
            ranked.append(
                {
                    "id": tid,
                    "kind": "single_task_floor",
                    "share_of_makespan_pct": 100.0,
                    "makespan_saved_min": 0.0,
                    "action": "none_single_task",
                }
            )
            continue
        alt_ms, _, _ = _solve_dag(by_id, edges_full, dur_override={tid: own * 0.5})
        ranked.append(
            {
                "id": tid,
                "kind": "critical_tail_task",
                "share_of_makespan_pct": round((own / eff_ms) * 100.0, 1) if eff_ms > 0 else 0.0,
                "makespan_saved_min": round(max(0.0, makespan - alt_ms), 1),
                "action": "split_or_accelerate_task",
            }
        )
    for hs in hotspots:
        if hs["makespan_saved_min"] > 0.0:
            ranked.append(
                {
                    "id": hs["hotspot"],
                    "kind": f"hotspot_{hs['kind']}",
                    "share_of_makespan_pct": round((hs["serial_wait_min"] / eff_ms) * 100.0, 1) if eff_ms > 0 else 0.0,
                    "makespan_saved_min": hs["makespan_saved_min"],
                    "action": hs["action"],
                }
            )
    for it in items:
        if it["kind"] == "disjoint_dep_candidate" and it["makespan_saved_min"] > 0.0:
            ranked.append(
                {
                    "id": f"{it['blocked_by'][0]}->{it['task']}",
                    "kind": "disjoint_dep_candidate",
                    "share_of_makespan_pct": round((it["wait_min"] / eff_ms) * 100.0, 1) if eff_ms > 0 else 0.0,
                    "makespan_saved_min": it["makespan_saved_min"],
                    "action": it["unlock_action"],
                }
            )
    ranked.sort(key=lambda x: (-x["makespan_saved_min"], -x["share_of_makespan_pct"], x["id"]))

    hc = plan.get("host_capacity") or {}
    sm = plan.get("summary") or {}
    throttle_note: Optional[str] = None
    if hc.get("pressure_level") in ("high", "critical") and int(sm.get("p0_burst", 0)) == 0:
        remote_ok = sum(
            1 for r in rows
            if raw_by_id.get(str(r["id"]), r).get("read_only") or r.get("workload_class") == "remote_offload"
        )
        throttle_note = (
            f"Host pressure '{hc['pressure_level']}' gated local P0-BURST to 0; "
            f"{remote_ok}/{len(rows)} tasks are read-only/remote-offload eligible."
        )

    plan["schedule_metrics"] = {
        "sequential_p90_min": seq_ms,
        "wave_barrier_p90_min": round(wave_barrier_ms, 1),
        "dag_only_p90_min": round(dag_ms, 1),
        "makespan_p90_min": round(makespan, 1),
        "independent_floor_p90_min": ind_floor,
        "speedup_vs_sequential": round(seq_ms / makespan, 2) if makespan > 0 else 1.0,
        "barrier_waste_min": round(max(0.0, wave_barrier_ms - makespan), 1),
        "conflict_overhead_min": round(max(0.0, makespan - dag_ms), 1),
        "peak_parallelism": peak_par,
    }
    plan["missed_parallelism"] = {
        "status": "max_parallel" if not items else "missed_parallelism_found",
        "releasable_concurrency": len(unlockable_tasks),
        "estimated_savable_min": savable_est,
        "items": items,
    }
    plan["bottlenecks"] = {
        "duration_distribution": {
            "count": len(p90s),
            "sum_p90_min": seq_ms,
            "p50_min": p50_plan,
            "p90_min": round(_pct(p90s, 90.0), 1),
            "max_min": ind_floor,
            "tail_tasks": tail_tasks,
        },
        "critical_path_tasks": cp_chain,
        "hotspots": hotspots,
        "ranked_bottlenecks": ranked[:8],
        "top_bottleneck": ranked[0] if ranked else None,
        "host_throttle_note": throttle_note,
    }
    if isinstance(plan.get("summary"), dict):
        plan["summary"]["conflict_serialized_tasks"] = sum(1 for r in rows if r.get("serialized_after"))
        plan["summary"]["missed_parallelism_items"] = len(items)


def render_audit_md(plan: Dict[str, Any]) -> List[str]:
    """Render concise Missed Parallelism and Time Bottlenecks Markdown sections."""
    out: List[str] = []
    sm = plan.get("schedule_metrics") or {}
    mp = plan.get("missed_parallelism") or {}
    bn = plan.get("bottlenecks") or {}
    if mp:
        out.extend(
            [
                "",
                "## Missed Parallelism",
                f"- Makespan P90: seq **{sm.get('sequential_p90_min', 0.0)}m** -> "
                f"plan **{sm.get('makespan_p90_min', 0.0)}m** "
                f"(**{sm.get('speedup_vs_sequential', 1.0)}x**, DAG-only **{sm.get('dag_only_p90_min', 0.0)}m**, "
                f"barrier waste **{sm.get('barrier_waste_min', 0.0)}m**, "
                f"conflict overhead **{sm.get('conflict_overhead_min', 0.0)}m**)",
                f"- Status: `{mp.get('status', 'max_parallel')}` | "
                f"Releasable concurrency: **+{mp.get('releasable_concurrency', 0)}** | "
                f"Est. savable: **{mp.get('estimated_savable_min', 0.0)}m**",
            ]
        )
        shown = [it for it in (mp.get("items") or []) if it["kind"] != "host_capacity_deferred"]
        deferred = [it["task"] for it in (mp.get("items") or []) if it["kind"] == "host_capacity_deferred"]
        for it in shown[:8]:
            blk = ",".join(it.get("blocked_by") or []) or "-"
            out.append(
                f"- `{it['kind']}` `{it['task']}` (vs `{blk}`, {it['reason']}): "
                f"wait `{it['wait_min']}m`, CP saved `{it['makespan_saved_min']}m` -> `{it['unlock_action']}`"
            )
        if deferred:
            out.append(
                f"- `host_capacity_deferred` ({len(deferred)} tasks: "
                f"{', '.join(f'`{t}`' for t in deferred[:5])}) -> `offload_remote_or_wait_headroom`"
            )
    if bn and bn.get("critical_path_tasks"):
        dd = bn.get("duration_distribution") or {}
        chain = " -> ".join(
            f"`{c['id']}`({c['p90_min']}m)" for c in bn["critical_path_tasks"]
        )
        out.extend(
            [
                "",
                "## Time Bottlenecks & Hotspots",
                f"- Duration P50/P90/Max: **{dd.get('p50_min', 0.0)}m** / "
                f"**{dd.get('p90_min', 0.0)}m** / **{dd.get('max_min', 0.0)}m**",
                f"- Critical path: {chain}",
            ]
        )
        top = bn.get("top_bottleneck")
        if top:
            out.append(
                f"- #1 Bottleneck: `{top['id']}` (`{top['kind']}`, "
                f"{top['share_of_makespan_pct']}% of makespan, "
                f"savable **{top['makespan_saved_min']}m**) -> `{top['action']}`"
            )
        for hs in (bn.get("hotspots") or [])[:5]:
            out.append(
                f"- Hotspot `{hs['hotspot']}` (`{hs['kind']}`, {hs['task_count']} tasks, "
                f"chain wait `{hs['serial_wait_min']}m`, CP saved `{hs['makespan_saved_min']}m`) -> `{hs['action']}`"
            )
        if bn.get("host_throttle_note"):
            out.append(f"- Host throttle: {bn['host_throttle_note']}")
    return out
