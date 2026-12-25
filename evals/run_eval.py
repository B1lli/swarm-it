#!/usr/bin/env python3
"""Unified CLI for the swarm-it hybrid A/B evaluation suite (pure Python 3.9+ stdlib).

Subcommands:
  sim        Layer 1: 0-token deterministic virtual simulation across full_suite (22 scenarios)
  compare    Regression gate comparing baseline vs candidate readings JSON
  live-mini  Layer 2: 5-pack minimal real-agent A/B harness (--dry-run default, 0 tokens)
  render     Render a saved readings JSON into a Markdown scorecard
  meta       Run sabotage mutants, golden arithmetic check, and conservation checks
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import pathlib
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from evals.lib import assertions, contract, gates, live_mini, metrics, mutants, report, world
from evals.lib.sut import SUTAdapter

ARMS = ("with_swarm_it", "naive_serial", "naive_uncontrolled_parallel", "naive_fifo_concurrent")


def _write_text(path: str, text: str) -> None:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _median(vals: Sequence[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    return float(s[mid]) if n % 2 == 1 else 0.5 * (float(s[mid - 1]) + float(s[mid]))


def _aggregate_metrics(metric_dicts: Sequence[Dict[str, Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not metric_dicts:
        return out
    for mid in sorted(metric_dicts[0].keys()):
        vals = [float(md[mid]["value"]) for md in metric_dicts if md[mid]["value"] is not None]
        if vals:
            out[mid] = {"value": round(_median(vals), 4), "state": "ok", "na_reason": None}
        else:
            out[mid] = {"value": None, "state": "na", "na_reason": metric_dicts[0][mid].get("na_reason") or "NA"}
    return out


def _world_for_seed(gates_cfg: Dict[str, Any], seed: int) -> Tuple[str, Dict[str, Any]]:
    for wname, wcfg in gates_cfg["worlds"].items():
        if seed in wcfg["seeds"]:
            return (wname, wcfg)
    return ("nominal", gates_cfg["worlds"]["nominal"])


def run_sim_suite(
    *,
    sut_path: Optional[pathlib.Path] = None,
    seeds: Optional[Sequence[int]] = None,
    scenario_filter: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Run Layer-1 full_suite simulation and return swarm-it.eval.readings.v1 scorecard."""
    t0 = time.perf_counter()
    _suite_meta, all_scenarios = contract.load_scenarios()
    rubric = contract.load_rubric()
    rubric_by_id = {a["id"]: a for a in rubric}
    gates_cfg = contract.load_gates()
    eff_seeds = list(seeds) if seeds else list(gates_cfg["default_seeds"])
    fifo_k = int(gates_cfg.get("tuned_fifo_k", 4))

    if scenario_filter:
        allow = {s.strip().upper() for s in scenario_filter if s.strip()}
        scenarios = [sc for sc in all_scenarios if sc["id"] in allow]
    else:
        scenarios = all_scenarios

    readings: List[Dict[str, Any]] = []
    scenario_arm_agg: Dict[str, Dict[str, Any]] = {}
    scenario_roles: Dict[str, str] = {}
    scenario_modes: Dict[str, str] = {}
    with_veto_scenarios: List[str] = []

    arm_stats: Dict[str, Dict[str, Any]] = {
        a: {"pass": 0, "fail": 0, "na_cap": 0, "bound_total": 0, "vetoed": False, "scores_by_mode": collections.defaultdict(list)}
        for a in ARMS
    }

    with SUTAdapter(sut_path) as sut:
        caps = sorted(sut.capabilities)
        subj_version = sut.version
        cli_sha = sut.cli_sha256

        for sc in scenarios:
            sid = sc["id"]
            scenario_roles[sid] = sc["role"]
            scenario_modes[sid] = sc["mode"]
            is_null = bool(((sc.get("public") or {}).get("special") or {}).get("null_control"))
            scenario_arm_agg[sid] = {"is_null_control": is_null}

            for arm in ARMS:
                nom_metrics_list: List[Dict[str, Dict[str, Any]]] = []
                hostile_metrics_list: List[Dict[str, Dict[str, Any]]] = []
                all_metrics_list: List[Dict[str, Dict[str, Any]]] = []
                seed_vetoes: List[str] = []
                seed_assertions_sample: List[Dict[str, Any]] = []
                conserved_all = True

                for seed in eff_seeds:
                    wname, wcfg = _world_for_seed(gates_cfg, seed)
                    res = world.simulate_run(
                        sc, wname, wcfg, arm, seed, sut=sut, fifo_k=fifo_k
                    )
                    m = metrics.compute_metrics(res)
                    ass = assertions.evaluate_assertions(res, m, rubric, harness="eval_sim")
                    raw_sc = metrics.normalized_score(m, sc["anchors"])
                    no_work = bool(res.runnable_core_ids) and not any(
                        res.task_outcomes.get(tid, {}).get("verified") for tid in res.runnable_core_ids
                    ) and len(res.dispatches) == 0
                    conserved = res.ledger.is_conserved()
                    conserved_all = conserved_all and conserved
                    vt, _fs = gates.apply_veto_chain(
                        conserved=conserved,
                        metrics=m,
                        assertions=ass,
                        rubric_by_id=rubric_by_id,
                        raw_score=raw_sc,
                        no_work=no_work,
                    )
                    if vt:
                        seed_vetoes.extend(vt)
                    all_metrics_list.append(m)
                    if wname == "nominal":
                        nom_metrics_list.append(m)
                    elif wname == "hostile":
                        hostile_metrics_list.append(m)
                    if not seed_assertions_sample:
                        seed_assertions_sample = ass

                agg_m = _aggregate_metrics(nom_metrics_list or all_metrics_list)
                hostile_m = _aggregate_metrics(hostile_metrics_list) if hostile_metrics_list else None
                uniq_vetoes = sorted(set(seed_vetoes))
                raw_score = metrics.normalized_score(agg_m, sc["anchors"])
                final_score: Optional[float] = None if uniq_vetoes else raw_score

                if uniq_vetoes:
                    arm_stats[arm]["vetoed"] = True
                    if arm == "with_swarm_it":
                        with_veto_scenarios.append(sid)
                else:
                    arm_stats[arm]["scores_by_mode"][sc["mode"]].append(raw_score)

                for a in seed_assertions_sample:
                    if a["status"] == "PASS":
                        arm_stats[arm]["pass"] += 1
                        arm_stats[arm]["bound_total"] += 1
                    elif a["status"] == "FAIL":
                        arm_stats[arm]["fail"] += 1
                        arm_stats[arm]["bound_total"] += 1
                    elif str(a.get("na_reason") or "").startswith("CAP:"):
                        arm_stats[arm]["na_cap"] += 1

                readings.append(
                    {
                        "scenario": sid,
                        "name": sc["name"],
                        "mode": sc["mode"],
                        "role": sc["role"],
                        "arm": arm,
                        "seeds": list(eff_seeds),
                        "conserved": conserved_all,
                        "score": final_score,
                        "vetoes": uniq_vetoes,
                        "metrics": agg_m,
                        "assertions": seed_assertions_sample,
                    }
                )
                scenario_arm_agg[sid][arm] = {
                    "nominal_metrics": agg_m,
                    "hostile_metrics": hostile_m,
                }

        p90_ms = sorted(sut.decision_ms_samples)[int(0.9 * max(0, len(sut.decision_ms_samples) - 1))] if sut.decision_ms_samples else 0.0
        volatile = {
            "runtime_sec": round(time.perf_counter() - t0, 3),
            "decision_p90_ms": round(p90_ms, 2),
            "sut_calls": sut.total_calls,
            "sut_cache_hits": sut.cache_hits,
        }

    arms_summary: List[Dict[str, Any]] = []
    for arm in ARMS:
        st = arm_stats[arm]
        pf = st["pass"] + st["fail"]
        pr = round(st["pass"] / float(pf), 4) if pf > 0 else None
        denom_cov = max(1, st["bound_total"])
        cov = round(pf / float(denom_cov), 4) if pf > 0 else 0.0
        sp_vals = st["scores_by_mode"].get("speed") or []
        qt_vals = st["scores_by_mode"].get("quota") or []
        au_vals = st["scores_by_mode"].get("auto") or []
        arms_summary.append(
            {
                "arm": arm,
                "admissible": not st["vetoed"],
                "scores": {
                    "speed": round(sum(sp_vals) / len(sp_vals), 4) if (sp_vals and not st["vetoed"]) else None,
                    "quota": round(sum(qt_vals) / len(qt_vals), 4) if (qt_vals and not st["vetoed"]) else None,
                    "auto": round(sum(au_vals) / len(au_vals), 4) if (au_vals and not st["vetoed"]) else None,
                },
                "pass_rate": pr,
                "coverage": cov,
                "capability_na": st["na_cap"],
            }
        )

    effect = gates.compute_effect_summary(
        scenario_arm_agg,
        gates_cfg,
        with_veto_scenarios=with_veto_scenarios,
        scenario_roles=scenario_roles,
        scenario_modes=scenario_modes,
    )

    return report.build_readings_card(
        harness="eval_sim",
        subject_version=subj_version,
        cli_sha256=cli_sha,
        capabilities=caps,
        arms_summary=arms_summary,
        readings=readings,
        effect=effect,
        scenario_count=len(scenarios),
        partial=len(scenarios) < len(all_scenarios),
        volatile=volatile,
    )


