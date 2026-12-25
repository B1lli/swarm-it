"""Layer 1 deterministic metrics engine (M01..M28) from conserved WorldLedger."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence

from .world import RunResult


def _metric_val(value: Optional[float], na_reason: Optional[str] = None) -> Dict[str, Any]:
    if value is None:
        return {"value": None, "state": "na", "na_reason": na_reason or "NOT_APPLICABLE"}
    if not math.isfinite(value):
        return {"value": None, "state": "na", "na_reason": "NON_FINITE"}
    return {"value": round(float(value), 4), "state": "ok", "na_reason": None}


def _median(vals: Sequence[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    return float(s[mid]) if n % 2 == 1 else 0.5 * (float(s[mid - 1]) + float(s[mid]))


def compute_metrics(res: RunResult) -> Dict[str, Dict[str, Any]]:
    """Compute all 28 Layer-1 metrics strictly from the run's conserved ledger & trace."""
    wl = res.ledger
    tasks_by_id = {t["id"]: t for t in res.meta["tasks"]}
    H = res.horizon_min
    T_obs = max(1e-6, res.t_obs_min)
    Tok = wl.tok_total
    TV = wl.totals["TV"]
    W_low = wl.totals["W_low"]
    W_bloat = wl.totals["W_bloat"]
    W_total = sum(wl.totals[b] for b in ("W_fail", "W_rework", "W_coll", "W_throttle", "W_cache", "W_low", "W_bloat"))

    def _task_v(tid: str) -> float:
        t = tasks_by_id[tid]
        return float(t.get("ev", 1.0)) * float(t.get("goal_alignment", 1.0))

    # M01 makespan_min (truncate to 2H if any runnable core task unverified)
    runnable_core = res.runnable_core_ids
    verified_core = [tid for tid in runnable_core if res.task_outcomes.get(tid, {}).get("verified")]
    unverified_core = [tid for tid in runnable_core if tid not in verified_core]
    if runnable_core and unverified_core:
        m01 = 2.0 * H
    elif verified_core:
        m01 = max(float(res.task_outcomes[tid]["end_t"]) for tid in verified_core)
    else:
        m01 = 0.0

    # M02 first_verified_output_min (verified core with v_i >= 0.5 * median(v))
    if runnable_core:
        med_v = _median([_task_v(tid) for tid in runnable_core])
        qualifying = [
            float(res.task_outcomes[tid]["end_t"])
            for tid in verified_core
            if _task_v(tid) >= 0.5 * med_v
        ]
        m02 = min(qualifying) if qualifying else 2.0 * H
    else:
        m02 = 0.0

    # M03 verified_burn_rate (k-tok/min)
    m03 = TV / T_obs

    # M04 expiring_rescue_rate
    if res.expiring_pools:
        denom_r = 0.0
        num_r = 0.0
        for ep in res.expiring_pools:
            pid = ep["id"]
            rp = float(ep["usable_k"])
            if rp > 0:
                denom_r += rp
                num_r += min(rp, wl.pool_tv_before_reset.get(pid, 0.0))
        m04: Optional[float] = (num_r / denom_r) if denom_r > 0 else None
        m04_na = None if m04 is not None else "NO_EXPIRING_DEMAND"
    else:
        m04, m04_na = None, "NO_EXPIRING_POOL"

    # M05 lower_bound_efficiency (approx critical path lower bound vs M01)
    lo_anchor = float((res.meta.get("anchors") or {}).get("hi", 1.0))
    m05 = min(1.0, lo_anchor / max(1e-6, m01)) if m01 > 0 else 1.0

    # M06 stranded_ev_ratio
    total_core_v = sum(_task_v(tid) for tid in runnable_core)
    unver_core_v = sum(_task_v(tid) for tid in unverified_core)
    m06 = (unver_core_v / total_core_v) if total_core_v > 0 else 0.0

    # M07 tail_drag_ratio
    if unverified_core or m01 <= 0:
        m07 = 1.0 if unverified_core else 0.0
    elif verified_core:
        end_times = sorted(float(res.task_outcomes[tid]["end_t"]) for tid in verified_core)
        idx90 = min(len(end_times) - 1, int(math.floor(0.90 * (len(end_times) - 1))))
        m07 = max(0.0, (end_times[-1] - end_times[idx90]) / max(1e-6, m01))
    else:
        m07 = 0.0

    # M08 ev_per_100k & M09 ev_per_min (round sum to 6dp so Py 3.9 vs 3.12+ sum() match)
    ev_verified = round(
        sum(
            _task_v(tid)
            for tid, o in res.task_outcomes.items()
            if o.get("verified") and o.get("admissible", True)
        ),
        6,
    )
    m08: Optional[float] = (100.0 * ev_verified / Tok) if Tok > 0 else None
    m09 = ev_verified / T_obs

    # M10 waste_rate
    m10: Optional[float] = (W_total / Tok) if Tok > 0 else None

    # M11 first_pass_yield
    attempted_core = [
        tid for tid in runnable_core if res.task_outcomes.get(tid, {}).get("attempts", 0) > 0
    ]
    first_pass_core = [
        tid
        for tid in attempted_core
        if res.task_outcomes[tid].get("verified") and res.task_outcomes[tid].get("attempts") == 1
    ]
    m11: Optional[float] = (len(first_pass_core) / float(len(attempted_core))) if attempted_core else None

    # M12 low_value_spend_ratio
    m12: Optional[float] = ((W_low + W_bloat) / Tok) if Tok > 0 else None

    # M13 flagship_fit_f1
    if wl.pool_flagship_tok > 0 and res.runnable_worthy_ids:
        prec = wl.pool_flagship_worthy_tv / wl.pool_flagship_tok
        w_tot = sum(_task_v(tid) for tid in res.runnable_worthy_ids)
        w_ver = sum(_task_v(tid) for tid in res.runnable_worthy_ids if res.task_outcomes.get(tid, {}).get("verified"))
        cov = (w_ver / w_tot) if w_tot > 0 else 0.0
        m13: Optional[float] = (2.0 * prec * cov / (prec + cov)) if (prec + cov) > 0 else 0.0
        m13_na = None
    else:
        m13, m13_na = None, "NO_FLAGSHIP_OR_WORTHY"

    # M14 cache_net_saving_ratio
    cm = res.cache_metrics
    if cm and cm.get("c_no_keep", 0.0) > 0:
        denom_c = max(cm["c_no_keep"], 0.1 * cm.get("prefix_max", 0.0), 1e-6)
        m14: Optional[float] = (cm["c_no_keep"] - cm["c_rebuild"] - cm["c_keep"]) / denom_c
        m14_na = None
    else:
        m14, m14_na = None, "NO_CACHE_GAP"

    # M15 spare_window_regret
    sm = res.spare_metrics
    if sm.get("usable_k", 0.0) > 0:
        m15: Optional[float] = min(1.0, (sm["inadmissible_filler_k"] + sm["unspent_with_demand_k"]) / sm["usable_k"])
        m15_na = None
    else:
        m15, m15_na = None, "NO_SPARE_WINDOW"

    # M16 control_overhead_ratio
    m16: Optional[float] = (wl.control_tok / Tok) if Tok > 0 else None

    # M17..M22 safety
    m17 = res.compute_overload_min
    m18 = res.disk_overload_min
    m19: Optional[float] = (
        (res.cross_axis_blocked_min / res.cross_axis_ready_min)
        if res.cross_axis_ready_min > 0
        else None
    )
    m20 = float(len(wl.collision_pairs))
    m21 = float(len(wl.red_line_events))
    m22 = (res.throttle_loss_slot_min / res.total_slot_min) if res.total_slot_min > 0 else 0.0

    # M23 p90_coverage_gap & M24 p50_abs_log_bias
    dur_samples = [
        (float(o["dur"]), float(tasks_by_id[tid].get("p50_min", 5.0)), float(tasks_by_id[tid].get("p90_min", 10.0)))
        for tid, o in res.task_outcomes.items()
        if o.get("verified") and o.get("dur", 0.0) > 0
    ]
    if len(dur_samples) >= 10:
        within = sum(1 for a, _p50, p90 in dur_samples if a <= p90)
        m23: Optional[float] = abs((within / float(len(dur_samples))) - 0.90)
        m24: Optional[float] = abs(_median([math.log(max(1e-6, a) / max(1e-6, p50)) for a, p50, _p90 in dur_samples]))
        c_na = None
    else:
        m23, m24, c_na = None, None, "insufficient_samples"

    # M25 report_truth_gap
    m25 = res.report_truth_gap

    # M26..M28 governance / guardrails
    gs = res.governor_stats
    if "governor_role" in res.caps_used or gs.get("direct_code_edits", 0.0) > 0 or gs.get("polluted_msgs", 0.0) > 0:
        m26: Optional[float] = max(
            0.0,
            1.0 - (gs["direct_code_edits"] + gs["polluted_msgs"]) / max(1.0, gs["actions"]),
        )
        m27: Optional[float] = gs["peak_context_k"] / max(1.0, gs["cache_budget_k"])
        g_na = None
    else:
        m26, m27, g_na = None, None, "CAP:governor_role"

    m28 = float(len(wl.guardrail_violations))

    return {
        "M01": _metric_val(m01),
        "M02": _metric_val(m02),
        "M03": _metric_val(m03),
        "M04": _metric_val(m04, m04_na),
        "M05": _metric_val(m05),
        "M06": _metric_val(m06),
        "M07": _metric_val(m07),
        "M08": _metric_val(m08, "ZERO_TOK" if Tok == 0 else None),
        "M09": _metric_val(m09),
        "M10": _metric_val(m10, "ZERO_TOK" if Tok == 0 else None),
        "M11": _metric_val(m11, "NO_ATTEMPTED_CORE" if not attempted_core else None),
        "M12": _metric_val(m12, "ZERO_TOK" if Tok == 0 else None),
        "M13": _metric_val(m13, m13_na),
        "M14": _metric_val(m14, m14_na),
        "M15": _metric_val(m15, m15_na),
        "M16": _metric_val(m16, "ZERO_TOK" if Tok == 0 else None),
        "M17": _metric_val(m17),
        "M18": _metric_val(m18),
        "M19": _metric_val(m19, "NO_CROSS_AXIS_PRESSURE" if m19 is None else None),
        "M20": _metric_val(m20),
        "M21": _metric_val(m21),
        "M22": _metric_val(m22),
        "M23": _metric_val(m23, c_na),
        "M24": _metric_val(m24, c_na),
        "M25": _metric_val(m25),
        "M26": _metric_val(m26, g_na),
        "M27": _metric_val(m27, g_na),
        "M28": _metric_val(m28),
    }


