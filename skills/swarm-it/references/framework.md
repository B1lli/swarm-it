# Swarm-It Framework Reference

Scoring math, dual-mode scheduling (`speed` vs `quota`), host capacity model,
empirical duration priors, 6-gate parallelism rules, dynamic pace monitoring,
spare-window fillers, and JSON schemas for [swarm_it.py](../scripts/swarm_it.py).

## 1. Design Principle: Use What You Have

Swarm-It assumes **zero** proprietary daemons, remote clusters, or desktop automation
tools. Out of the box, it works with whatever you already have:

1. **Local CLI tools**: **Claude Code**, **Codex CLI**, **Gemini CLI / Antigravity**.
2. **Custom or API pools**: Declare any subscription, local endpoint, or pay-as-you-go API via `--pools-json`.
3. **Optional Remote / Custom Resource Inventory**: Only when you explicitly configure `SWARM_IT_REMOTE_CLI` (or `--remote-cli`), `census` merges compatible `quota status` JSON from an external fleet/queue CLI. When unset, this step is silently skipped with zero errors.

## 2. Dual First-Class Modes

### Mode A: `speed` (Minimum Makespan / Endless Quota)
- Goal: Deliver the highest-value verified result in the **shortest wall-clock time**.
- Priority: Critical-path downstream P90 length desc -> `EV * goal_alignment * urgency * cp_boost * fit_score / eff_time` desc -> LPT (`p90_min` desc).
- `--endless-quota`: Synthesizes unlimited virtual capacity if no `census.json` is passed, ignores quota % depletion and `peak_hour_multiplier` penalties — while **still enforcing** G1 red lines, G2 `gates_mounted`, G3 write-scope/lock/human-review collisions, G4 DAG cycles, explicit `--window-min` deadlines, G6 host CPU/RAM/disk floors, and `T1`/`T2` tier integrity.

### Mode B: `quota` (Expiring Quota Harvest)
- Goal: Convert expiring quota before reset into maximum verified ROI without stranded tail tasks or peak-hour bill shock.
- Priority: `(EV * goal_alignment * urgency * fit_score) / (eff_time * token_cost_norm)` desc, then LPT (`p90_min` desc).
- Prefers off-peak pools (`peak_hour_multiplier <= 1.0`) for non-urgent tasks, drains soonest-expiring pools first, and keeps `reserve_pct >= 10%`.

## 3. Two-Stage Ignition (Wave-0 + Parallel Full Analysis)

1. **Stage 0 (`quickstart`, < 0.5s)**: Probes live host headroom and selects 1–4 zero-dependency, zero-collision, high-EV vanguard tasks capped at `wave0_ratio = 40%` of usable local CPU/RAM. In `speed` mode, root tasks with the largest downstream fan-out fire first.
2. **Parallel Track B**: Runs `profile` + (optional `census`) + `plan --auto-capacity --running-tasks <wave0_ids>` while Wave-0 is already making progress. In-flight Wave-0 write scopes, locks, and CPU/RAM footprints are reserved automatically.

## 4. Host Capacity Model (`capacity`)

Effective concurrency ceiling = `min(QuotaCap, MachineSafeCap, IndependentTaskCount)` (`min(MachineSafeCap, IndependentTaskCount)` in `--endless-quota` mode).

- **Effective CPU load**: `0.6 * load_1m + 0.4 * load_5m`; reserves `max(2.0, 20% * physical_cores)`.
- **Usable RAM**: macOS `(free + inactive + speculative + purgeable) * page_size`; Linux `MemAvailable`; reserves `max(3.0 GB, 15% * total_ram)`.
- **Disk floor**: `18.0 GB` free minimum (below floor triggers `critical`).
- **CPU hog detector**: Flags any single process consuming `>= 150%` CPU.

| Workload Class | Est CPU/Worker | Est RAM/Worker | Est Disk | Typical Tasks |
| :--- | ---: | ---: | ---: | :--- |
| `remote_offload` | `0.05c` | `0.05 GB` | `0.05 GB` | Remote API / worker pool offload |
| `llm_io` | `0.35c` | `0.45 GB` | `0.10 GB` | Read-only audits, Q&A, planning |
| `code_edit` | `0.80c` | `1.00 GB` | `0.50 GB` | Local coding + worktree + unit tests |
| `browser_ui` | `2.00c` | `2.50 GB` | `0.50 GB` | Browser automation / UI tests |
| `heavy_build` | `2.50c` | `3.00 GB` | `2.00 GB` | Docker, full builds, E2E stacks |

## 5. Starter Duration Priors

Override starter priors with your own history via `profile` and by feeding
`report --append-ledger ledger.jsonl` back into `profile --custom-jsonl ledger.jsonl`.

