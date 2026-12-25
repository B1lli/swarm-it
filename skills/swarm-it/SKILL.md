---
name: swarm-it
description: >-
  Fast, host-safe, ROI-ranked multi-agent swarm skill for two first-class modes:
  (A) deadline/endless-quota speed sprints (minimize wall-clock makespan), and
  (B) expiring quota harvests (maximize verified value before reset). Works out
  of the box with whatever CLIs you have (Claude Code, Codex CLI, Gemini CLI /
  Antigravity, or custom APIs). Use whenever the user asks to "swarm-it", race a
  deadline with parallel agents, burn expiring quota before reset, estimate local
  CPU/RAM headroom, fast-start Wave-0 tasks in 30 seconds, monitor burn rate and
  prompt-cache keepalive (30m/50m cadence), generate spare-window fillers, or
  report sprint ROI.
---

# Swarm-It: Finish Faster & Waste Nothing

Turn parallel AI agents into **shorter wall-clock delivery** and **higher verified
output** — without thrashing your machine, colliding on edits, expiring prompt
caches, or generating junk code.

Works globally with **zero proprietary dependencies**. Inventory and schedule
whatever CLIs and pools you actually have (**Claude Code, Codex CLI, Gemini CLI /
Antigravity**, plus any custom API/pool via `--pools-json`). Remote worker queues
and desktop clients are strictly optional.

Use [swarm_it.py](./scripts/swarm_it.py) (pure Python 3.9+ stdlib, always run with
`PYTHONDONTWRITEBYTECODE=1 python3 -B`) and consult [framework.md](./references/framework.md)
for scoring formulas, host resource footprints, 6-gate rules, and JSON schemas.

## Two First-Class Modes

| Mode | When to Use | Flag | Optimization Objective |
| :--- | :--- | :--- | :--- |
| **Mode A: `speed`** | Racing a deadline or running with abundant / endless quota | `--mode speed` (`--endless-quota`) | **Minimum wall-clock makespan**: critical-path + LPT packing, peak-hour penalty off, optional zero-census launch — still enforces host CPU/RAM/disk, write-scope locks, and quality gates |
| **Mode B: `quota`** | Subscription/API quota is expiring soon before reset | `--mode quota` | **Maximum verified ROI before reset**: EV/WSJF ranking, expiring-soonest pool priority, peak-hour avoidance, `pace` (30m/50m), `suggest-fillers`, `report` |

## Hard Safety Red Lines

- **`NO_RESET_FOREVER`**: Never silently trigger or spend quota resets without explicit user consent.
- **No unauthorized paid spend**: Metered pools are ignored unless `authorized_paid: true`. In `quota` mode, avoid `peak_hour_multiplier > 1.0` windows for non-urgent tasks.
- **Host & interactive headroom**: Reserve `>= 20%` CPU, `>= 15%` RAM, and `>= 18 GB` free disk (plus `>= 10%` quota in `quota` mode) so your machine and main chats stay responsive.
- **Zero secret or code-body leakage**: Read-only telemetry and structural scans only; never emit prompts, source bodies, tokens, keys, or raw home paths.
- **Hard gates first & tier integrity**: Block unmounted gates (`gates_mounted: false`); never downgrade `T1`/`T2` blind audits to `lean` pools; avoid wasting `flagship` quota on `T4` chores in `quota` mode.

## Swarm Governor (Swarm 总管)

Before dispatching a swarm, run `governor decide`. Follow `mode`:
- `direct`: no governor; run inline or with plain children.
- `dedicated`: `governor init`, then `governor handoff`; launch one separate
  session with the run dir and [governor.md](./references/governor.md).
- `in_session` / `headless`: take the role here; children still do all edits.

Keep one governor per run (it is also the only monitor). Redirect via
`steer.txt` in the run dir. Match the user's language naturally; keep JSON
enums and CLI flags ASCII.

## Stage -1: Goal Alignment & Anti-Goodhart

If `tasks.json` has `goal_contract` (or pass `--goal-contract PATH`), `quickstart`
and `plan` enforce `GR01`–`GR12` without discounting `goal_alignment`. See
[goal-alignment.md](./references/goal-alignment.md). Pass `--harvest fast` on
`quickstart` for read-only L1 anchor capture (`off` keeps `<0.5s`).

## Workflow (Use What You Have)

Run `doctor` (`<300ms`) first on a new machine to check CLIs, sleep inhibitor,
XDG dirs (`~/.cache/swarm-it/runs/`, `~/.local/share/swarm-it/ledger.jsonl`),
and 2D `(compute, disk)` host tiers.

### Stage 0 (<= 30s) — Host Probe + Wave-0 Fast Ignition

Do not spend 5 minutes analyzing before the first task moves. Run `quickstart` (<0.5s):

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py quickstart \
  --tasks tasks.json --mode speed --format both --out-json quickstart.json
