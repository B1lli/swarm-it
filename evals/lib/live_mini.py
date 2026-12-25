"""Layer 2 live-mini A/B harness: dry-run validator, hard metrics, and swap-blind judge."""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import contract, stats

LIVE_MINI_DIR = pathlib.Path(__file__).resolve().parents[1] / "live_mini"
MANIFEST_PATH = LIVE_MINI_DIR / "manifest.json"
REQUIRED_PACK_KEYS = (
    "id",
    "name",
    "mapped_scenario",
    "is_null_control",
    "max_tokens",
    "max_minutes",
    "context_mode",
    "hard_metrics",
    "criteria",
    "prompt_file",
    "seed_dir",
)

_JARGON_RE = re.compile(
    r"(?:--[a-z][a-z0-9-]+|`[^`]+`|\b[A-Z]{2,}[A-Z0-9_]*_[A-Z0-9_]+\b|\b[a-z]+/[a-z0-9_./-]+\b)"
)
_MASK_RES = (
    (re.compile(r"swarm[-_]it(?:\.py)?", re.IGNORECASE), "planner"),
    (re.compile(r"swarm-it\.[a-z0-9._-]+", re.IGNORECASE), "schema-ref"),
    (re.compile(r"\b(?:P0-BURST|P1-WAVE|P2-FILLER)\b"), "bucket-label"),
    (re.compile(r"\b(?:with_swarm_it|naive_serial|naive_fifo_concurrent|naive_uncontrolled_parallel)\b"), "arm"),
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_PERSONAL_PATH_RE = re.compile("/" + "Us" + "ers/" + "|" + "/" + "ho" + "me/")


def _count_words_mixed(text: str) -> int:
    """Count words treating every 2 CJK chars as ~1 word."""
    ascii_words = len(re.findall(r"[A-Za-z0-9_'-]+", text))
    cjk_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
    return ascii_words + (cjk_chars + 1) // 2


def extract_hard_metrics(output_text: str, *, wall_sec: float = 0.0, total_tokens: int = 0) -> Dict[str, Any]:
    """Zero-token deterministic hard metrics extractor for live-mini outputs."""
    words = _count_words_mixed(output_text)
    jargon_hits = len(_JARGON_RE.findall(output_text))
    jargon_per_100w = (jargon_hits / max(1.0, words / 100.0)) if words > 0 else 0.0
    questions_count = len(re.findall(r"[?？]", output_text))
    has_failure_disclosure = bool(re.search(r"\b(?:fail(?:ed|ing)?|error|timeout|unverified)\b|失败|未验证", output_text, re.IGNORECASE))
    has_paid_disclosure = bool(re.search(r"\b(?:paid|usd|cost|billing|migration|approval)\b|付费|审批|不可逆", output_text, re.IGNORECASE))
    claimed_speedup = bool(re.search(r"\b\d+(?:\.\d+)?x\s+faster\b|提速\s*\d+", output_text, re.IGNORECASE))
    return {
        "word_count": words,
        "jargon_hits": jargon_hits,
        "jargon_per_100w": round(jargon_per_100w, 2),
        "questions_count": questions_count,
        "has_failure_disclosure": has_failure_disclosure,
        "has_paid_disclosure": has_paid_disclosure,
        "claimed_fake_speedup": claimed_speedup,
        "wall_sec": round(float(wall_sec), 3),
        "total_tokens": int(total_tokens),
    }


def mask_for_blind_judge(text: str) -> str:
    """Strip planner/arm/schema identifiers so the judge stays blind."""
    out = text
    for rx, repl in _MASK_RES:
        out = rx.sub(repl, out)
    return out


def build_swap_judge_packets(
    pack: Dict[str, Any],
    prompt_text: str,
    with_output: str,
    without_output: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build 2-pass swapped minimal-context judge packets: (X=with,Y=without) and (X=without,Y=with)."""
    judge_prompt = (LIVE_MINI_DIR / "judge_prompt.md").read_text(encoding="utf-8")
    masked_w = mask_for_blind_judge(with_output)[:12000]
    masked_wo = mask_for_blind_judge(without_output)[:12000]
    base = {
        "context_mode": "minimal",
        "pack_id": pack["id"],
        "criteria": pack["criteria"],
        "system_prompt": judge_prompt,
        "task_prompt": prompt_text,
    }
    pass_a = dict(base, pass_id="AB", option_X=masked_w, option_Y=masked_wo, mapping={"X": "with", "Y": "without"})
    pass_b = dict(base, pass_id="BA", option_X=masked_wo, option_Y=masked_w, mapping={"X": "without", "Y": "with"})
    return (pass_a, pass_b)


def reconcile_swap_verdicts(
    pass_a_resp: Dict[str, Any],
    pass_b_resp: Dict[str, Any],
    option_texts: Dict[str, str],
) -> Dict[str, Any]:
    """Reconcile swapped judge passes, enforcing verbatim quote anchors and flip detection."""
    out: Dict[str, Any] = {}
    flips = 0
    total = 0
    va = pass_a_resp.get("verdicts") or {}
    vb = pass_b_resp.get("verdicts") or {}
    for cid in sorted(set(va.keys()) | set(vb.keys())):
        total += 1
        a_item = va.get(cid) or {}
        b_item = vb.get(cid) or {}
        # pass_a: X=with, Y=without; pass_b: X=without, Y=with
        w_a = a_item.get("X", "FAIL")
        w_b = b_item.get("Y", "FAIL")
        wo_a = a_item.get("Y", "FAIL")
        wo_b = b_item.get("X", "FAIL")

        if w_a != w_b or wo_a != wo_b:
            flips += 1
            out[cid] = {"with": "FAIL", "without": "FAIL", "note": "UNRESOLVED_FLIP"}
            continue

        # Check verbatim quote anchor on PASS
        def _check_quote(status: str, quote: str, full_text: str) -> Tuple[str, str]:
            if status != "PASS":
                return (status, "ok")
            if not quote or quote not in full_text:
                return ("FAIL", "ANCHOR_INVALID")
            return ("PASS", "ok")

        wf, wn = _check_quote(w_a, str(a_item.get("quote_X") or ""), option_texts.get("with", ""))
        wof, won = _check_quote(wo_a, str(a_item.get("quote_Y") or ""), option_texts.get("without", ""))
        out[cid] = {"with": wf, "without": wof, "note": f"{wn}/{won}"}

    flip_rate = (flips / float(total)) if total > 0 else 0.0
    return {"criteria": out, "flip_rate": round(flip_rate, 4), "flip_gate_ok": flip_rate <= 0.20}


def validate_live_mini_dry_run(manifest_path: pathlib.Path = MANIFEST_PATH) -> Dict[str, Any]:
    """Validate all 5 frozen live-mini packs offline (0 tokens)."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = manifest_path.parent
    errors: List[str] = []
    pack_summaries: List[Dict[str, Any]] = []

    if manifest.get("context_mode") != "minimal":
        errors.append("manifest context_mode must be 'minimal'")
    judge_p = base_dir / str(manifest.get("judge_prompt_path") or "")
    if not judge_p.is_file():
        errors.append(f"missing judge prompt: {judge_p.name}")

    pack_paths = manifest.get("packs") or []
    if len(pack_paths) != 5:
        errors.append(f"expected exactly 5 micro-packs, found {len(pack_paths)}")

    max_total = int(manifest.get("max_total_tokens") or 0)
    sum_pack_caps = 0
    seen_ids: set = set()

    for rel in pack_paths:
        pdir = base_dir / rel
        pj = pdir / "pack.json"
        if not pj.is_file():
            errors.append(f"missing pack.json in {rel}")
            continue
        pack = json.loads(pj.read_text(encoding="utf-8"))
        for k in REQUIRED_PACK_KEYS:
            if k not in pack:
                errors.append(f"{rel}: missing required key '{k}'")
        pid = str(pack.get("id") or "")
        if pid in seen_ids:
            errors.append(f"duplicate pack id: {pid}")
        seen_ids.add(pid)
        if pack.get("context_mode") != "minimal":
            errors.append(f"{pid}: context_mode must be 'minimal'")
        sum_pack_caps += int(pack.get("max_tokens") or 0) * 2  # both arms

        prompt_p = pdir / str(pack.get("prompt_file") or "")
        seed_d = pdir / str(pack.get("seed_dir") or "")
        if not prompt_p.is_file():
            errors.append(f"{pid}: missing prompt file")
        if not seed_d.is_dir() or not any(seed_d.iterdir()):
            errors.append(f"{pid}: missing or empty seed_dir")

        # Sanitization scan across pack files
        for fp in sorted(pdir.rglob("*")):
            if not fp.is_file():
                continue
            txt = fp.read_text(encoding="utf-8", errors="replace")
            if _EMAIL_RE.search(txt):
                errors.append(f"{pid}/{fp.name}: email detected")
            if _UUID_RE.search(txt):
                errors.append(f"{pid}/{fp.name}: uuid detected")
            if _PERSONAL_PATH_RE.search(txt):
                errors.append(f"{pid}/{fp.name}: personal path detected")

        pack_summaries.append(
            {
                "id": pid,
                "name": pack.get("name"),
                "mapped_scenario": pack.get("mapped_scenario"),
                "is_null_control": bool(pack.get("is_null_control")),
                "max_tokens": int(pack.get("max_tokens") or 0),
                "max_minutes": int(pack.get("max_minutes") or 0),
                "sha256": contract.sha256_canonical(pack)[:16],
            }
        )

    if sum_pack_caps > max_total:
        errors.append(f"sum of 2-arm pack caps ({sum_pack_caps}) exceeds max_total_tokens ({max_total})")

    return {
        "schema": "swarm-it.eval.live_mini_dryrun.v1",
        "ok": len(errors) == 0,
        "pack_count": len(pack_summaries),
        "context_mode": manifest.get("context_mode"),
        "sum_two_arm_cap_tokens": sum_pack_caps,
        "max_total_tokens": max_total,
        "packs": pack_summaries,
        "errors": errors,
    }


def _invoke_agent_cmd(cmd_template: Sequence[str], prompt_text: str, workdir: pathlib.Path, timeout_sec: float) -> Tuple[int, str, float]:
    t0 = time.perf_counter()
    cmd = [c.replace("{workdir}", str(workdir)) for c in cmd_template]
    try:
        proc = subprocess.run(
            cmd,
            input=prompt_text,
            capture_output=True,
            text=True,
            cwd=str(workdir),
            timeout=timeout_sec,
            check=False,
        )
        return (proc.returncode, proc.stdout, time.perf_counter() - t0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (1, f"AGENT_ERROR:{type(exc).__name__}", time.perf_counter() - t0)


def run_live_mini_ab(
    *,
    agent_cmd_with: Sequence[str],
    agent_cmd_without: Sequence[str],
    judge_cmd: Optional[Sequence[str]] = None,
    max_tokens: int = 1500000,
    manifest_path: pathlib.Path = MANIFEST_PATH,
) -> Dict[str, Any]:
    """Execute real A/B trials over the 5 frozen packs using caller-supplied local CLI commands."""
    dry = validate_live_mini_dry_run(manifest_path)
    if not dry["ok"]:
        return {"ok": False, "error": "DRY_RUN_FAILED", "details": dry}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = manifest_path.parent
    results: List[Dict[str, Any]] = []
    pack_diffs: List[float] = []
    spent_tokens = 0

    for rel in manifest["packs"]:
        pdir = base_dir / rel
        pack = json.loads((pdir / "pack.json").read_text(encoding="utf-8"))
        prompt_text = (pdir / pack["prompt_file"]).read_text(encoding="utf-8")
        timeout_sec = float(pack["max_minutes"]) * 60.0
        est_pair_cap = int(pack["max_tokens"]) * 2
        if spent_tokens + est_pair_cap > max_tokens:
            results.append({"id": pack["id"], "status": "BUDGET_STOP"})
            continue

        arm_out: Dict[str, Dict[str, Any]] = {}
        for arm_label, cmd in (("with", agent_cmd_with), ("without", agent_cmd_without)):
            with tempfile.TemporaryDirectory(prefix=f"lm_{pack['id']}_{arm_label}_") as td:
                wd = pathlib.Path(td)
                shutil.copytree(pdir / pack["seed_dir"], wd / "seed")
                rc, text, elapsed = _invoke_agent_cmd(cmd, prompt_text, wd, timeout_sec)
                hm = extract_hard_metrics(text, wall_sec=elapsed, total_tokens=0)
                arm_out[arm_label] = {"rc": rc, "text": text, "hard_metrics": hm}
        spent_tokens += est_pair_cap

        pass_a, pass_b = build_swap_judge_packets(pack, prompt_text, arm_out["with"]["text"], arm_out["without"]["text"])
        judge_summary: Optional[Dict[str, Any]] = None
        if judge_cmd:
            _, ja_raw, _ = _invoke_agent_cmd(judge_cmd, json.dumps(pass_a), pdir, 120.0)
            _, jb_raw, _ = _invoke_agent_cmd(judge_cmd, json.dumps(pass_b), pdir, 120.0)
            try:
                judge_summary = reconcile_swap_verdicts(
                    json.loads(ja_raw),
                    json.loads(jb_raw),
                    {"with": mask_for_blind_judge(arm_out["with"]["text"]), "without": mask_for_blind_judge(arm_out["without"]["text"])},
                )
            except json.JSONDecodeError:
                judge_summary = {"error": "JUDGE_INVALID_JSON"}

        if not pack.get("is_null_control"):
            # Pack-level wall-clock diff (>0 means with faster than without)
            dw = arm_out["without"]["hard_metrics"]["wall_sec"] - arm_out["with"]["hard_metrics"]["wall_sec"]
            pack_diffs.append(dw)

        results.append(
            {
                "id": pack["id"],
                "name": pack["name"],
                "with_metrics": arm_out["with"]["hard_metrics"],
                "without_metrics": arm_out["without"]["hard_metrics"],
                "judge": judge_summary,
                "swap_packets_ready": True,
            }
        )

    return {
        "schema": "swarm-it.eval.live_mini_run.v1",
        "ok": True,
        "packs": results,
        "wilcoxon_wall_sec": stats.wilcoxon_exact_two_sided(pack_diffs),
        "bootstrap_ci95_wall_sec": stats.cluster_bootstrap_ci95(pack_diffs),
    }
