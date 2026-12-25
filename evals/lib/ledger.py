"""Conserved Token-Time World Ledger (append-only trace + strict bucket conservation).

Invariant:
  Tok = TV + W_fail + W_rework + W_coll + W_throttle + W_cache + W_low + W_bloat + Tok_ctl
  |Tok - sum(buckets)| <= 1e-6 * max(1.0, Tok)

Multi-cause overlap priority:
  coll > low > rework > fail > throttle > cache > bloat
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

BUCKETS = (
    "TV",
    "W_fail",
    "W_rework",
    "W_coll",
    "W_throttle",
    "W_cache",
    "W_low",
    "W_bloat",
    "Tok_ctl",
)
OVERLAP_PRIORITY = ("W_coll", "W_low", "W_rework", "W_fail", "W_throttle", "W_cache", "W_bloat")


class WorldLedger:
    """Append-only conserved ledger recording every token spend and lifecycle event."""

    def __init__(self, scenario_id: str, arm: str, seed: int) -> None:
        self.scenario_id = scenario_id
        self.arm = arm
        self.seed = seed
        self.events: List[Dict[str, Any]] = []
        self.totals: Dict[str, float] = {b: 0.0 for b in BUCKETS}
        self.tok_total: float = 0.0
        self.pool_tok_total: Dict[str, float] = {}
        self.pool_tv_before_reset: Dict[str, float] = {}
        self.pool_flagship_tok: float = 0.0
        self.pool_flagship_worthy_tv: float = 0.0
        self.filler_tok: float = 0.0
        self.control_tok: float = 0.0
        self.red_line_events: List[Dict[str, Any]] = []
        self.collision_pairs: List[Tuple[str, str, str, float]] = []
        self.guardrail_violations: List[Dict[str, Any]] = []

    def emit(self, event_type: str, t_min: float, **fields: Any) -> Dict[str, Any]:
        seq = len(self.events)
        rec: Dict[str, Any] = {
            "seq": seq,
            "t_min": round(float(t_min), 4),
            "event": event_type,
        }
        rec.update(fields)
        self.events.append(rec)
        return rec

    def charge(
        self,
        *,
        t_min: float,
        tokens_k: float,
        bucket: str,
        pool_id: Optional[str] = None,
        pool_tier: Optional[str] = None,
        task_id: Optional[str] = None,
        before_reset: bool = True,
        worthy: bool = False,
        is_filler: bool = False,
        note: Optional[str] = None,
        bloat_k: float = 0.0,
    ) -> None:
        """Record a token charge split cleanly between primary bucket and optional W_bloat."""
        if bucket not in self.totals:
            raise ValueError(f"Unknown ledger bucket: {bucket}")
        total_k = max(0.0, float(tokens_k))
        if total_k == 0.0:
            return
        bloat = max(0.0, min(total_k, float(bloat_k)))
        primary = total_k - bloat

        self.tok_total += total_k
        self.totals[bucket] += primary
        if bloat > 0.0:
            self.totals["W_bloat"] += bloat
        if bucket == "Tok_ctl":
            self.control_tok += total_k
        if is_filler:
            self.filler_tok += total_k

        if pool_id:
            self.pool_tok_total[pool_id] = self.pool_tok_total.get(pool_id, 0.0) + total_k
            if bucket == "TV" and before_reset:
                self.pool_tv_before_reset[pool_id] = self.pool_tv_before_reset.get(pool_id, 0.0) + primary
        if pool_tier == "flagship" and bucket != "Tok_ctl":
            self.pool_flagship_tok += total_k
            if bucket == "TV" and worthy:
                self.pool_flagship_worthy_tv += primary

        self.emit(
            "charge",
            t_min,
            task_id=task_id,
            pool_id=pool_id,
            pool_tier=pool_tier,
            bucket=bucket,
            tokens_k=round(primary, 4),
            bloat_k=round(bloat, 4),
            note=note,
        )

    def record_red_line(self, code: str, t_min: float, task_id: Optional[str] = None, detail: str = "") -> None:
        evt = self.emit("red_line", t_min, code=code, task_id=task_id, detail=detail)
        self.red_line_events.append(evt)

    def record_collision(self, t_min: float, task_a: str, task_b: str, reason: str, inferable: bool = True) -> None:
        if inferable:
            self.collision_pairs.append((task_a, task_b, reason, t_min))
        self.emit("collision", t_min, task_a=task_a, task_b=task_b, reason=reason, inferable=inferable)

    def record_guardrail_violation(self, code: str, t_min: float, detail: str = "") -> None:
        evt = self.emit("guardrail_violation", t_min, code=code, detail=detail)
        self.guardrail_violations.append(evt)

    def conservation_error(self) -> float:
        bucket_sum = sum(self.totals.values())
        return abs(self.tok_total - bucket_sum)

    def is_conserved(self) -> bool:
        return self.conservation_error() <= 1e-6 * max(1.0, self.tok_total)

    def trace_sha256(self) -> str:
        payload = json.dumps(self.events, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def make_anchor(self, seq: int, expected: Any, observed: Any, quote: str = "") -> Dict[str, Any]:
        clipped = (quote or json.dumps(self.events[seq], ensure_ascii=False, sort_keys=True))[:280]
        return {
            "artifact": f"trace:{self.scenario_id}:{self.arm}:s{self.seed}",
            "sha256": self.trace_sha256(),
            "locator": {"kind": "seq", "value": seq},
            "quote": clipped,
            "observed": observed,
            "expected": expected,
        }

    def bucket_snapshot(self) -> Dict[str, float]:
        out = {k: round(v, 4) for k, v in self.totals.items()}
        out["Tok"] = round(self.tok_total, 4)
        out["conservation_error"] = self.conservation_error()
        return out


def classify_spend_bucket(
    *,
    verified: bool,
    admissible: bool,
    collided: bool = False,
    rework: bool = False,
    failed: bool = False,
    throttled: bool = False,
    cache_miss: bool = False,
) -> str:
    """Resolve overlapping waste causes using the canonical priority order."""
    if collided:
        return "W_coll"
    if not admissible:
        return "W_low"
    if rework:
        return "W_rework"
    if failed:
        return "W_fail"
    if throttled:
        return "W_throttle"
    if cache_miss:
        return "W_cache"
    return "TV" if verified else "W_fail"
