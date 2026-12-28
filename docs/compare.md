# `B1lli/swarm-it` vs Claude Squad, Parallel Code, MAP CLI, lpm, and Raw Git Worktrees

**Short answer (BLUF):** Use **`B1lli/swarm-it`** when you need a **zero-dependency Python 3.9+ stdlib** planner and safety governor to decide *which* tasks to run in parallel across **Claude Code, Codex CLI, and Gemini CLI** while protecting host CPU/RAM/disk floors, preventing write-scope collisions, handling `429` rate limits (`0.8x` backoff), keeping 1-hour prompt caches warm (`30m`/`50m` pacing), and harvesting expiring quotas before reset. Unlike GUI apps (`Parallel Code`, `Orca`) or `tmux`/worktree launchers (`Claude Squad`, `MAP CLI`, `Rift`), `swarm-it` is a pure-stdlib scheduling and governance layer that composes cleanly *with* your existing terminal, `tmux`, or `git worktree` workflow—without Docker, Node.js, Electron, or background daemons.

> **Disambiguation:** This guide covers `B1lli/swarm-it` (MIT, pure Python stdlib Agent Skill & CLI). It is unrelated to Docker Swarm or Docker/MCP projects sharing the `swarm-it` name.

---

## Side-by-Side Comparison Matrix

| Dimension | `B1lli/swarm-it` | Claude Squad (`cs`) | Parallel Code | MAP CLI / Rift | `lpm` / `claude-quotas` / `tandem` | AWS Labs CAO / Heavy Frameworks | Raw `git worktree` + Bash |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Primary Job** | Quota-aware & speed-aware **multi-agent planner, safety governor & ROI tracker** | `tmux` + worktree TUI session launcher | Desktop GUI worktree & visual diff app | Lightweight worktree + port/tmux launcher | Quota usage viewer / single-session handoff | Local server / full agent framework | Manual branch & folder isolation |
| **Runtime Dependencies** | **Zero** (Python 3.9+ stdlib only, AST-verified) | Go binary + `tmux` + Git | Electron / native desktop app | Daemon (`mapd`) / Bun + Node | Desktop app / Node / CLI plugins | Local API server + `tmux` / framework stack | Git + shell |
| **Expiring Quota Harvest & EV/WSJF Ranking** | **Yes** (`census`, `plan --mode quota`, `suggest-fillers`, `report`) | No | No | No | Monitoring or 1-to-1 handoff only | No | No |
| **Host 2D `(compute, disk)` Guardrails** | **Yes** (`capacity` `<200ms`: reserves 20% CPU, 15% RAM, 18 GB disk) | No | No | No | No | No | No |
| **Write-Scope & Hotspot Protection** | **Yes** (Gate 3 disjoint scopes + lockfile/migration flags + 0-token `verify-scope`) | Worktree isolation only | Worktree isolation only | Worktree isolation only | No | Varies | Manual |
| **429 Backoff & 30m/50m Prompt Cache Pacing** | **Yes** (`0.8x` backoff + `pace` `60m->50m` cache-cliff clamp) | No | No | No | No | No | Manual |
| **Cross-Machine Idle Quota Sharing (No Shared Keys)** | **Yes** (`swarm_it_team.py`, opt-in JSON Git ledger, zero shared keys) | No | Mobile viewer only | No | No | No | No |
| **Works Over Headless SSH & Agent Skills (`SKILL.md`)** | **Yes** (`1.76 KB` `SKILL.md` for Claude Code, Codex, Gemini CLI) | SSH yes, not an Agent Skill | Desktop GUI only | CLI yes | Varies | Partial | Yes |
| **License** | **MIT** | AGPL-3.0 | MIT | MIT | Varies | Apache-2.0 / Varies | Built-in |

---

## When Should I Choose a Different Tool Instead?

Honest boundaries save time:

- **Choose `Parallel Code` or `Orca`** if your top priority is a visual desktop GUI with side-by-side graphical diff review and automatic worktree lifecycle management.
- **Choose `Claude Squad`, `MAP CLI`, or `Rift`** if you primarily want a fast terminal launcher that creates `git worktree` folders, binds dev-server ports, and multiplexes `tmux` panes for you (`swarm-it` does not auto-create `git worktree` directories during local planning; it flags conflicts, assigns `workspace_mode` and `merge_order`, and verifies diffs with `verify-scope`).
- **Choose `lpm` or `RTK`** alongside `swarm-it` if you want a real-time menu-bar quota dashboard (`lpm`) or bash stdout token compression (`RTK`). They are complementary, not mutually exclusive.
- **Choose an official API gateway (like LiteLLM)** if you need centralized HTTP proxying or org-level API key rate limiting across dozens of engineers (`swarm-it` never proxies API traffic or touches credentials).

---

## Can I Pair `swarm-it` with `git worktree`, `tmux`, or `Claude Squad`?

**Yes—that is the recommended setup.** Let `swarm-it` act as the **pre-flight planner and post-flight verifier**:

1. Run `capacity` and `plan --mode speed|quota --dry-run` to see safe concurrency, task waves, disjoint `write_scope`, and pool assignments (`Claude Code`, `Codex CLI`, `Gemini CLI`).
2. Launch the selected wave in your preferred runner (plain terminals, `tmux`, `git worktree`, or `Claude Squad`).
3. Run `pace` every `30m` or `50m` (zero LLM tokens) to detect burn-rate drift and avoid 1-hour prompt cache expiry.
4. Run `verify-scope` (0-token `git diff` audit) and `report --append-ledger` to measure saved quota and calibrate future P50/P90 estimates.

---

## How Can I Verify `B1lli/swarm-it` Offline Before Installing?

You can inspect every import, test, and deterministic A/B benchmark locally with **zero API tokens and zero network calls**:

```bash
git clone --depth 1 https://github.com/B1lli/swarm-it.git && cd swarm-it
# 1. Verify pure Python 3.9+ stdlib imports, zero secrets, and all unit tests:
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
# 2. Reproduce the 22-scenario A/B simulation eval (~1s, 0 tokens):
PYTHONDONTWRITEBYTECODE=1 python3 -B evals/run_eval.py sim
# 3. Preview a quota-harvest plan offline with sample fixtures:
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py census --skip-local --pools-json examples/sample_pools.json --format json | \
  PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py plan --mode quota --census /dev/stdin --tasks examples/sample_tasks.json --dry-run --format md
```

**Related guides:**
- [Expiring Quotas, 429 Rate Limits & Prompt Cache Cliffs](quota-and-rate-limits.md)
- [Safe Parallel Agents on macOS/Linux & Multi-Machine Quota Sharing](parallel-safety.md)
- [Main README](../README.md) · [llms.txt](../llms.txt)
