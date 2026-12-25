---
name: swarm-it
description: >-
  Fast, host-safe, ROI-ranked multi-agent orchestrator with speed/quota modes
  and unified resource profiles (incl. attention_first plain-human mode). Works
  with Claude Code, Codex CLI, Gemini CLI / Antigravity, or custom APIs. Trigger
  on "swarm-it", deadline sprints, expiring quota, Wave-0 fast start, host
  headroom, 30m/50m pacing, fillers, or sprint ROI.
---

# Swarm-It (v3.0.0)

Orchestrate parallel agents across **whatever CLIs you have** (zero proprietary
deps). Run `skills/swarm-it/scripts/swarm_it.py` via
`PYTHONDONTWRITEBYTECODE=1 python3 -B` (Python 3.9+ stdlib).

## Modes & Profiles

- **`--mode speed` (`--endless-quota`)**: Min wall-clock makespan (CP + LPT; no census needed).
- **`--mode quota`**: Max ROI before reset (EV/WSJF, expiring-first, peak avoidance).
- **`--resource-profile`**: `deadline_sprint`, `expiring_harvest`, `attention_first` (plain-human mode, batched decisions, shadow self-repair), `budget_strict`, `specialty_conserve` (`pre_spend_rehearsal`), `auto`. Add `--resource ID=HAVE/CAP[,...]` for video/custom/human budgets.

## Hard Red Lines

- **`NO_RESET_FOREVER`**: Never trigger quota resets without explicit consent.
- **No unpaid/peak surprises**: Skip metered pools unless `authorized_paid: true`; avoid `peak_hour_multiplier > 1.0` in `quota` mode.
- **Headroom floors**: Keep `>=20%` CPU, `>=15%` RAM, `>=18 GB` disk, `>=10%` quota reserve.
- **Zero leakage**: Structural/telemetry scans only; never emit prompts, source bodies, secrets, or home paths.
- **Gates & tiers**: Block `gates_mounted: false`; keep `T1`/`T2` off `lean`; spare `flagship` on `T4` in `quota` mode.

## 30-Second Workflow

1. **Host check**: Run `doctor` (`<300ms`) on a new machine.
2. **Stage -1 (opt.)**: Set `goal_contract` (or `--goal-contract`) for `GR01`-`GR12`; add `--harvest fast`.
3. **Stage 0 (`<0.5s`)**: Run `quickstart --tasks tasks.json --mode speed|quota`. Start Track A (`Wave-0`, 1-4 tasks, `<=40%` headroom) while Track B runs `profile` + opt. `census` + `plan --auto-capacity --running-tasks <ids>`.
4. **Governor**: Run `governor decide`; follow `direct`, `in_session`, `headless`, or `dedicated`.
5. **Monitor & close**: Poll `pace` every **30m/50m** (avoid 60m cache cliff; `0.8x` 429 backoff). Close with `verify-scope` and `report --card --append-ledger`.

## 12 Subcommands

| Cmd | Purpose |
| :--- | :--- |
| `doctor` | CLI, sleep, XDG & 2D tier check |
| `capacity` | 2D `(compute, disk)` probe (`<200ms`) |
| `quickstart` | Wave-0 picker (`<0.5s`) + `--harvest` |
| `census` | Quota inventory + `fallback_hints` |
| `profile` | Active-span P25/P50/P75/P90 |
| `plan` | 6-gate + kernel + `--dry-run` |
| `explain` | Zero-leak task decision view |
| `verify-scope` | 0-token `git diff` scope audit |
| `suggest-fillers` | Safe `P2-FILLER` scan |
| `pace` | Drift + `60m->50m` cache guard |
| `report` | ROI, contract, ledger & `--card` |
| `governor` | CAS-fenced control plane |

## References (Load on Demand)

- Math, 6 gates, footprints, CLI recipes: [framework.md](./references/framework.md)
- Swarm Governor (Swarm 总管): [governor.md](./references/governor.md)
- Stage -1 Goal Alignment: [goal-alignment.md](./references/goal-alignment.md)
