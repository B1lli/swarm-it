# Expiring Quotas, 429 Rate Limits & 1-Hour Prompt Cache Cliffs (Claude Code, Codex CLI, Gemini CLI)

**Short answer (BLUF):** To turn expiring weekly/5-hour Claude Code or Codex CLI quotas into verified work while reducing `429` throttling and missed cache windows, run `swarm-it` in **`--mode quota`** with three controls: (1) EV/WSJF task ranking + stop-anytime `suggest-fillers` (explicitly leaving quota unspent if nothing high-value fits), (2) recommended **`0.8x` concurrency backoff** (`-20%`) on `429` plus a **`>=10%` reserve floor**, and (3) **`30m` or `50m` zero-token `pace` monitoring intervals** (`60m->50m` automatic clamp) so drift checks wake workers *before* crossing a configured 1-hour cache boundary.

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

## How Do I Reduce `429` Rate-Limit Collisions When Running Multiple Coding Agents in Parallel?

Parallel `429` errors often occur even when a subscription usage dashboard still shows remaining weekly allowance, because providers enforce short-term RPM/TPM, ramp limits, and concurrent request caps separately. `swarm-it` reduces self-inflicted concurrency spikes at the planning layer (always respect provider `Retry-After` headers separately):

| Failure Mode | Naive Bash / Parallel Launch | `B1lli/swarm-it` Guardrail |
| :--- | :--- | :--- |
| **Cold-start spike** | Launches all tasks at `t=0` | `quickstart` launches a bounded **Wave-0 vanguard** (`<=40%` host capacity) while full profiling runs |
| **429 reaction** | Blind retry loop or cliff `0.5x` concurrency halving | **Gentle `0.8x` multiplicative backoff** (`AdaptiveWindow(0.8)`), recovering after 10 clean calls |
| **Single-provider bottleneck** | All agents pound one subscription bucket | Splits waves across **Claude Code, Codex CLI, Gemini CLI**, and custom API pools (`--pools-json`) |
| **Low-budget exhaustion** | Burns through the final 10% and stalls interactive work | Enforces **`>=10%` renewable reserve floor** (`--resource-profile budget_strict`) and emits reserve `fallback_hints` |
| **Long-tail starvation** | Slow 40-minute tasks clog fast 3-minute tasks | Empirical `profile` separates **Fast** vs **Tail** lanes (`P90/P50`) |

---

## Does Checking Every 50 Minutes Keep Claude Code or Codex Prompt Caches Warm?

**No, be precise about what happens:** a local quota check (`census` + `pace`) consumes **zero LLM tokens** and therefore **cannot refresh a provider-side prompt cache by itself**. Provider cache retention varies by platform and tier (for example, Anthropic's default 5-minute TTL vs optional 1-hour cache, and OpenAI's prefix retention policies), and actual cache reuse requires a subsequent qualifying model request with a matching prefix.

What `swarm-it pace` *does*:
- Runs `census` + `pace` on a **30-minute or 50-minute** zero-token schedule (`cron` / `launchd`), automatically clamping `60m -> 50m` (unless `--allow-cache-cliff` is passed) so monitoring checks catch drift **before** an hour boundary rather than right after.
- Wakes an LLM monitor or worker session **only** on real drift (`UNDER_BURNING_RAMP_UP`, `OVER_BURNING_THROTTLE`, `POOL_STALLED_REBALANCE`, `RESET_DETECTED`) or scheduled keepalive (verify actual cache hits in your provider's cache-read telemetry).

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