```

Immediately run **Track A** and **Track B** in parallel:
- **Track A (`Wave-0` Vanguard)**: Fire 1–4 zero-dependency, zero-collision, high-EV tasks (in `speed` mode, prioritizes root tasks with the largest downstream fan-out; capped at 40% of safe local headroom).
- **Track B (Deep Analysis)**: Run `profile` + (optional `census`) + `plan --auto-capacity --running-tasks <wave0_ids>` in parallel.

### Stage 1 — Host Capacity (Always) & Pool Census (When Using Quotas)

```bash
# <200ms host CPU/RAM/swap/disk/CPU-hog estimation
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py capacity --format md

# Mode B (or mixed pools): inventory local Codex/Claude telemetry + Gemini CLI / Antigravity / APIs
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py census \
  --pools-json pools.json --reserve-pct 10 --format both --out-json census.json
```

- Stale `reset_at` timestamps in the past are marked `stale` (never trust fake resets until remaining % rebounds or `reset_at` advances).
- When any CLI pool hits or approaches reserve (`at_or_below_reserve` or `usable_pct <= 15%`), `fallback_hints` emits a lightweight advisory (zero subprocesses) reminding you to divert independent tasks if you have another pool or desktop client available.

#### Optional Step: Remote / Custom Resource Inventory

If (and only if) you operate an external remote worker queue or fleet CLI, set
`SWARM_IT_REMOTE_CLI` (or pass `--remote-cli <path>`) to merge remote capacity into
`census`. When unset, `census` skips it silently with zero errors.

### Stage 2 — Historical Duration Profiling

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py profile \
  --sources codex,claude,antigravity --custom-jsonl ledger.jsonl \
  --recent-days 30 --format both --out-json profile.json
```

Strips idle gaps (`--idle-gap-sec`, default `1800s`) and splits tasks into `fast` vs `tail` lanes using P25/P50/P75/P90/Max and `P90/P50`.

### Stage 3 — 6-Gate Parallel Plan

```bash
# Mode A: endless-quota deadline sprint (no census needed!)
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py plan \
  --tasks tasks.json --mode speed --endless-quota --auto-capacity \
  --running-tasks <wave0_ids> --format both --out-json plan.json --out-md plan.md

# Mode B: expiring quota harvest
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py plan \
  --tasks tasks.json --mode quota --census census.json --profile profile.json \
  --auto-capacity --running-tasks <wave0_ids> --format both --out-json plan.json --out-md plan.md
```

Enforces all 6 gates: (G1) goal & red lines, (G2) `gates_mounted`, (G3) write-scope / read-after-write / verify locks / human-review caps (plus `--running-tasks`), (G4) DAG & cycle check, (G5) `p90 + queue_wait_p90 <= fit_limit` & Fast/Tail split, (G6) host headroom + pool capacity + peak-hour avoidance (`quota` mode) + tier integrity.

Unified resource flags: `--resource-profile deadline_sprint|expiring_harvest|attention_first|budget_strict|specialty_conserve|auto` (`--mode speed|quota` aliases) and `--resource ID=HAVE/CAP[,...]`. Use `--dry-run` for a blast-radius card with hotspot warnings and `merge_order`, `explain --task-id <id>` for zero-leak reasoning, and `verify-scope --repo . --write-scope <path>` post-run (0-token `git diff` audit).

### Stage 4 — Spare-Window Zero-Risk Fillers (`quota` Mode)

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py suggest-fillers \
  --repo . --window-min 25 --tier flagship --format both --out-json fillers.json
```

Read-only structural scan (untested modules, large files, doc gaps, integer TODO/FIXME counts; zero code bodies or secrets emitted). Feed `fillers.json` directly into `plan --tasks fillers.json`. If nothing high-value fits, it advises **leaving quota unspent rather than generating code bloat**.

### Stage 5 — Dynamic Pace Monitor & Prompt-Cache Keepalive (30m / 50m Cadence)

Poll cheaply with zero LLM tokens via `census` + `pace`, and wake a dynamic monitor session **only** when drift triggers or at the cache-keepalive mark:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py pace \
  --prev-census census_prev.json --curr-census census_curr.json --format both
```

- Action directives: `ON_TRACK`, `UNDER_BURNING_RAMP_UP`, `OVER_BURNING_THROTTLE` (`0.8x` backoff, never `0.5x`), `POOL_STALLED_REBALANCE`, `RESET_DETECTED`, `EXHAUSTED_OR_RESERVE`.
- **Prompt-cache keepalive rule**: Check every **30m** (near reset/drift) or **50m** (steady). **Avoid 60m** — `pace` clamps `>=55m` to `50m` unless `--allow-cache-cliff` is set. Detects `DELIVERY_LAG`, `THRASHING_BURN`, and `CLOCK_GAP`.

### Stage 6 — Sprint ROI Report & Self-Calibrating Ledger

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py report \
  --outcomes outcomes.jsonl --before-census census_start.json --after-census census_end.json \
  --plan plan.json --append-ledger ledger.jsonl --format both --out-md report.md
```

Tracks **Saved from Expiry**, waste rate (`invalid_output` via `output_contract`), EV realization, and P50/P90 error. Use `--card` for a zero-leak shareable card. Ledger rows use locked sanitized records (`record_hash` deduplicated) for `profile --custom-jsonl`.
