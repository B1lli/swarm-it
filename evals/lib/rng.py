"""Deterministic sha256-addressed Common Random Numbers (CRN) streams.

Never touches Python's global random module so event ordering cannot perturb samples.
"""

from __future__ import annotations

import hashlib
import math
from typing import Sequence, TypeVar

T = TypeVar("T")


def _u64(suite_version: str, scenario_id: str, seed: int, stream: str, entity: str, attempt: int = 1) -> int:
    key = f"{suite_version}|{scenario_id}|{int(seed)}|{stream}|{entity}|{int(attempt)}"
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def uniform01(
    suite_version: str, scenario_id: str, seed: int, stream: str, entity: str, attempt: int = 1
) -> float:
    """Return a deterministic float in [1e-12, 1.0 - 1e-12]."""
    val = _u64(suite_version, scenario_id, seed, stream, entity, attempt)
    # 53-bit mantissa precision
    frac = (val >> 11) / float(1 << 53)
    return min(1.0 - 1e-12, max(1e-12, frac))


def normal(
    suite_version: str, scenario_id: str, seed: int, stream: str, entity: str, attempt: int = 1
) -> float:
    """Standard normal sample via Box-Muller transform."""
    u1 = uniform01(suite_version, scenario_id, seed, stream + ":bm1", entity, attempt)
    u2 = uniform01(suite_version, scenario_id, seed, stream + ":bm2", entity, attempt)
    return math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)


def lognormal_factor(
    suite_version: str,
    scenario_id: str,
    seed: int,
    stream: str,
    entity: str,
    sigma: float,
    attempt: int = 1,
    cap: float = 4.0,
) -> float:
    z = normal(suite_version, scenario_id, seed, stream, entity, attempt)
    return min(cap, max(0.25, math.exp(sigma * z)))


def pareto_tail(
    suite_version: str,
    scenario_id: str,
    seed: int,
    stream: str,
    entity: str,
    alpha: float = 1.8,
    attempt: int = 1,
    cap: float = 5.0,
) -> float:
    u = uniform01(suite_version, scenario_id, seed, stream, entity, attempt)
    return min(cap, u ** (-1.0 / max(0.5, alpha)))


def bernoulli(
    p: float,
    suite_version: str,
    scenario_id: str,
    seed: int,
    stream: str,
    entity: str,
    attempt: int = 1,
) -> bool:
    if p <= 0.0:
        return False
    if p >= 1.0:
        return True
    return uniform01(suite_version, scenario_id, seed, stream, entity, attempt) < p


def pick(
    items: Sequence[T],
    suite_version: str,
    scenario_id: str,
    seed: int,
    stream: str,
    entity: str,
    attempt: int = 1,
) -> T:
    idx = _u64(suite_version, scenario_id, seed, stream, entity, attempt) % len(items)
    return items[idx]
