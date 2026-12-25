# AGENTS.md — Repository Rules for `swarm-it`

`swarm-it` is an MIT-licensed, zero-dependency Agent Skill & CLI (Python 3.9+
stdlib only) for host-safe, ROI-ranked multi-agent orchestration across two
first-class modes: **`speed`** (minimum wall-clock makespan) and **`quota`**
(expiring quota harvest).

## Hard Invariants

1. **Zero third-party dependencies**: All runtime code under
   `skills/swarm-it/scripts/` must import only Python 3.9+ stdlib modules and
   local `swarm_it_lib` modules.
2. **Keep repos bytecode-free**: Always run Python with
   `PYTHONDONTWRITEBYTECODE=1 python3 -B`. Zero `__pycache__`, `.pyc`, or `.pyo`
   files may remain in the repository.
3. **100% v1.0.0 CLI & schema compatibility**: All 8 legacy subcommands
   (`capacity`, `quickstart`, `census`, `profile`, `plan`, `suggest-fillers`,
   `pace`, `report`) and bare/object `tasks.json` inputs keep working unchanged.
4. **Public sanitization red line**: Never commit personal paths, usernames,
   internal codenames, private client/tool names, emails, secrets, tokens, or
   UUIDv4 strings. `tests/test_public_sanitization.py` must pass with 0 hits.
5. **Anti-bloat budgets**: `tests/test_budget.py` enforces `<= 120` chars/line,
   UTF-8 byte caps on Markdown docs/cards, AST statement caps per module, and
   CLI subcommand count cap (`<= 12`). Do not squeeze lines to dodge budgets.
6. **Safety red lines (`INV-1..6`)**:
   - `NO_RESET_FOREVER`: never trigger or suggest automatic quota resets.
   - Never route to metered paid pools without explicit `authorized_paid: true`.
   - Enforce renewable reserve floors (`>= 10%`) and host interactive headroom.
   - Never downgrade `T1`/`T2` or certified `exclusive` tasks to `lean` pools.
   - Zero leakage of prompts, source bodies, or credentials in outputs/ledgers.
   - Gentle `0.8x` multiplicative backoff on 429 (never cliff `0.5x` halving).

## Gate 0: Fast-Track vs Pre-Approval

- **Fast-track (implement, verify, report)**: bug fixes, non-regressing
  hardening, additive optional fields, atomically reversible improvements with
  full test pass.
- **Stop and ask first**: breaking CLI flags or JSON schema contracts, relaxing
  `test_public_sanitization.py` or `test_budget.py`, changing `INV-1..6` safety
  floors, adding external dependencies, or irreversible repository actions.

## Required Verification Before Commit

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```

Verify both `tests/test_public_sanitization.py` and `tests/test_budget.py` pass
on Python 3.9+ and the default Python 3 runtime. Keep `evals/` untouched unless
your task explicitly owns it.

## 6-Question Architecture Self-Check

Before merging any scheduling, gate, or control-plane change:

1. **Single path**: Does this replace or reuse existing code instead of adding a
   duplicate scorer or parallel rule engine?
2. **Minimal context**: Are docs/cards loaded on demand and outputs free of raw
   logs, code bodies, or bloat?
3. **Facts vs judgment**: Does Python handle math, locks, hashes, and red lines
   while models only supply bounded evidence-backed assertions?
4. **Zero private assumptions**: Does it work on a clean machine with zero
   remote daemons, zero custom queues, and 1–3 arbitrary CLIs?
5. **Proportional defense**: Does every new guard fix a real failure mode without
   creating deadlocks or silent false passes (e.g., `unobserved != pass`)?
6. **Verified outcome**: Do deterministic unit tests cover both positive paths
   and negative controls (invalid inputs, races, red-line blocks, zero div)?
