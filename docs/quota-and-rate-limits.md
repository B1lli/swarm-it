# Expiring Quotas, 429 Rate Limits & 1-Hour Prompt Cache Cliffs (Claude Code, Codex CLI, Gemini CLI)

**Short answer (BLUF):** To turn expiring weekly/5-hour Claude Code or Codex CLI quotas into verified work without triggering `429` rate-limit storms or cold prompt-cache rebuilds, run `swarm-it` in **`--mode quota`** with three built-in controls: (1) EV/WSJF task ranking + stop-anytime `suggest-fillers` (leaving quota unspent if nothing high-value fits), (2) **`0.8x` multiplicative backoff** on `429` plus a **`>=10%` reserve floor**, and (3) **`30m` or `50m` zero-token `pace` checks** (`60m->50m` automatic clamp) so 1-hour prompt caches stay warm instead of expiring on the hour.

---

## How Do I Use Up Expiring Claude Code or Codex Weekly Quota Without Creating Code Bloat?

Instead of throwing vague prompts at an agent right before reset, run a 3-step dry-run harvest plan:

```bash
S="skills/swarm-it/scripts/swarm_it.py"

# 1. Inventory remaining quota windows (or pass your own --pools-json)
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" census --reserve-pct 10 --format json --out-json /tmp/census.json

# 2. Rank tasks by EV/WSJF inside the remaining window and hold tasks that will not finish
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" plan --mode quota --census /tmp/census.json \
  --tasks examples/sample_tasks.json --auto-capacity --dry-run --format md

# 3. If spare window remains, generate read-only zero-risk filler tasks (tests, docs, audits)
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" suggest-fillers --repo . --window-min 25 --tier flagship --format md
```

**Key guardrails enforced automatically:**
- **`NO_RESET_FOREVER`**: `swarm-it` never triggers or suggests automatic quota resets.
- **Zero-bloat rule**: If no high-value task or safe filler fits inside `p90 + queue_wait_p90 <= fit_limit`, `swarm-it` explicitly advises leaving the remaining quota unspent rather than churning noisy refactors.
- **No accidental paid overage**: Metered paid pools are blocked unless explicitly marked `authorized_paid: true`.
- **Tier integrity**: High-stakes `T1`/`T2` tasks are never downgraded to `lean` models; routine `T4` tasks prefer `lean` pools.

---

## How Do I Prevent `429` Rate Limits When Running Multiple Coding Agents in Parallel?

Most parallel `429` storms happen when 4–10 agents start simultaneously against the same org/account RPM/TPM bucket and then hammer retries in lockstep. `swarm-it` prevents this at the scheduling layer:

| Failure Mode | Naive Bash / Parallel Launch | `B1lli/swarm-it` Guardrail |
| :--- | :--- | :--- |
| **Cold-start spike** | Launches all tasks at `t=0` | `quickstart` launches a bounded **Wave-0 vanguard** (`<=40%` host capacity) while full profiling runs |
| **429 reaction** | Blind retry loop or cliff `0.5x` concurrency halving | **Gentle `0.8x` multiplicative backoff** (`AdaptiveWindow(0.8)`), recovering after 10 clean calls |
| **Single-provider bottleneck** | All agents pound one subscription bucket | Splits waves across **Claude Code, Codex CLI, Gemini CLI**, and custom API pools (`--pools-json`) |
| **Low-budget exhaustion** | Burns through the final 10% and stalls interactive work | Enforces **`>=10%` renewable reserve floor** (`--resource-profile budget_strict`) and emits reserve `fallback_hints` |
| **Long-tail starvation** | Slow 40-minute tasks clog fast 3-minute tasks | Empirical `profile` separates **Fast** vs **Tail** lanes (`P90/P50`) |

---

## How Do I Avoid the 1-Hour Prompt Cache Expiration Cliff?

When a monitoring loop or check-in runs every **60 minutes**, provider prompt caches (commonly expiring at the 1-hour mark) go cold right before the next turn—forcing full uncached reprocessing of long transcripts and spiking both token spend and `429` risk.

**`swarm-it pace` solves this with zero LLM tokens:**
- Run `census` + `pace` on a **30-minute or 50-minute** timer (`cron` / `launchd`).
- If you pass a 60-minute interval, `pace` automatically clamps `60m -> 50m` (unless `--allow-cache-cliff` is explicitly set).
- `pace` wakes an LLM monitor session **only** on real drift (`UNDER_BURNING_RAMP_UP`, `OVER_BURNING_THROTTLE`, `POOL_STALLED_REBALANCE`, `RESET_DETECTED`) or cache keepalive.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py pace \
  --prev-census /tmp/census_prev.json --curr-census /tmp/census_curr.json \
  --elapsed-min 50 --format md
```

---

## How Do I Measure Whether Quota Harvesting Actually Paid Off?

Run `report` at the end of a sprint to compute **Saved from Expiry**, completion vs waste rate, EV realization, token waste rate, and P50/P90 calibration error:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py report \
  --outcomes examples/sample_outcomes.jsonl --before-census /tmp/census.json --card --format md
```

Passing `--append-ledger` stores deduplicated, sanitized numeric duration records (zero prompts, zero source code, zero secrets) so future `profile` estimates self-calibrate.

**Related guides:**
- [Tool Comparison (`swarm-it` vs Claude Squad, Parallel Code, lpm)](compare.md)
- [Safe Parallel Agents on macOS/Linux & Multi-Machine Quota Sharing](parallel-safety.md)
- [Main README](../README.md) · [llms.txt](../llms.txt)
