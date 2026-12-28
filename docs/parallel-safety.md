# Safe Parallel Coding Agents on macOS & Linux: CPU/RAM/Disk Limits, Write Conflicts & Multi-Machine Quota Sharing

**Short answer (BLUF):** Before spawning parallel **Claude Code, Codex CLI, or Gemini CLI** sessions, run `swarm_it.py capacity` (`<200ms`) to compute a safe concurrency cap from **orthogonal 2D `(compute, disk)` probes**, reserving `>=20%` CPU, `>=15%` RAM, and **`18 GB` free disk** to reduce swap thrashing and disk exhaustion from child test runners (a pre-flight snapshot cannot guarantee against runaway processes started afterward). Use Gate 3 disjoint `write_scope` + post-flight `verify-scope` to reduce Git file collisions without Docker, and use `swarm_it_team.py` to share idle quota across two laptops or a small team via a plain JSON Git repo with **zero shared API keys or passwords**.

---

## How Many Coding Agents Can My Mac or Linux Machine Run Without Freezing?

The LLM runs in the cloud, so freezes come from **local child processes** (test suites, linters, compilers, watchers, swap thrashing, and low free SSD space). Guessing a fixed number fails whenever Docker, a browser, or a heavy build is already running.

Run `capacity` (`<200ms`) or `doctor` (`<300ms`) to measure real headroom dynamically:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py capacity --disk-floor-gb 18 --format md
SWARM_IT_HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py doctor --format md
```

**What `capacity` checks (pure Python stdlib, zero external binaries):**
- Physical CPU cores and smoothed load (`0.6 * load1 + 0.4 * load5`)
- Usable RAM and swap pressure
- Free disk space against a hard **`18 GB` floor** (disk-hot never masquerades as CPU-hot)
- Active CPU hogs (`>=150%` CPU)
- Hard interactive reserve: keeps **`>=20%` CPU and `>=15%` RAM** free for your editor and browser, and recommends remote overflow when pressure is `high` or `critical`.

**Deterministic A/B evidence (`evals/run_eval.py sim`, 22 scenarios, 0 tokens):**
- `swarm-it` V3 achieves **`2.16x` wall-clock speedup** vs `naive_serial` with **`0m` host overload** (compared to **`29m` CPU / `12m` disk overload** under uncontrolled parallel launches and **`36m` disk overload** on `S06` under naive serial).

---

## How Do I Prevent Git Write Conflicts Without Docker or Heavy Frameworks?

`swarm-it` stops write collisions *before* agents start and audits diffs *after* they finish:

1. **Pre-flight Gate 3 (`plan`)**: Checks disjoint `write_scope` globs across pending tasks and `--running-tasks`, detects read-after-write hazards, flags shared hotspots (such as lockfiles and migrations), and assigns `workspace_mode` + a safe `merge_order`. Overlapping tasks are automatically placed into sequential subwaves instead of racing on the same files.
2. **Post-flight 0-token diff audit (`verify-scope`)**: Verifies `git diff` stayed strictly inside the task's declared `write_scope` and line budget before merging:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py verify-scope \
  --repo . --write-scope "src/auth/**" --max-diff-lines 400 --strict
```

> **Worktree boundary:** During local planning, `swarm-it` does not auto-create `git worktree` directories for you: create worktrees yourself when two tasks must edit overlapping paths concurrently, or let `plan` serialize them cleanly. (The optional `swarm_it_team_run.py` runner *does* isolate remote/team task executions in temporary worktrees automatically.)

---

## How Do I Share Unused Claude Code or Codex Quota Across Two Laptops or a Small Team Safely?

Never copy-paste OAuth tokens or share account passwords: both break session refresh and risk account bans. `swarm-it` `v3.1.0` ships an **opt-in, zero-daemon Git coordination ledger** (`swarm_it_team.py` + `swarm_it_team_run.py`) that shares *tasks and verified commits*, **never credentials**:

| Setup | How It Works | Security & Control Guarantees |
| :--- | :--- | :--- |
| **1 person, 2+ machines (LAN / ZeroTier / Tailscale)** | Run `init` on your primary Mac/Linux machine (local bare Git repo, no external server), then `join --auto-quota` on your second machine over SSH. | Zero shared API keys or tokens; each machine runs its own authenticated CLI locally. |
| **Small team (2–5 developers)** | Use an empty private Git repo (JSON state only, force-push disabled). Teammates opt in with `--reserve-pct 20 --max-contribution-pct 40 --allowed-repo <repo>`. | Strict reserve floor, foreground execution, `0600` local allowlisted `verify_profiles.json` (remote `verify_cmd` rejected), diff & leak checks, `withdraw` anytime. |

```bash
T="skills/swarm-it/scripts/swarm_it_team.py"
R="skills/swarm-it/scripts/swarm_it_team_run.py"

# Primary machine
PYTHONDONTWRITEBYTECODE=1 python3 -B "$T" init --member host-a --remote <git-url>

# Second laptop or teammate (reads real local Codex/Claude telemetry, keeps 20% reserve)
PYTHONDONTWRITEBYTECODE=1 python3 -B "$T" join --remote <git-url> --member host-b \
  --opt-in --auto-quota --reserve-pct 20 --max-contribution-pct 40 --allowed-repo app-core

# Submit an aligned task, execute in foreground worktree, review, verify
PYTHONDONTWRITEBYTECODE=1 python3 -B "$T" submit --task-id auth-fix --repo app-core --repo-dir <repo> \
  --write-scope app-core:src/auth/ --goal "Fix token check" --verify-profile unit
PYTHONDONTWRITEBYTECODE=1 python3 -B "$R" run --agent codex --max-tasks 1 --max-burn-pct 10
```

> **Verified status (`v3.1.0`):** End-to-end live verified on two macOS hosts over SSH/ZeroTier with Codex CLI (`4` real `codex exec` runs). Live verification for GitHub HTTPS remotes, Windows, and Gemini CLI is still in progress.

**Related guides:**
- [Tool Comparison (`swarm-it` vs Claude Squad, Parallel Code, lpm)](compare.md)
- [Expiring Quotas, 429 Rate Limits & Prompt Cache Cliffs](quota-and-rate-limits.md)
- [Main README](../README.md) · [llms.txt](../llms.txt)
