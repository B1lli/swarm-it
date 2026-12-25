# Contributing to `swarm-it`

Thank you for helping keep `swarm-it` fast, safe, tiny, and dependency-free.

## Core Principles

- **Pure Python 3.9+ standard library** — no third-party runtime dependencies.
- **Backward compatibility first** — do not break the 8 core subcommands
  (`capacity`, `quickstart`, `census`, `profile`, `plan`, `suggest-fillers`,
  `pace`, `report`) or existing `tasks.json` / `pools.json` formats.
- **Lean by design** — prefer a small data table or an optional flag over a new
  subcommand or framework layer. Detailed protocols belong in
  `skills/swarm-it/references/` so `SKILL.md` stays compact.
- **Zero private leakage** — use synthetic test fixtures only. Never include
  personal paths, internal names, emails, credentials, or UUIDv4 identifiers.

## Pull Request Checklist

1. Keep your branch focused and leave no `__pycache__`, `.pyc`, or temp files.
2. Wrap all Python lines to `<= 120` characters and stay within AST and Markdown
   byte budgets enforced by `tests/test_budget.py`.
3. Add deterministic `unittest` coverage for both positive paths and failure /
   edge cases (e.g. conflicts, red lines, malformed JSON, stale timestamps).
4. Run the full suite with bytecode disabled:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```

5. Run an end-to-end smoke check against `examples/` (matching
   `.github/workflows/ci.yml`) when touching CLI parsing or output formatting.
6. Confirm zero hits from `tests/test_public_sanitization.py`.

## Code Layout

- `skills/swarm-it/scripts/swarm_it.py` — CLI entry point and v1.0.0 core API.
- `skills/swarm-it/scripts/swarm_it_lib/` — cohesive stdlib modules:
  - `io_safety.py` — durable atomic writes, strict JSON, output contracts, XDG
    dirs, `AdaptiveWindow`, CJK-safe redaction.
  - `probes_2d.py` — orthogonal 2D compute/disk probes and `doctor`.
  - `resource_kernel.py` — unified `q/head` multi-dimensional resource kernel,
    hysteresis, rubric, `band()`, `SUBSTITUTE` directives, and `explain`.
  - `goal_align.py` — Stage -1 `goal_contract.v1` and `GR01`–`GR12` checks.
  - `governor.py` — CAS-fenced Swarm Governor control plane.
  - `ops.py` — hotspots, `--dry-run` card, `verify-scope`, `report --card`,
    and `pace` safety guards.
- `skills/swarm-it/references/` — on-demand reference cards.
- `tests/` — unit tests, budget gate, and public sanitization gate.

## Compatibility & Releases

New JSON fields and CLI flags are optional by default so existing scripts keep
working without edits. Changes that modify safety floors (`INV-1..6`), drop
flags, or change existing exit codes require explicit maintainer review.

By contributing, you agree your contribution is licensed under the MIT License.
