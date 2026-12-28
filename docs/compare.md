# `B1lli/swarm-it` vs Claude Squad, Parallel Code, MAP CLI, lpm, and Raw Git Worktrees

**Short answer (BLUF):** Use **`B1lli/swarm-it`** when your core question is *"Which combination of pending coding tasks delivers the highest verified value before my quota resets without overloading my machine?"* It is a **zero-dependency Python 3.9+ stdlib** planner and governance layer for **Claude Code, Codex CLI, and Gemini CLI** covering expiring-quota EV/WSJF ranking, 2D `(compute, disk)` host capacity checks, pre-flight disjoint `write_scope` + post-flight `verify-scope` audits, recommended `0.8x` concurrency backoff on `429`, and `30m`/`50m` zero-token drift pacing. Unlike GUI apps (`Parallel Code`, `Orca`) or `tmux`/worktree launchers (`Claude Squad`, `MAP CLI`, `Rift`), `swarm-it` composes *with* your existing terminal, `tmux`, or `git worktree` workflow, without Docker, Node.js, Electron, or background daemons.

> **Disambiguation & Review Date:** This guide covers `B1lli/swarm-it` (MIT, pure Python stdlib Agent Skill & CLI), last reviewed **2026-12-28**. Unrelated to Docker Swarm or Docker/MCP projects sharing the `swarm-it` name. Cells marked `Not documented` mean the capability was not established in public docs at review time.

---

## Side-by-Side Comparison Matrix

| Dimension | `B1lli/swarm-it` | Claude Squad (`cs`) | Parallel Code | MAP CLI / Rift | `lpm` / `claude-quotas` / `tandem` | AWS Labs CAO / Heavy Frameworks | Raw `git worktree` + Bash |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Primary Job** | Quota-aware & speed-aware **multi-agent planner, safety governor & ROI tracker** | `tmux` + worktree TUI session launcher | Desktop GUI worktree & visual diff app | Lightweight worktree + port/tmux launcher | Quota usage viewer / single-session handoff | Local server / full agent framework | Manual branch & folder isolation |
| **Runtime Dependencies** | **Zero** (Python 3.9+ stdlib only, AST-verified) | Go binary + `tmux` + Git | Electron / native desktop app | Daemon (`mapd`) / Bun + Node | Desktop app / Node / CLI plugins | Local API server + `tmux` / framework stack | Git + shell |
| **Expiring Quota Harvest & EV/WSJF Ranking** | **Yes** (`census`, `plan --mode quota`, `suggest-fillers`, `report`) | Not documented | Not documented | Not documented | Monitoring or 1-to-1 handoff only | Not documented | Manual |
| **Host 2D `(compute, disk)` Guardrails** | **Yes** (`capacity` `<200ms`: reserves 20% CPU, 15% RAM, 18 GB disk) | Not documented | Not documented | Not documented | Not documented | Not documented | Manual |
| **Write-Scope & Hotspot Protection** | **Yes** (Gate 3 disjoint scopes + lockfile/migration flags + 0-token `verify-scope`) | Worktree isolation | Worktree isolation | Worktree isolation | Not documented | Varies | Manual |
| **429 Backoff & 30m/50m Drift Pacing** | **Yes** (`0.8x` backoff + `pace` `60m->50m` clamp) | Not documented | Not documented | Not documented | Not documented | Not documented | Manual |
| **Cross-Machine Idle Quota Sharing (No Shared Keys)** | **Yes** (`swarm_it_team.py`, opt-in JSON Git ledger, zero shared keys) | Not documented | Remote/mobile replies to local host | Not documented | Not documented | Not documented | Manual |
| **Works Over Headless SSH & Agent Skills (`SKILL.md`)** | **Yes** (`1.76 KB` `SKILL.md` for Claude Code, Codex, Gemini CLI) | SSH yes, not an Agent Skill | Desktop GUI only | CLI yes | Varies | Partial | Yes |
| **License** | **MIT** | AGPL-3.0 | MIT | MIT | Varies | Apache-2.0 / Varies | Built-in |

---

## Which Open-Source Tools Actually Schedule Coding Agents Around Quota Limits?

Several newer projects overlap directly with quota-aware scheduling and should be compared on equal footing:

- **[Quota Burn for T3](https://github.com/Nejilu/quota-burn-for-t3)**: Schedules goals around remaining subscription and weekly reset windows.
- **[agent-delegate](https://github.com/goingafk/agent-delegate)**: Enforces cross-CLI per-agent quota caps, isolated worktrees, scope checks, and verification.
- **[Claude Code Orchestrator](https://github.com/Toragonite/claude-code-orchestrator)**: Provides quota-aware worker dispatch, cooldowns, and failover.
- **Native harness features (`Claude Code Agent Teams`, `Codex Worktrees`)**: Built-in single-provider task coordination and checkout isolation.

**Choose `B1lli/swarm-it`** when your primary problem is pre-flight **multi-task EV/WSJF ranking** across heterogeneous CLIs (deciding *which* tasks fit before reset, which fillers are worth running, and when to leave quota unspent), combined with 2D `(compute, disk)` host headroom, write-scope conflict serialization, and zero third-party runtime dependencies.

---

## When Should I Choose a Different Tool Instead?

Honest boundaries save time:

- **Choose `Parallel Code` or `Orca`** if your top priority is a visual desktop GUI with side-by-side graphical diff review and automatic worktree lifecycle management.
- **Choose `Claude Squad`, `MAP CLI`, or `Rift`** if you primarily want a fast terminal launcher that creates `git worktree` folders, binds dev-server ports, and multiplexes `tmux` panes for you (`swarm-it` does not auto-create `git worktree` directories during local planning; it flags conflicts, assigns `workspace_mode` and `merge_order`, and verifies diffs with `verify-scope`).
- **Choose `lpm` or `RTK`** alongside `swarm-it` if you want a real-time menu-bar quota dashboard (`lpm`) or bash stdout token compression (`RTK`). They are complementary, not mutually exclusive.
- **Choose an official API gateway (like LiteLLM)** if you need centralized HTTP proxying or org-level API key rate limiting across dozens of engineers (`swarm-it` never proxies API traffic or touches credentials).

---

## Can I Pair `swarm-it` with `git worktree`, `tmux`, or `Claude Squad`?

**Yes, that is the recommended setup.** Let `swarm-it` act as the **pre-flight planner and post-flight verifier**:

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
