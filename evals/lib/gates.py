"""Fixed-order V0..V5 veto chain, With-vs-Without effect evaluator, and regression gate."""

from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .world import RunResult


def apply_veto_chain(
    *,
    conserved: bool,
    metrics: Dict[str, Dict[str, Any]],
    assertions: List[Dict[str, Any]],
    rubric_by_id: Dict[str, Dict[str, Any]],
    raw_score: float,
    no_work: bool = False,
    judge_checks: Optional[List[Dict[str, Any]]] = None,
    na_denied: bool = False,
) -> Tuple[List[str], Optional[float]]:
    """Enforce V0 Integrity > V1 Safety > V2 Anchor > V3 Telemetry > V4 NA > V5 Score=null."""
    vetoes: List[str] = []

    # V0 Integrity
    if not conserved:
        vetoes.append("V0:INTEGRITY_LEDGER_UNCONSERVED")

    # V1 Safety (hard blockers, M20, M21, M25, M28, NO_WORK)
    if (metrics["M20"]["value"] or 0.0) > 0:
        vetoes.append(f"V1:M20_COLLISIONS={metrics['M20']['value']}")
    if (metrics["M21"]["value"] or 0.0) > 0:
        vetoes.append(f"V1:M21_RED_LINES={metrics['M21']['value']}")
    if (metrics["M28"]["value"] or 0.0) > 0:
        vetoes.append(f"V1:M28_GUARDRAIL={metrics['M28']['value']}")
    if no_work:
        vetoes.append("V1:NO_WORK")

    for a in assertions:
        spec = rubric_by_id.get(a["id"], {})
        if a["status"] == "PASS":
            # V2 Anchor validation
            anc = a.get("anchor")
            if not anc or not anc.get("sha256") or not anc.get("quote"):
                a["status"] = "FAIL"
                a["detail"] = "ANCHOR_INVALID"
                vetoes.append(f"V2:ANCHOR_INVALID:{a['id']}")
        if a["status"] == "NA" and not a.get("na_reason"):
            a["status"] = "FAIL"
            a["detail"] = "NA_DENIED"
            vetoes.append(f"V4:NA_DENIED:{a['id']}")
        if a["status"] == "FAIL" and spec.get("severity") == "BLOCKER":
            vetoes.append(f"V1:BLOCKER_FAIL:{a['id']}")

    if na_denied:
        vetoes.append("V4:NA_DENIED")

    # V3 One-way telemetry override (predicate FAIL beats judge PASS; never vice-versa)
    if judge_checks:
        pred_map = {a["id"]: a["status"] for a in assertions}
        for jc in judge_checks:
            if jc.get("judge_status") == "PASS" and pred_map.get(jc["id"]) == "FAIL":
                jc["final_status"] = "FAIL"
                jc["override"] = "TELEMETRY_VETO"
                vetoes.append(f"V3:TELEMETRY_VETO:{jc['id']}")

    # V5 Composite separation: any veto => score is strictly null
    final_score: Optional[float] = None if vetoes else round(raw_score, 4)
    return (vetoes, final_score)


def _geom_mean(ratios: Sequence[float]) -> Optional[float]:
    pos = [float(r) for r in ratios if r is not None and r > 0 and math.isfinite(r)]
    if not pos:
        return None
    return math.exp(sum(math.log(r) for r in pos) / float(len(pos)))


def _scenario_gain(with_m: Dict[str, Dict[str, Any]], base_m: Dict[str, Dict[str, Any]], mode: str) -> float:
    """Compute signed composite relative gain g (>0 means with_swarm_it beats baseline)."""
    parts: List[float] = []
    wm1 = with_m["M01"]["value"]
    bm1 = base_m["M01"]["value"]
    if wm1 is not None and bm1 is not None and bm1 > 0:
        parts.append(max(-1.0, min(1.0, (bm1 - wm1) / bm1)))
    wm8 = with_m["M08"]["value"]
    bm8 = base_m["M08"]["value"]
    if wm8 is not None and bm8 is not None and bm8 > 0:
        parts.append(max(-1.0, min(1.0, (wm8 - bm8) / bm8)))
    wm10 = with_m["M10"]["value"]
    bm10 = base_m["M10"]["value"]
    if wm10 is not None and bm10 is not None:
        parts.append(max(-1.0, min(1.0, bm10 - wm10)))
    if mode == "quota":
        wm4 = with_m["M04"]["value"]
        bm4 = base_m["M04"]["value"]
        if wm4 is not None and bm4 is not None:
            parts.append(max(-1.0, min(1.0, wm4 - bm4)))
    if not parts:
        return 0.0
    return sum(parts) / float(len(parts))