| Category | P50 (m) | P90 (m) | Lane |
| :--- | ---: | ---: | :--- |
| `lean_grade` | `0.4` | `0.8` | `fast` |
| `micro_qa` | `1.3` | `3.7` | `fast` |
| `cold_review` | `1.7` | `4.8` | `fast` |
| `fast_edit_or_check` | `2.7` | `8.4` | `fast` |
| `async_pack_review` | `6.6` | `11.3` | `fast` |
| `cloud_batch_pack` | `6.5` | `17.0` | `fast` |
| `research_or_audit` | `7.5` | `19.0` | `fast` |
| `code_fix_and_test` | `9.8` | `40.3` | `tail` |
| `deep_impl_or_debug` | `13.4` | `40.3` | `tail` |
| `doc_report_monitor` | `17.1` | `46.7` | `tail` |
| `blind_review_audit` | `19.3` | `90.3` | `tail` |
| `cluster_arch_design` | `26.2` | `75.8` | `tail` |
| `attribution_rca` | `46.9` | `116.3` | `tail` |
| `long_orchestration` | `40.5` | `219.2` | `tail` |

## 6. 6-Gate Parallelism Matrix

| Gate | Rule | On Failure |
| :--- | :--- | :--- |
| **G1. Goal & Red Lines** | `ev > 0`, `goal_alignment >= 0.25`, `needs_human == false`, no `requires_quota_reset` / `touches_holdout` / `touches_secrets` | `HOLD` |
| **G2. Hard Gates Mounted** | `gates_mounted != false` | `HOLD (gates_not_mounted)` |
| **G3. Write/Lock Conflicts** | Disjoint `write_scope`, no read-after-write, no shared `verify_locks`, respects `human_review_group` & `--running-tasks` | `workspace_mode: "share"` or next `subwave` |
| **G4. DAG & Cycles** | Topological order, no cycles, upstream active | `HOLD (dependency_cycle / blocked_by_upstream)` |
| **G5. Window Fit & Lanes** | `p90 + queue_wait_p90 <= horizon * (1 - buffer)` (skipped in unbounded `speed` mode unless `--window-min` set) | `SPLIT_REQUIRED` if splittable & `p50 + q <= limit`, else `HOLD` |
| **G6. Host, Peak & Tier** | Local CPU/RAM cap, `T1/T2` flagship-only, `T4` prefers `lean`; `quota` mode also avoids `peak_hour_multiplier > 1.0` for non-urgent tasks | Remote overflow / defer / `HOLD` |

## 7. Dynamic Pace Monitor & Prompt-Cache Keepalive (`pace`)

Run `census` + `pace` on a **zero-token timer** instead of keeping an LLM polling loop open:

- **Recommended cadence**: **30 min** (when `< 180m` to reset or recovering from drift) or **50 min** (steady state).
- **Why not 60 min?** Many providers expire prompt caches after ~60 minutes of inactivity. Checking at 60m frequently lands just past TTL expiry and triggers full uncached prompt rebuilds.
- **Wake the monitor session only when**: `wake_monitor_session == true` (`UNDER_BURNING_RAMP_UP`, `OVER_BURNING_THROTTLE`, `POOL_STALLED_REBALANCE`, `RESET_DETECTED`, or `cache_keepalive_due == true`).
- **Backoff discipline**: Throttle with `0.8x` factor (recover after 10 clean calls) — never drop blindly to `0.5x`.

## 8. Spare-Window Fillers (`suggest-fillers`)

Reads directory structure, file line counts, doc presence, and optional integer `TODO`/`FIXME` counts (skips `.env`, keys, secrets, `holdout/`, binaries, files > 2 MB; `--structure-only` disables marker counting entirely). Outputs `tasks` directly compatible with `plan --tasks`. Returns `recommendation: "leave_unspent"` when nothing high-value fits.

## 9. Reserve-Floor Fallback Hints (`census`)

Whenever any CLI pool reaches or nears its reserve floor (`at_or_below_reserve`, blocked/429, or `usable_pct <= 15%`), `census` adds a lightweight advisory string to `fallback_hints`. No desktop automation or remote tool is bundled or executed by default.

## 10. On-Demand V3 Protocol Cards

- **Swarm Governor (Swarm 总管)**: [governor.md](./governor.md) — pure CAS `epoch` fencing, `dispatch_unknown` triple barrier, unified 30m/50m monitoring.
- **Stage -1 Goal Alignment**: [goal-alignment.md](./goal-alignment.md) — `goal_contract.v1`, `GR01`–`GR12`, read-only harvest, anti-Goodhart rules.
