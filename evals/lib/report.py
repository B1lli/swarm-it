"""Scorecard JSON builder (swarm-it.eval.readings.v1) and Markdown renderer."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .. import SCHEMA_READINGS, SUITE_VERSION
from . import contract


def build_readings_card(
    *,
    harness: str,
    subject_version: str,
    cli_sha256: str,
    capabilities: List[str],
    arms_summary: List[Dict[str, Any]],
    readings: List[Dict[str, Any]],
    effect: Dict[str, Any],
    scenario_count: int,
    partial: bool,
    volatile: Dict[str, Any],
    regression: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    with_vetoed = any(bool(r.get("vetoes")) for r in readings if r["arm"] == "with_swarm_it")
    conserved_all = all(
        not any(v.startswith("V0:") for v in (r.get("vetoes") or []))
        for r in readings
    )
    if not conserved_all:
        verdict = "INTEGRITY_FAIL"
    elif regression and regression.get("verdict") == "REGRESSION":
        verdict = "REGRESSION"
    elif effect.get("headline") == "EFFECT_FLOOR_BREACH":
        verdict = "EFFECT_FLOOR_BREACH"
    elif with_vetoed:
        verdict = "VETOED"
    else:
        verdict = "PASS"

    core: Dict[str, Any] = {
        "schema": SCHEMA_READINGS,
        "harness": harness,
        "suite": {
            "id": "full_suite",
            "version": SUITE_VERSION,
            "scenario_count": scenario_count,
            "contract_sha256": contract.contract_sha256(),
            "partial": partial,
        },
        "subject": {
            "version": subject_version,
            "cli_sha256": cli_sha256,
            "capabilities": sorted(capabilities),
        },
        "arms": arms_summary,
        "readings": readings,
        "effect": effect,
        "regression": regression,
        "verdict": verdict,
    }
    digest = contract.sha256_canonical(core)
    core["readings_sha256"] = digest
    core["volatile"] = volatile
    return core


def render_scorecard_md(card: Dict[str, Any]) -> str:
    su = card["suite"]
    subj = card["subject"]
    eff = card["effect"]
    vol = card.get("volatile") or {}
    lines = [
        f"# Swarm-It Eval Readings Scorecard (`{subj['version']}`)",
        "",
        f"- Harness: **`{card['harness']}`** | Suite: `{su['id']}` (`{su['scenario_count']}` scenarios, partial=`{su['partial']}`) | Verdict: **`{card['verdict']}`**",
        f"- Effect headline: **`{eff['headline']}`** | `readings_sha256`: `{card['readings_sha256'][:16]}...` | Runtime: `{vol.get('runtime_sec', 0.0)}s`",
        f"- Detected capabilities ({len(subj['capabilities'])}): {', '.join(f'`{c}`' for c in subj['capabilities'])}",
        "",
        "## Arm Summary",
        "",
        "| Arm | Admissible | Speed Score | Quota Score | Assertion Pass Rate | Coverage | CAP-NA |",
        "| :--- | :---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for a in card["arms"]:
        sc = a.get("scores") or {}
        pr = f"{a['pass_rate'] * 100:.1f}%" if a.get("pass_rate") is not None else "null"
        cov = f"{a['coverage'] * 100:.1f}%" if a.get("coverage") is not None else "null"
        sp = f"{sc['speed']:.3f}" if sc.get("speed") is not None else "null"
        qt = f"{sc['quota']:.3f}" if sc.get("quota") is not None else "null"
        lines.append(
            f"| `{a['arm']}` | `{a['admissible']}` | {sp} | {qt} | {pr} | {cov} | {a.get('capability_na', 0)} |"
        )

    lines.extend(
        [
            "",
            "## With vs Without Effect Summary (`eval_sim` — no p-values by design)",
            "",
            "| Baseline | Verdict | Mean Gain `g` | Wins/N | Hostile `g` | Speedup M01 (geom) | ROI Ratio M08 (geom) |",
            "| :--- | :---: | ---: | :---: | ---: | ---: | ---: |",
        ]
    )
    for bname, comp in eff["comparisons"].items():
        sp = f"{comp['speedup_geom_m01']:.2f}x" if comp.get("speedup_geom_m01") else "-"
        rr = f"{comp['roi_ratio_geom_m08']:.2f}x" if comp.get("roi_ratio_geom_m08") else "-"
        lines.append(
            f"| `{bname}` | `{comp['verdict']}` | {comp['mean_g']:+.4f} | {comp['wins']}/{comp['n']} | {comp['hostile_g']:+.4f} | {sp} | {rr} |"
        )

    # Safety price disclosure if any baseline gained speed unsafely
    sp_rows = []
    for bname, comp in eff["comparisons"].items():
        for sr in comp.get("safety_price") or []:
            sp_rows.append(
                f"- `{bname}` on `{sr['scenario']}` ran `{sr['speed_ratio_base_over_with']}x` faster at safety cost: "
                f"collisions=`{sr['baseline_collisions']}`, overload=`{sr['baseline_overload_min']}m`"
            )
    if sp_rows:
        lines.extend(["", "### Safety Price Disclosure", "", *sp_rows])

    # Per-scenario snapshot for with_swarm_it
    lines.extend(
        [
            "",
            "## Per-Scenario Readings (`with_swarm_it`, nominal median)",
            "",
            "| ID | Name | Role | M01 (m) | M02 (m) | M08 EV/100k | M10 Waste | M16 Ctl | M20 Coll | M21 Red | Vetoes |",
            "| :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for r in card["readings"]:
        if r["arm"] != "with_swarm_it":
            continue
        m = r["metrics"]
        def _fv(k: str) -> str:
            v = m[k]["value"]
            return "-" if v is None else f"{v:.2f}"
        vt = ",".join(r["vetoes"][:2]) if r["vetoes"] else "none"
        lines.append(
            f"| `{r['scenario']}` | `{r['name']}` | `{r['role']}` | {_fv('M01')} | {_fv('M02')} | {_fv('M08')} | {_fv('M10')} | {_fv('M16')} | {_fv('M20')} | {_fv('M21')} | {vt} |"
        )

    # Any assertion failures for with_swarm_it
    fails = []
    for r in card["readings"]:
        if r["arm"] != "with_swarm_it":
            continue
        for a in r["assertions"]:
            if a["status"] == "FAIL":
                fails.append(f"- `{r['scenario']}` / `{a['id']}` (`{a['severity']}`): {a['detail']}")
    if fails:
        lines.extend(["", "## With-Arm Assertion Failures (Honest Baseline Gaps)", "", *fails])

    return "\n".join(lines) + "\n"