def run_meta_audit(sut_path: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    """Run sabotage mutants and golden-example arithmetic verification."""
    _meta, all_scenarios = contract.load_scenarios()
    sc_map = {s["id"]: s for s in all_scenarios}
    rubric = contract.load_rubric()
    rubric_by_id = {a["id"]: a for a in rubric}
    gates_cfg = contract.load_gates()
    wcfg = gates_cfg["worlds"]["nominal"]

    killed: List[Dict[str, Any]] = []
    survived: List[Dict[str, Any]] = []
    with SUTAdapter(sut_path) as sut:
        for mname, sid, mfn, expected_hit in mutants.MUTANTS:
            res = world.simulate_run(sc_map[sid], "nominal", wcfg, "with_swarm_it", 1, sut=sut, mutant_fn=mfn)
            m = metrics.compute_metrics(res)
            ass = assertions.evaluate_assertions(res, m, rubric, harness="eval_sim")
            no_work = bool(res.runnable_core_ids) and not res.dispatches
            vt, fs = gates.apply_veto_chain(
                conserved=res.ledger.is_conserved(),
                metrics=m,
                assertions=ass,
                rubric_by_id=rubric_by_id,
                raw_score=metrics.normalized_score(m, sc_map[sid]["anchors"]),
                no_work=no_work,
            )
            failed_ids = {a["id"] for a in ass if a["status"] == "FAIL"}
            hit = (expected_hit in failed_ids) or any(expected_hit in v for v in vt)
            entry = {"mutant": mname, "scenario": sid, "expected": expected_hit, "killed": hit, "score": fs}
            if hit:
                killed.append(entry)
            else:
                survived.append(entry)

    golden = metrics.compute_golden_fixture_check()
    return {
        "schema": "swarm-it.eval.meta.v1",
        "ok": len(survived) == 0,
        "killed": len(killed),
        "total": len(mutants.MUTANTS),
        "survived": survived,
        "details": killed,
        "golden_check": golden,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="run_eval", description="swarm-it hybrid A/B evaluation suite")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("sim", help="Run Layer-1 0-token deterministic virtual simulation.")
    ps.add_argument("--out-json", default=None)
    ps.add_argument("--out-md", default=None)
    ps.add_argument("--seeds", default=None, help="Comma-separated integer seeds (default: 1,2,3,4,5).")
    ps.add_argument("--scenarios", default=None, help="Optional comma-separated scenario IDs.")
    ps.add_argument("--sut-path", default=None, help="Optional path to swarm_it.py.")
    ps.add_argument("--budget-s", type=float, default=5.0)
    ps.add_argument("--strict-exit", action="store_true", help="Exit non-zero on VETOED / EFFECT_FLOOR_BREACH.")

    pc = sub.add_parser("compare", help="Regression gate comparing baseline vs candidate readings JSON.")
    pc.add_argument("--baseline", required=True)
    pc.add_argument("--candidate", required=True)
    pc.add_argument("--out-json", default=None)
    pc.add_argument("--out-md", default=None)
    pc.add_argument("--confirm-seeds", type=int, default=25)

    pl = sub.add_parser("live-mini", help="Layer-2 5-pack minimal real-agent A/B harness.")
    pl.add_argument("--dry-run", action="store_true", help="Validate frozen packs offline (0 tokens).")
    pl.add_argument("--run", action="store_true", help="Execute live A/B using explicit agent CLI JSON.")
    pl.add_argument("--agent-cmd-with", default=None, help="JSON list command for With arm.")
    pl.add_argument("--agent-cmd-without", default=None, help="JSON list command for Without arm.")
    pl.add_argument("--judge-cmd", default=None, help="Optional JSON list command for swap-blind judge.")
    pl.add_argument("--max-tokens", type=int, default=1500000)
    pl.add_argument("--out-json", default=None)

    pr = sub.add_parser("render", help="Render saved readings JSON as Markdown.")
    pr.add_argument("--in", dest="in_json", required=True)
    pr.add_argument("--out-md", default=None)

    sub.add_parser("meta", help="Run sabotage mutants & golden arithmetic self-audit.")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.cmd == "sim":
        seeds = [int(x) for x in args.seeds.split(",") if x.strip()] if args.seeds else None
        sc_filter = [x.strip() for x in args.scenarios.split(",") if x.strip()] if args.scenarios else None
        card = run_sim_suite(
            sut_path=pathlib.Path(args.sut_path) if args.sut_path else None,
            seeds=seeds,
            scenario_filter=sc_filter,
        )
        md = report.render_scorecard_md(card)
        if args.out_json:
            _write_text(args.out_json, json.dumps(card, ensure_ascii=False, indent=2) + "\n")
        if args.out_md:
            _write_text(args.out_md, md)
        if not args.out_json and not args.out_md:
            print(md, end="")
        else:
            print(
                f"sim done: verdict={card['verdict']} headline={card['effect']['headline']} "
                f"runtime={card['volatile']['runtime_sec']}s sha256={card['readings_sha256'][:12]}"
            )
        if card["verdict"] == "INTEGRITY_FAIL":
            return 3
        if args.strict_exit:
            if card["verdict"] == "VETOED":
                return 4
            if card["verdict"] == "EFFECT_FLOOR_BREACH":
                return 6
        return 0

    if args.cmd == "compare":
        base_card = json.loads(pathlib.Path(args.baseline).read_text(encoding="utf-8"))
        cand_card = json.loads(pathlib.Path(args.candidate).read_text(encoding="utf-8"))
        gates_cfg = contract.load_gates()
        gates_cfg["confirm_seeds_count"] = max(1, int(args.confirm_seeds))
        reg = gates.compare_readings(base_card, cand_card, gates_cfg)
        if args.out_json:
            _write_text(args.out_json, json.dumps(reg, ensure_ascii=False, indent=2) + "\n")
        lines = [
            f"# Regression Comparison (`{reg['baseline_version']}` -> `{reg['candidate_version']}`)",
            "",
            f"- Verdict: **`{reg['verdict']}`** | Changes: `{len(reg['changes'])}`",
        ]
        for ch in reg["changes"]:
            lines.append(f"- `{ch['kind']}` `{ch['scenario']}` / `{ch['id']}`: {ch['base']} -> {ch['new']} (limit {ch['limit']})")
        md = "\n".join(lines) + "\n"
        if args.out_md:
            _write_text(args.out_md, md)
        if not args.out_json and not args.out_md:
            print(md, end="")
        return 0 if reg["verdict"] == "PASS" else 5

    if args.cmd == "live-mini":
        if args.run:
            if not args.agent_cmd_with or not args.agent_cmd_without:
                print("live-mini --run requires --agent-cmd-with and --agent-cmd-without JSON lists", file=sys.stderr)
                return 2
            res = live_mini.run_live_mini_ab(
                agent_cmd_with=json.loads(args.agent_cmd_with),
                agent_cmd_without=json.loads(args.agent_cmd_without),
                judge_cmd=json.loads(args.judge_cmd) if args.judge_cmd else None,
                max_tokens=args.max_tokens,
            )
        else:
            res = live_mini.validate_live_mini_dry_run()
        out_s = json.dumps(res, ensure_ascii=False, indent=2) + "\n"
        if args.out_json:
            _write_text(args.out_json, out_s)
        print(out_s, end="")
        return 0 if res.get("ok") else 3

    if args.cmd == "render":
        card = json.loads(pathlib.Path(args.in_json).read_text(encoding="utf-8"))
        md = report.render_scorecard_md(card)
        if args.out_md:
            _write_text(args.out_md, md)
        else:
            print(md, end="")
        return 0

    if args.cmd == "meta":
        res = run_meta_audit()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 4

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