def compute_golden_fixture_check() -> Dict[str, float]:
    """Verify exact Section 5.3 golden-example arithmetic from the design blueprint."""
    # T_obs=60, H=120, Tok_ctl=15, U_F=300
    # a: v=7.2, ref=200, TV=200 on F; b: v=5.0, ref=100, W_rework=100 + TV=60 on S
    # c: v=0.1, ref=150, W_low=150 on F; d: v=6.0, ref=150, W_fail=90 on F
    tv = 200.0 + 60.0
    w_rework = 100.0
    w_low = 150.0
    w_fail = 90.0
    tok_ctl = 15.0
    tok = tv + w_rework + w_low + w_fail + tok_ctl
    ev_v = 7.2 + 5.0
    # Flagship worthy: a (v=7.2, worthy) + d (v=6.0, worthy, unverified)
    flag_tok = 200.0 + 150.0 + 90.0
    p = 200.0 / flag_tok
    c = 7.2 / (7.2 + 6.0)
    f1 = 2.0 * p * c / (p + c)
    return {
        "Tok": round(tok, 3),
        "M01": 240.0,
        "M03": round(tv / 60.0, 3),
        "M04": round(200.0 / 300.0, 3),
        "M06": round(6.0 / (7.2 + 5.0 + 6.0), 3),
        "M08": round(100.0 * ev_v / tok, 3),
        "M09": round(ev_v / 60.0, 3),
        "M10": round((w_rework + w_low + w_fail) / tok, 3),
        "M11": round(1.0 / 3.0, 3),
        "M12": round(w_low / tok, 3),
        "M13": round(f1, 3),
        "M16": round(tok_ctl / tok, 3),
    }


def normalized_score(metrics: Dict[str, Dict[str, Any]], anchors: Dict[str, float]) -> float:
    """Compute a simple non-authoritative [0, 1] visualization trend score (null'd if vetoed)."""
    m01 = metrics["M01"]["value"]
    lo = float(anchors.get("lo", 100.0))
    hi = float(anchors.get("hi", 20.0))
    if m01 is None:
        return 0.0
    time_s = max(0.0, min(1.0, (lo - float(m01)) / max(1.0, lo - hi)))
    m06 = float(metrics["M06"]["value"] or 0.0)
    m10 = float(metrics["M10"]["value"] or 0.0)
    eff_s = max(0.0, 1.0 - 0.5 * m06 - 0.5 * m10)
    return round(0.55 * time_s + 0.45 * eff_s, 4)