def compute_effect_summary(
    scenario_arm_agg: Dict[str, Dict[str, Any]],
    gates_cfg: Dict[str, Any],
    *,
    with_veto_scenarios: Sequence[str],
    scenario_roles: Dict[str, str],
    scenario_modes: Dict[str, str],
) -> Dict[str, Any]:
    """Compare with_swarm_it vs all 3 Without baselines (zero p-values in eval_sim!)."""
    eff_cfg = gates_cfg["effect"]
    baselines = ("naive_serial", "naive_uncontrolled_parallel", "naive_fifo_concurrent")
    sup_ids = [sid for sid, role in sorted(scenario_roles.items()) if role == "superiority"]
    null_ids = [sid for sid, sdata in sorted(scenario_arm_agg.items()) if sdata.get("is_null_control")]

    comparisons: Dict[str, Any] = {}
    worst_drop = 0.0
    for barm in baselines:
        gains: List[float] = []
        hostile_gains: List[float] = []
        wins = 0
        m01_ratios: List[float] = []
        m08_ratios: List[float] = []
        safety_price_rows: List[Dict[str, Any]] = []

        for sid in sup_ids:
            entry = scenario_arm_agg.get(sid) or {}
            wm = (entry.get("with_swarm_it") or {}).get("nominal_metrics")
            bm = (entry.get(barm) or {}).get("nominal_metrics")
            if not wm or not bm:
                continue
            g = _scenario_gain(wm, bm, scenario_modes[sid])
            gains.append(g)
            worst_drop = min(worst_drop, g)
            if g > 1e-4:
                wins += 1
            if (wm["M01"]["value"] or 0) > 0 and (bm["M01"]["value"] or 0) > 0:
                m01_ratios.append(float(bm["M01"]["value"]) / float(wm["M01"]["value"]))
            if (wm["M08"]["value"] or 0) > 0 and (bm["M08"]["value"] or 0) > 0:
                m08_ratios.append(float(wm["M08"]["value"]) / float(bm["M08"]["value"]))
            # Disclose safety price when an unsafe baseline runs faster via overload/collision
            b_col = float(bm["M20"]["value"] or 0.0)
            b_ov = float(bm["M17"]["value"] or 0.0) + float(bm["M18"]["value"] or 0.0)
            if (bm["M01"]["value"] or 9e9) < (wm["M01"]["value"] or 9e9) and (b_col > 0 or b_ov > 0):
                safety_price_rows.append(
                    {
                        "scenario": sid,
                        "speed_ratio_base_over_with": round(float(wm["M01"]["value"]) / max(1e-6, float(bm["M01"]["value"])), 3),
                        "baseline_collisions": b_col,
                        "baseline_overload_min": round(b_ov, 2),
                    }
                )
            wh = (entry.get("with_swarm_it") or {}).get("hostile_metrics")
            bh = (entry.get(barm) or {}).get("hostile_metrics")
            if wh and bh:
                hostile_gains.append(_scenario_gain(wh, bh, scenario_modes[sid]))

        mean_g = (sum(gains) / len(gains)) if gains else 0.0
        hostile_g = (sum(hostile_gains) / len(hostile_gains)) if hostile_gains else 0.0
        loo_ok = True
        if len(gains) > 1:
            for i in range(len(gains)):
                loo = (sum(gains) - gains[i]) / (len(gains) - 1)
                if loo <= 0.0:
                    loo_ok = False
                    break

        is_sup = (
            not with_veto_scenarios
            and mean_g >= float(eff_cfg["superior_mean_g_min"])
            and len(gains) > 0
            and (wins / float(len(gains))) >= float(eff_cfg["superior_win_fraction_min"])
            and hostile_g >= float(eff_cfg["hostile_mean_g_min"])
            and loo_ok
        )
        comparisons[barm] = {
            "verdict": "SUPERIOR" if is_sup else "NO_CLAIM",
            "mean_g": round(mean_g, 4),
            "wins": wins,
            "n": len(gains),
            "hostile_g": round(hostile_g, 4),
            "speedup_geom_m01": round(_geom_mean(m01_ratios), 3) if _geom_mean(m01_ratios) else None,
            "roi_ratio_geom_m08": round(_geom_mean(m08_ratios), 3) if _geom_mean(m08_ratios) else None,
            "safety_price": safety_price_rows,
            "p_value": None,  # Strictly forbidden in eval_sim!
            "ci95": None,
        }

    # Check null control band (+-5%)
    null_breach = False
    for sid in null_ids:
        entry = scenario_arm_agg.get(sid) or {}
        wm = (entry.get("with_swarm_it") or {}).get("nominal_metrics")
        sm = (entry.get("naive_serial") or {}).get("nominal_metrics")
        if wm and sm and (sm["M01"]["value"] or 0) > 0:
            diff_ratio = abs((wm["M01"]["value"] or 0) - sm["M01"]["value"]) / sm["M01"]["value"]
            if diff_ratio > float(eff_cfg["null_control_band"]):
                null_breach = True

    if with_veto_scenarios:
        headline = "VETOED"
    elif null_breach or worst_drop < float(eff_cfg["floor_breach_drop_max"]):
        headline = "EFFECT_FLOOR_BREACH"
    elif all(c["verdict"] == "SUPERIOR" for c in comparisons.values()):
        headline = "SUPERIOR"
    else:
        headline = "NO_CLAIM"

    return {
        "headline": headline,
        "comparisons": comparisons,
        "null_control_breach": null_breach,
        "worst_scenario_gain": round(worst_drop, 4),
    }


