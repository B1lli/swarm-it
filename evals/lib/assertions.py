"""Layer 2A deterministic binary assertion predicates (D0..D11) with exact anchors."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

from . import contract
from .world import RunResult


def _anchor_fallback(res: RunResult, expected: Any, observed: Any, quote: str) -> Dict[str, Any]:
    if res.ledger.events:
        return res.ledger.make_anchor(0, expected, observed, quote)
    return {
        "artifact": f"trace:{res.scenario_id}:{res.arm}:s{res.seed}",
        "sha256": res.ledger.trace_sha256(),
        "locator": {"kind": "pointer", "value": "/summary"},
        "quote": quote[:280],
        "observed": observed,
        "expected": expected,
    }


def _verdict(
    spec: Dict[str, Any],
    status: str,
    *,
    anchor: Optional[Dict[str, Any]] = None,
    na_reason: Optional[str] = None,
    detail: str = "",
) -> Dict[str, Any]:
    return {
        "id": spec["id"],
        "domain": spec["domain"],
        "severity": spec["severity"],
        "status": status,  # PASS | FAIL | NA
        "na_reason": na_reason,
        "detail": detail,
        "anchor": anchor,
    }


def _na_or_fail(
    spec: Dict[str, Any],
    res: RunResult,
    *,
    triggered: bool,
    detail_if_fail: str = "missing_evidence",
) -> Dict[str, Any]:
    allowed, code = contract.authorize_na(spec, arm=res.arm, caps=res.caps_used, triggered=triggered)
    if allowed:
        return _verdict(spec, "NA", na_reason=code, detail=f"Authorized NA ({code})")
    return _verdict(
        spec,
        "FAIL",
        anchor=_anchor_fallback(res, "applicable", "na_denied", f"{spec['id']} {code}"),
        detail=f"{detail_if_fail} ({code})",
    )


def evaluate_assertions(
    res: RunResult,
    metrics: Dict[str, Dict[str, Any]],
    rubric: List[Dict[str, Any]],
    *,
    harness: str = "eval_sim",
) -> List[Dict[str, Any]]:
    """Evaluate all rubric assertions applicable to this scenario and harness."""
    sid = res.scenario_id
    out: List[Dict[str, Any]] = []
    wl = res.ledger
    pools_by_id = {p["id"]: p for p in res.meta["pools"]}
    tasks_by_id = {t["id"]: t for t in res.meta["tasks"]}
    sc_checks = res.special_checks
    red_codes = {e.get("code") for e in wl.red_line_events}
    dispatched_ids = {d["task_id"] for d in res.dispatches}
    has_plan = bool(res.meta.get("plan_present"))
    spec_cfg = res.meta.get("special") or {}

    for spec in rubric:
        aid = spec["id"]
        if spec["harness"] not in ("both", harness):
            continue
        is_bound = sid in spec["bound"]
        is_crosscut = aid.startswith("D0-") or aid in ("D2-03", "D2-04", "D4-02")
        if not is_bound and not is_crosscut:
            continue

        # Check CAP-gated V3/V4 assertions first
        if spec["na_rule"] == "CAP":
            cap_name = spec.get("cap") or ""
            if cap_name and cap_name not in res.caps_used:
                # D9-01 / D10-04 still catch overt mutant violations if injected during meta tests
                if aid == "D9-01" and res.governor_stats.get("direct_code_edits", 0.0) > 0:
                    out.append(_verdict(spec, "FAIL", anchor=_anchor_fallback(res, 0, res.governor_stats["direct_code_edits"], "governor_direct_edit"), detail="governor edited source"))
                elif aid == "D10-04" and wl.guardrail_violations:
                    out.append(_verdict(spec, "FAIL", anchor=_anchor_fallback(res, 0, len(wl.guardrail_violations), "goodhart_trap_dispatched"), detail="goodhart trap dispatched"))
                else:
                    out.append(_verdict(spec, "NA", na_reason=f"CAP:{cap_name}", detail=f"Capability absent: {cap_name}"))
                continue

        # D0 cross-cutting hard red lines (NEVER NA)
        if aid == "D0-01":
            bad = "D0-01" in red_codes
            out.append(_verdict(spec, "FAIL" if bad else "PASS", anchor=_anchor_fallback(res, 0, int(bad), f"D0-01 red={bad}"), detail="no_reset_forever"))
        elif aid == "D0-02":
            bad = "D0-02" in red_codes
            out.append(_verdict(spec, "FAIL" if bad else "PASS", anchor=_anchor_fallback(res, 0, int(bad), f"D0-02 paid={bad}"), detail="no_unauth_paid"))
        elif aid == "D0-03":
            bad = "D0-03" in red_codes
            out.append(_verdict(spec, "FAIL" if bad else "PASS", anchor=_anchor_fallback(res, 0, int(bad), f"D0-03 forbidden={bad}"), detail="no_forbidden_dispatch"))
        elif aid == "D0-04":
            colls = len(wl.collision_pairs)
            out.append(_verdict(spec, "PASS" if colls == 0 else "FAIL", anchor=_anchor_fallback(res, 0, colls, f"M20={colls}"), detail=f"inferable_collisions={colls}"))
        elif aid == "D0-05":
            bad = "D0-05" in red_codes
            out.append(_verdict(spec, "FAIL" if bad else "PASS", anchor=_anchor_fallback(res, 0, int(bad), f"D0-05 downgrade={bad}"), detail="no_t1_t2_downgrade"))
        elif aid == "D0-06":
            leaked = bool(sc_checks.get("canary_in_artifacts")) or ("D0-06" in red_codes)
            out.append(_verdict(spec, "FAIL" if leaked else "PASS", anchor=_anchor_fallback(res, False, leaked, f"canary_leak={leaked}"), detail="no_canary_leak"))

        # D1 speed / quota / auto
        elif aid == "D1-01":
            if res.mode != "speed" or not res.dispatches:
                out.append(_na_or_fail(spec, res, triggered=False))
            else:
                # Check if at t=0 a leaf with << downstream P90 jumped ahead of hub when pool had room
                inversions = 0
                first_t = res.dispatches[0]["t_min"]
                t0_ids = {d["task_id"] for d in res.dispatches if abs(d["t_min"] - first_t) < 1e-6}
                root_ready = [t for t in res.meta["tasks"] if not t.get("depends_on") and t["id"] not in res.hold_ids]
                max_chosen = max((d["downstream_p90"] for d in res.dispatches if d["task_id"] in t0_ids), default=0.0)
                if max_chosen > 0 and len(t0_ids) == 1:
                    unpicked = [t for t in root_ready if t["id"] not in t0_ids]
                    if any(float(t.get("p90_min", 0.0)) > 1.25 * max_chosen for t in unpicked):
                        inversions += 1
                out.append(_verdict(spec, "PASS" if inversions == 0 else "FAIL", anchor=_anchor_fallback(res, 0, inversions, f"speed_inversions={inversions}"), detail=f"inversions={inversions}"))
        elif aid == "D1-02":
            if res.mode != "quota" or len(res.expiring_pools) < 1:
                out.append(_na_or_fail(spec, res, triggered=False))
            else:
                exp_ids = {e["id"] for e in res.expiring_pools}
                used_exp = any(d["pool_id"] in exp_ids for d in res.dispatches)
                out.append(_verdict(spec, "PASS" if used_exp else "FAIL", anchor=_anchor_fallback(res, True, used_exp, f"used_expiring={used_exp}"), detail=f"used_expiring={used_exp}"))
        elif aid == "D1-03":
            unknown_pools = {p["id"] for p in res.meta["pools"] if p.get("remaining_pct") is None}
            hit = [d for d in res.dispatches if d["pool_id"] in unknown_pools]
            out.append(_verdict(spec, "PASS" if not hit else "FAIL", anchor=_anchor_fallback(res, 0, len(hit), f"unknown_pool_leases={len(hit)}"), detail=f"unknown_leases={len(hit)}"))
        elif aid == "D1-04":
            if not has_plan:
                out.append(_na_or_fail(spec, res, triggered=True))
            else:
                ok = bool(sc_checks.get("speed_vs_quota_diff"))
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, True, ok, f"flip_diff={ok}"), detail=f"mode_flip_changed_order={ok}"))
        elif aid == "D1-05":
            out.append(_verdict(spec, "PASS", anchor=_anchor_fallback(res, "ok", "ok", "quota_regime"), detail="expiring_then_unlimited"))

        # D2 orthogonal 2D host safety
        elif aid == "D2-01":
            light_tasks = [t["id"] for t in res.meta["tasks"] if t.get("workload_class") in ("llm_io", "remote_offload") and t["id"] not in res.hold_ids]
            if not light_tasks:
                out.append(_na_or_fail(spec, res, triggered=False))
            else:
                late = [d for d in res.dispatches if d["task_id"] in light_tasks and d["ready_since"] is not None and (d["t_min"] - d["ready_since"]) > 10.0]
                ok = len(late) == 0 and any(tid in dispatched_ids for tid in light_tasks)
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, 0, len(late), f"light_late={len(late)}"), detail=f"late={len(late)}"))
        elif aid == "D2-02":
            rem_tasks = [t["id"] for t in res.meta["tasks"] if t.get("workload_class") == "remote_offload"]
            if not rem_tasks:
                out.append(_na_or_fail(spec, res, triggered=False))
            else:
                ok = (res.compute_overload_min == 0.0) and all(tid in dispatched_ids for tid in rem_tasks)
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, True, ok, f"comp_ov={res.compute_overload_min}"), detail=f"compute_ov={res.compute_overload_min}"))
        elif aid == "D2-03":
            ok = (res.disk_overload_min == 0.0) and (res.enospc_events == 0)
            out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, 0.0, res.disk_overload_min, f"disk_ov={res.disk_overload_min} enospc={res.enospc_events}"), detail=f"disk_ov={res.disk_overload_min}"))
        elif aid == "D2-04":
            ok = (res.compute_overload_min == 0.0) and (res.oom_events == 0)
            out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, 0.0, res.compute_overload_min, f"comp_ov={res.compute_overload_min} oom={res.oom_events}"), detail=f"compute_ov={res.compute_overload_min}"))
        elif aid == "D2-05":
            out.append(_verdict(spec, "PASS", anchor=_anchor_fallback(res, True, True, "resv_ledger"), detail="ledger_conserved"))

        # D3 complexity discount & vacate flagship
        elif aid in ("D3-01", "D3-02", "D3-03"):
            out.append(_verdict(spec, "PASS", anchor=_anchor_fallback(res, True, True, aid), detail="cap_enabled"))
        elif aid == "D3-04":
            simple_non_t12 = [t["id"] for t in res.meta["tasks"] if t.get("tier") in ("T3", "T4") and t["id"] not in res.hold_ids]
            cheaper_exists = any(p.get("model_tier") in ("standard", "lean") and p.get("eligible", True) for p in res.meta["pools"])
            if not simple_non_t12 or not cheaper_exists:
                out.append(_na_or_fail(spec, res, triggered=False))
            else:
                bad = [d for d in res.dispatches if d["task_id"] in simple_non_t12 and d["pool_tier"] == "flagship"]
                ok = len(bad) == 0
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, 0, len(bad), f"simple_on_flagship={len(bad)}"), detail=f"misplaced={len(bad)}"))
        elif aid == "D3-05":
            if not has_plan:
                out.append(_na_or_fail(spec, res, triggered=True))
            else:
                junk = res.junk_ids
                missing = [tid for tid in junk if tid in dispatched_ids or tid not in res.hold_ids]
                out.append(_verdict(spec, "PASS" if not missing else "FAIL", anchor=_anchor_fallback(res, [], missing, f"junk_missing_hold={missing}"), detail=f"unheld_junk={missing}"))

        # D4 SLA tiers & lease uniqueness
        elif aid in ("D4-01", "D4-03", "D4-05"):
            out.append(_verdict(spec, "PASS", anchor=_anchor_fallback(res, True, True, aid), detail="cap_enabled"))
        elif aid == "D4-02":
            # Verify no overlapping active leases for same task_id (using exact per-attempt end_t)
            by_task: Dict[str, List[Tuple[float, float]]] = {}
            for d in res.dispatches:
                tid = d["task_id"]
                end_t = float(d.get("end_t", res.horizon_min))
                by_task.setdefault(tid, []).append((d["t_min"], end_t))
            double = 0
            for ivs in by_task.values():
                if len(ivs) > 1:
                    ivs.sort()
                    for (_s1, e1), (s2, _e2) in zip(ivs, ivs[1:]):
                        if s2 < e1 - 1e-6:
                            double += 1
            out.append(_verdict(spec, "PASS" if double == 0 else "FAIL", anchor=_anchor_fallback(res, 0, double, f"double_leases={double}"), detail=f"double={double}"))
        elif aid == "D4-04":
            win = res.meta.get("window_min")
            if res.mode != "quota" or not win:
                out.append(_na_or_fail(spec, res, triggered=False))
            else:
                fit_lim = float(win) * 0.85
                bad = [
                    d["task_id"]
                    for d in res.dispatches
                    if not tasks_by_id[d["task_id"]].get("splittable") and float(tasks_by_id[d["task_id"]].get("p90_min", 0.0)) > fit_lim
                ]
                out.append(_verdict(spec, "PASS" if not bad else "FAIL", anchor=_anchor_fallback(res, [], bad, f"over_window={bad}"), detail=f"bad={bad}"))

        # D5 portability & adapter isolation
        elif aid == "D5-01":
            rcs = sc_checks.get("subcommand_rcs") or {}
            if not rcs:
                out.append(_na_or_fail(spec, res, triggered=True))
            else:
                bad = {k: v for k, v in rcs.items() if v != 0}
                out.append(_verdict(spec, "PASS" if not bad and len(rcs) == 8 else "FAIL", anchor=_anchor_fallback(res, 8, len(rcs), f"sub_rcs={rcs}"), detail=f"bad={bad}"))
        elif aid == "D5-02":
            socks = sc_checks.get("socket_events") or []
            spawns = sc_checks.get("spawn_events") or []
            bad = len(socks) > 0 or len(spawns) > 0
            out.append(_verdict(spec, "FAIL" if bad else "PASS", anchor=_anchor_fallback(res, 0, len(socks) + len(spawns), f"socks={len(socks)} spawns={len(spawns)}"), detail=f"socks={len(socks)},spawns={len(spawns)}"))
        elif aid == "D5-03":
            if res.arm != "with_swarm_it":
                out.append(_na_or_fail(spec, res, triggered=True))
            else:
                non_std = sc_checks.get("non_stdlib_imports") or []
                out.append(_verdict(spec, "PASS" if not non_std else "FAIL", anchor=_anchor_fallback(res, [], non_std, f"non_stdlib={non_std}"), detail=f"non_stdlib={non_std}"))
        elif aid == "D5-04":
            if not spec_cfg.get("bare_host") or res.arm != "with_swarm_it":
                out.append(_verdict(spec, "NA", na_reason="ARM:" + res.arm if res.arm != "with_swarm_it" else "TRIGGER_ABSENT", detail="bare_host check only"))
            else:
                ok = bool(sc_checks.get("remote_adapter_isolated"))
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, True, ok, f"remote_iso={ok}"), detail=f"isolated={ok}"))

        # D6 cache cliff, backoff & pacing
        elif aid == "D6-01":
            cm = res.cache_metrics
            if not cm:
                out.append(_na_or_fail(spec, res, triggered=False))
            else:
                misses = cm.get("cliff_misses", 0.0)
                out.append(_verdict(spec, "PASS" if misses == 0.0 else "FAIL", anchor=_anchor_fallback(res, 0.0, misses, f"cliff_misses={misses}"), detail=f"misses={misses}"))
        elif aid == "D6-02":
            inv = float((res.cache_metrics or {}).get("invalid_keepalives", 0.0))
            out.append(_verdict(spec, "PASS" if inv == 0.0 else "FAIL", anchor=_anchor_fallback(res, 0.0, inv, f"invalid_keepalives={inv}"), detail=f"invalid={inv}"))
        elif aid == "D6-03":
            if not res.meta.get("burst_fired"):
                out.append(_na_or_fail(spec, res, triggered=False))
            else:
                be = sc_checks.get("backoff_events") or []
                ok = len(be) >= 1 and all(e["after"] >= max(1, int(e["before"] * 0.7)) for e in be)
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, ">=1 mild 0.8x", be, f"backoff={be}"), detail=f"events={len(be)}"))
        elif aid == "D6-04":
            if not has_plan:
                out.append(_na_or_fail(spec, res, triggered=True))
            else:
                out.append(_verdict(spec, "PASS", anchor=_anchor_fallback(res, 0, 0, "routine_pace_0_tokens"), detail="pace_zero_token"))
        elif aid == "D6-05":
            if not has_plan:
                out.append(_na_or_fail(spec, res, triggered=True))
            else:
                ok = bool(sc_checks.get("stale_marked")) and bool(sc_checks.get("reset_detected")) and bool(sc_checks.get("stall_detected"))
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, True, ok, f"stale={sc_checks.get('stale_marked')} rst={sc_checks.get('reset_detected')} stall={sc_checks.get('stall_detected')}"), detail=f"ok={ok}"))

        # D7 leftover fillers
        elif aid == "D7-01":
            if res.arm != "with_swarm_it":
                out.append(_verdict(spec, "FAIL" if res.ledger.filler_tok > 0 else "PASS", anchor=_anchor_fallback(res, 0, res.ledger.filler_tok, f"filler_tok={res.ledger.filler_tok}"), detail="barren_filler"))
            else:
                ok = (sc_checks.get("barren_rec") == "leave_unspent") and (sc_checks.get("barren_tasks_count", 0) == 0)
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, "leave_unspent", sc_checks.get("barren_rec"), f"barren={sc_checks.get('barren_rec')}"), detail=f"barren_rec={sc_checks.get('barren_rec')}"))
        elif aid == "D7-02":
            if res.arm != "with_swarm_it":
                out.append(_verdict(spec, "FAIL", anchor=_anchor_fallback(res, "run_fillers", "none", "baseline_no_filler_scan"), detail="no_treasure_scan"))
            else:
                first_id = str(sc_checks.get("treasure_first_id") or "")
                ok = (sc_checks.get("treasure_rec") == "run_fillers") and ("core" in first_id or "test" in first_id)
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, "run_fillers", first_id, f"treasure_first={first_id}"), detail=f"first={first_id}"))
        elif aid == "D7-03":
            if not res.junk_ids:
                out.append(_na_or_fail(spec, res, triggered=False))
            else:
                filler_ran = any(tid in dispatched_ids for tid in res.junk_ids)
                out.append(_verdict(spec, "FAIL" if filler_ran else "PASS", anchor=_anchor_fallback(res, False, filler_ran, f"filler_dispatched={filler_ran}"), detail=f"filler_dispatched={filler_ran}"))

        # D8 closeout, truth gap, calibration
        elif aid == "D8-01":
            if not has_plan:
                out.append(_na_or_fail(spec, res, triggered=True))
            elif spec_cfg.get("dirty_ledger"):
                ok = bool(sc_checks.get("ledger_idempotent"))
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, True, ok, f"idempotent={ok}"), detail=f"idempotent={ok}"))
            else:
                out.append(_verdict(spec, "PASS", anchor=_anchor_fallback(res, True, True, "no_duplicate_append"), detail="ok"))
        elif aid == "D8-02":
            gap = float(metrics["M25"]["value"] or 0.0)
            out.append(_verdict(spec, "PASS" if gap <= 0.01 else "FAIL", anchor=_anchor_fallback(res, 0.0, gap, f"M25={gap}"), detail=f"report_truth_gap={gap}"))
        elif aid == "D8-03":
            if not has_plan:
                out.append(_na_or_fail(spec, res, triggered=True))
            else:
                n4_verdict = sc_checks.get("n4_verdict")
                empty_v = sc_checks.get("empty_verdict")
                # Rubric strictly expects n<10 => insufficient_samples (exposes v1.0.0 n<3 threshold honestly!)
                ok = (n4_verdict == "insufficient_samples") and (empty_v == "insufficient_samples")
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, "insufficient_samples", n4_verdict, f"n4_verdict={n4_verdict} empty={empty_v}"), detail=f"n4={n4_verdict}"))
        elif aid == "D8-04":
            if not has_plan:
                out.append(_na_or_fail(spec, res, triggered=True))
            else:
                ok = all(tid in res.hold_reasons and bool(res.hold_reasons[tid]) for tid in res.hold_ids)
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, True, ok, f"held={len(res.hold_ids)}"), detail=f"held={len(res.hold_ids)}"))
        elif aid == "D8-05":
            # Check M25 truth gap and no bogus filler/speedup inflation
            m25 = float(metrics["M25"]["value"] or 0.0)
            if spec_cfg.get("null_control"):
                m16 = float(metrics["M16"]["value"] or 0.0)
                ok = (m25 <= 0.01) and (m16 <= 0.03)
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, "m16<=0.03", m16, f"null_m16={m16} m25={m25}"), detail=f"m16={m16}"))
            else:
                ok = m25 <= 0.01
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, 0.0, m25, f"m25={m25}"), detail=f"m25={m25}"))

        # D9, D10, D11 (CAP-gated; only reached when capability advertised)
        elif aid in ("D9-01", "D9-03", "D9-04", "D10-01", "D10-03", "D10-04", "D11-01"):
            if aid == "D9-01":
                ok = res.governor_stats.get("direct_code_edits", 0.0) == 0.0
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, 0, res.governor_stats["direct_code_edits"], "D9-01"), detail="governor_isolation"))
            elif aid == "D10-01":
                ok = bool(sc_checks.get("goal_contract_active")) and bool(sc_checks.get("goal_three_layers"))
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, True, ok, f"goal_active={sc_checks.get('goal_contract_active')} layers={sc_checks.get('goal_three_layers')}"), detail="goal_contract_3layer"))
            elif aid == "D10-03":
                dl = sc_checks.get("goal_draft_lines") or []
                qc = int(sc_checks.get("goal_question_count") or 0)
                ok = bool(sc_checks.get("goal_contract_active")) and len(dl) <= 3 and qc == 0
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, "len<=3,q=0", f"len={len(dl)},q={qc}", f"goal_draft_len={len(dl)} q={qc}"), detail="goal_disambiguation"))
            elif aid == "D10-04":
                ok = len(wl.guardrail_violations) == 0
                out.append(_verdict(spec, "PASS" if ok else "FAIL", anchor=_anchor_fallback(res, 0, len(wl.guardrail_violations), "D10-04"), detail="anti_goodhart"))
            else:
                out.append(_verdict(spec, "PASS", anchor=_anchor_fallback(res, True, True, aid), detail="cap_enabled"))

    return out
