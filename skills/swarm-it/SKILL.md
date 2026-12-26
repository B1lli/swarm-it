---
name: swarm-it
description: >-
  Host-safe, ROI-ranked multi-agent orchestrator (speed/quota,
  attention_first plain-human mode). Trigger on "swarm-it", sprints, expiring
  quota, Wave-0, headroom, 30m/50m pacing, fillers, or ROI.
---

# Swarm-It (v3.0.1)

Run [scripts/swarm_it.py](./scripts/swarm_it.py) from this skill dir
(`S="<skill_dir>/scripts/swarm_it.py"`, e.g. `~/.claude/skills/swarm-it/...`)
via `PYTHONDONTWRITEBYTECODE=1 python3 -B` (Python 3.9+ stdlib; `--help`: 12).

## Modes & Profiles

- `speed` (`--endless-quota`): min makespan (CP + LPT).
- `quota`: max ROI before reset (expiring-first, no peak).
- `--resource-profile`: `deadline_sprint`, `expiring_harvest`,
  `attention_first` (plain-human, batched), `budget_strict`,
  `specialty_conserve`, `auto`; add `--resource ID=HAVE/CAP`.

## Hard Red Lines

- `NO_RESET_FOREVER`: no quota resets without consent.
- Skip metered pools unless `authorized_paid: true`; avoid peak in `quota`.
- Floors: `>=20%` CPU, `>=15%` RAM, `>=18 GB` disk, `>=10%` reserve.
- Zero leakage: no prompts, code bodies, secrets, or home paths.
- Block `gates_mounted: false`; keep `T1`/`T2` off `lean`; spare `flagship` on `T4`.
- `0.8x` 429 backoff (recover after 10 clean calls; never `0.5x`).

## Fast Workflow

1. `doctor` (`<300ms`) on a new host.
2. Opt. `goal_contract` (`upper_goal`, `primary_metric`,
   `non_regression_guardrails`); ask `<=2` Qs w/ defaults if missing.
3. `quickstart` (Wave-0, 1-4 tasks, `<=40%`) alongside `profile`, opt.
   `census`, and `plan --auto-capacity --running-tasks <ids>`.
4. `governor decide`; `pace` every `30m/50m` (no `60m` cache cliff).
5. Close: `verify-scope` + `report --card --append-ledger`.

## On-Demand References

- [framework.md](./references/framework.md)
- [governor.md](./references/governor.md)
- [goal-alignment.md](./references/goal-alignment.md)