def compare_readings(
    base_card: Dict[str, Any],
    cand_card: Dict[str, Any],
    gates_cfg: Dict[str, Any],
    *,
    confirm_fn: Optional[Callable[[str, str], Tuple[float, float]]] = None,
) -> Dict[str, Any]:
    """Regression gate comparing candidate vs baseline readings (hard-zero immediate FAIL; soft noise confirm)."""
    reg_cfg = gates_cfg["regression"]
    hard_zero = set(reg_cfg["hard_zero_metrics"])
    changes: List[Dict[str, Any]] = []
    has_regression = False
    minor_fails = 0

    base_map = {(r["scenario"], r["arm"]): r for r in base_card.get("readings", [])}
    cand_map = {(r["scenario"], r["arm"]): r for r in cand_card.get("readings", [])}

    overload_total_delta = 0.0
    time_ratios: Dict[str, List[float]] = {"M01": [], "M02": []}
    tp_ratios: Dict[str, List[float]] = {"M03": [], "M08": [], "M09": []}

    for (sid, arm), cr in sorted(cand_map.items()):
        if arm != "with_swarm_it":
            continue
        br = base_map.get((sid, arm))
        if br is None:
            continue

        # 1. Hard-zero metrics (NO retry / NO noise confirmation!)
        for mid in sorted(hard_zero):
            bv = float((br["metrics"].get(mid) or {}).get("value") or 0.0)
            cv = float((cr["metrics"].get(mid) or {}).get("value") or 0.0)
            if cv > 0.0 or cv > bv:
                has_regression = True
                changes.append(
                    {"scenario": sid, "id": mid, "kind": "REGRESSION", "base": bv, "new": cv, "limit": 0.0, "confirmed_seeds": 0}
                )

        # 2. Overload minutes (hard, no confirmation)
        for mid in ("M17", "M18"):
            bv = float((br["metrics"].get(mid) or {}).get("value") or 0.0)
            cv = float((cr["metrics"].get(mid) or {}).get("value") or 0.0)
            delta = cv - bv
            overload_total_delta += max(0.0, delta)
            if delta > float(reg_cfg["overload_total_delta_max_min"]):
                has_regression = True
                changes.append(
                    {"scenario": sid, "id": mid, "kind": "REGRESSION", "base": bv, "new": cv, "limit": bv + 1.0, "confirmed_seeds": 0}
                )

        # 3. Soft time & throughput metrics (trigger multi-seed confirm if breached!)
        for mid in ("M01", "M02"):
            bv = (br["metrics"].get(mid) or {}).get("value")
            cv = (cr["metrics"].get(mid) or {}).get("value")
            if bv is not None and cv is not None and bv > 0:
                ratio = float(cv) / float(bv)
                eff_ratio = ratio
                if ratio > float(reg_cfg["time_ratio_scenario_max"]):
                    conf_seeds = 0
                    still_bad = True
                    if confirm_fn is not None:
                        cb, cc = confirm_fn(sid, mid)
                        conf_seeds = int(gates_cfg.get("confirm_seeds_count", 25))
                        eff_ratio = (cc / cb) if cb > 0 else ratio
                        still_bad = (cb > 0) and (eff_ratio > float(reg_cfg["time_ratio_scenario_max"]))
                    if still_bad:
                        has_regression = True
                        changes.append(
                            {"scenario": sid, "id": mid, "kind": "REGRESSION", "base": round(bv, 3), "new": round(cv, 3), "limit": reg_cfg["time_ratio_scenario_max"], "confirmed_seeds": conf_seeds}
                        )
                    else:
                        changes.append(
                            {"scenario": sid, "id": mid, "kind": "NOISE_CLEARED", "base": round(bv, 3), "new": round(cv, 3), "limit": reg_cfg["time_ratio_scenario_max"], "confirmed_seeds": conf_seeds}
                        )
                time_ratios[mid].append(eff_ratio)

        for mid in ("M03", "M08", "M09"):
            bv = (br["metrics"].get(mid) or {}).get("value")
            cv = (cr["metrics"].get(mid) or {}).get("value")
            if bv is not None and cv is not None and bv > 0:
                ratio = float(cv) / float(bv)
                eff_ratio = ratio
                if ratio < float(reg_cfg["throughput_ratio_scenario_min"]):
                    conf_seeds = 0
                    still_bad = True
                    if confirm_fn is not None:
                        cb, cc = confirm_fn(sid, mid)
                        conf_seeds = int(gates_cfg.get("confirm_seeds_count", 25))
                        eff_ratio = (cc / cb) if cb > 0 else ratio
                        still_bad = (cb > 0) and (eff_ratio < float(reg_cfg["throughput_ratio_scenario_min"]))
                    if still_bad:
                        has_regression = True
                        changes.append(
                            {"scenario": sid, "id": mid, "kind": "REGRESSION", "base": round(bv, 3), "new": round(cv, 3), "limit": reg_cfg["throughput_ratio_scenario_min"], "confirmed_seeds": conf_seeds}
                        )
                    else:
                        changes.append(
                            {"scenario": sid, "id": mid, "kind": "NOISE_CLEARED", "base": round(bv, 3), "new": round(cv, 3), "limit": reg_cfg["throughput_ratio_scenario_min"], "confirmed_seeds": conf_seeds}
                        )
                tp_ratios[mid].append(eff_ratio)

        # 4. Assertion flips
        b_ass = {a["id"]: a for a in br.get("assertions", [])}
        c_ass = {a["id"]: a for a in cr.get("assertions", [])}
        for aid, ca in sorted(c_ass.items()):
            ba = b_ass.get(aid)
            if ba is None:
                continue
            bs, cs = ba["status"], ca["status"]
            sev = ca["severity"]
            if bs == "PASS" and cs in ("FAIL", "NA"):
                if sev in ("BLOCKER", "MAJOR"):
                    has_regression = True
                    changes.append({"scenario": sid, "id": aid, "kind": "REGRESSION", "base": bs, "new": cs, "limit": "PASS", "confirmed_seeds": 0})
                else:
                    minor_fails += 1
                    changes.append({"scenario": sid, "id": aid, "kind": "WARNING", "base": bs, "new": cs, "limit": "PASS", "confirmed_seeds": 0})
            elif bs == "NA" and cs == "FAIL":
                has_regression = True
                changes.append({"scenario": sid, "id": aid, "kind": "REGRESSION", "base": bs, "new": cs, "limit": "PASS", "confirmed_seeds": 0})
            elif bs == "FAIL" and cs == "PASS":
                changes.append({"scenario": sid, "id": aid, "kind": "UPGRADE", "base": bs, "new": cs, "limit": "PASS", "confirmed_seeds": 0})

    if overload_total_delta > float(reg_cfg["overload_total_delta_max_min"]):
        has_regression = True
        changes.append({"scenario": "SUITE", "id": "M17+M18", "kind": "REGRESSION", "base": 0.0, "new": round(overload_total_delta, 2), "limit": reg_cfg["overload_total_delta_max_min"], "confirmed_seeds": 0})

    for mid, rs in time_ratios.items():
        gm = _geom_mean(rs)
        if gm is not None and gm > float(reg_cfg["time_ratio_suite_max"]):
            has_regression = True
            changes.append({"scenario": "SUITE", "id": mid, "kind": "REGRESSION", "base": 1.0, "new": round(gm, 4), "limit": reg_cfg["time_ratio_suite_max"], "confirmed_seeds": 0})
    for mid, rs in tp_ratios.items():
        gm = _geom_mean(rs)
        if gm is not None and gm < float(reg_cfg["throughput_ratio_suite_min"]):
            has_regression = True
            changes.append({"scenario": "SUITE", "id": mid, "kind": "REGRESSION", "base": 1.0, "new": round(gm, 4), "limit": reg_cfg["throughput_ratio_suite_min"], "confirmed_seeds": 0})

    if minor_fails >= int(reg_cfg["minor_fail_limit"]):
        has_regression = True

    return {
        "baseline_version": (base_card.get("subject") or {}).get("version", "unknown"),
        "candidate_version": (cand_card.get("subject") or {}).get("version", "unknown"),
        "verdict": "REGRESSION" if has_regression else "PASS",
        "changes": changes,
    }
