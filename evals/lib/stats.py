"""Statistical helpers strictly reserved for eval_live (never print p-values in eval_sim)."""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from . import rng


def wilcoxon_exact_two_sided(diffs: Sequence[float]) -> Dict[str, Optional[float]]:
    """Exact two-sided Wilcoxon signed-rank test via subset-sum DP (zero scipy).

    Ties equal to 0 are dropped per Pratt/Wilcoxon standard convention.
    For n=8 non-zero differences and W<=3, exact two-sided p = 10/256 = 0.0390625.
    """
    nonzero = [float(d) for d in diffs if abs(float(d)) > 1e-12]
    n = len(nonzero)
    if n == 0:
        return {"n": 0, "w_stat": None, "p_value": None}

    # Average ranks for ties in |d|
    indexed = sorted((abs(d), 1 if d > 0 else -1) for d in nonzero)
    ranks: List[Tuple[float, int]] = []
    i = 0
    while i < n:
        j = i
        while j < n and abs(indexed[j][0] - indexed[i][0]) <= 1e-12:
            j += 1
        avg_rank = ((i + 1) + j) / 2.0
        for k in range(i, j):
            ranks.append((avg_rank, indexed[k][1]))
        i = j

    w_pos = sum(r for r, s in ranks if s > 0)
    w_neg = sum(r for r, s in ranks if s < 0)
    w_obs = min(w_pos, w_neg)

    # Exact DP only on doubled integer ranks so tied half-ranks stay exact
    int_ranks = [int(round(r * 2.0)) for r, _ in ranks]
    max_sum = sum(int_ranks)
    target = int(round(w_obs * 2.0 + 1e-9))

    dp = [0] * (max_sum + 1)
    dp[0] = 1
    for rk in int_ranks:
        for s in range(max_sum, rk - 1, -1):
            dp[s] += dp[s - rk]

    tail = sum(dp[s] for s in range(min(target, max_sum) + 1))
    total = 1 << n
    p_two = min(1.0, (2.0 * tail) / float(total))
    return {"n": n, "w_stat": round(w_obs, 4), "p_value": round(p_two, 6)}


def cluster_bootstrap_ci95(
    diffs: Sequence[float],
    *,
    suite_version: str = "1.0.0",
    stream_id: str = "live_boot",
    seed: int = 1,
    n_boot: int = 2000,
) -> Optional[Tuple[float, float]]:
    """Deterministic percentile 95% bootstrap CI over pack-level median differences."""
    vals = [float(x) for x in diffs]
    n = len(vals)
    if n == 0:
        return None
    if n == 1:
        return (round(vals[0], 6), round(vals[0], 6))
    means: List[float] = []
    for b in range(n_boot):
        s = 0.0
        for k in range(n):
            val = rng.pick(vals, suite_version, stream_id, seed, f"boot:{b}", str(k))
            s += val
        means.append(s / float(n))
    means.sort()
    lo_idx = int(0.025 * (n_boot - 1))
    hi_idx = int(0.975 * (n_boot - 1))
    return (round(means[lo_idx], 6), round(means[hi_idx], 6))


def sign_test_counts(diffs: Sequence[float]) -> Dict[str, int]:
    wins = sum(1 for d in diffs if d > 1e-12)
    losses = sum(1 for d in diffs if d < -1e-12)
    ties = len(diffs) - wins - losses
    return {"wins": wins, "losses": losses, "ties": ties}
