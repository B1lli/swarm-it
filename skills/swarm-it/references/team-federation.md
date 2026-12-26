# Team Federation Reference (Optional Git-Based Companion)

`swarm_it_team.py` lets small teams share idle AI capacity via a plain shared
Git repo of JSON files. Single-user `swarm_it.py` stays 100% unchanged and
within its 12-subcommand budget.

## Security and Ownership Rules

- No API keys, tokens, cookies, or account ownership are ever shared.
- Every member runs locally under their own authenticated CLI environment.
- Explicit `--opt-in` is required; `--authorized-paid` is blocked,
  `NO_RESET_FOREVER` holds across re-advertises, and `T1`/`T2` require `flagship`.
- Personal reserve floor is clamped to `>= 10.0%` locally and in `quota status`.
- `--allowed-repo` and trailing-slash `--allowed-branch-prefix team/` bound claims.
- Coordination Git objects are never checked out; plumbing (`ls-tree`,
  `cat-file --batch`, `hash-object`, `write-tree`, `commit-tree`) reads only
  `100644` blobs `<= 64 KiB` from known paths.
- Strings failing `cjk_boundary_redact` (secrets, emails, home paths) are
  rejected. Prompt bodies stay in the work repo, never in coordination JSON.

## Coordination Layout

```text
team.json                 # schema, reserve floor (10%), clock skew, TTL
members/<member_id>.json  # opt_in, epoch, allowlists, quota offer
tasks/<task_id>.json      # immutable task, repo, base_ref, repo:path scope, DAG
claims/<task_id>.json     # active/released/done lease, claim_id, epoch, base_oid
results/<task_id>.json    # fenced commit_oid, used_pct, scope_verdict
verdicts/<task_id>.json   # independent PASS/DRIFT/BLOCK verdict
```

Local state: `<gitdir>/swarm-team/` (`policy.json`, `WITHDRAWN`,
`last_sync.json`, `receipts/<task_id>.json`, `team.lock`).

## Quota Math & `SWARM_IT_REMOTE_CLI` Bridge

```text
reserve = max(10.0%, team.reserve_floor_pct, member.reserve_pct)
usable  = max(0, min(remaining - reserve, max_contribution - contributed) - inflight)
```

Run `status --sync` before `census` to refresh cache freshness, and pass
`--skip-local` when querying only team pools to avoid double-counting local quota:

```bash
export SWARM_IT_TEAM_REPO="/path/to/local/team-coord.git"
export SWARM_IT_REMOTE_CLI="<skill_dir>/scripts/swarm_it_team.py"
PYTHONDONTWRITEBYTECODE=1 python3 -B "$SWARM_IT_REMOTE_CLI" status --sync
PYTHONDONTWRITEBYTECODE=1 python3 -B "<skill_dir>/scripts/swarm_it.py" census --skip-local
```

Eligible peers emit `remaining_pct = 10 + usable` with `effective_stop_below_pct = 10.0`
(`usable_pct == usable`; raw offers stay readable to teammates in `members/<id>.json`).

## Workflow & CAS Semantics

1. `init --team-repo <dir> --member <id> [--remote <url>]` (omitting `--team-id` adopts the remote ID; mismatch fails closed).
2. `export SWARM_IT_TEAM_REPO="<dir>"` (avoids repeating `--team-repo`).
3. `advertise --opt-in --remaining-pct 90 --reserve-pct 20 --max-contribution-pct 40 --allowed-repo app-core --allowed-repo app-docs --allowed-branch-prefix team/`
4. `submit --tasks examples/sample_team_tasks.json` (accepts `id` or `task_id`; rejects `HEAD` base and DAG cycles).
5. `claim --task-id <id>` (or `--next`, opt. `--base-oid <sha>`): non-rewind CAS push with pending receipt and lost-ack/timeout recovery (never `pull --rebase`). In your work repo, run `git checkout -b <claim.branch>` (e.g. `team/<id>-e<epoch>`), commit, and push.
6. `complete --task-id <id> --commit <sha> [--used-pct 4] [--repo-dir <wt>]` (fenced by `claim_id`, `epoch`, active lease; omitted `--used-pct` settles full reservation).
7. In the verifier repo, run `git fetch origin`, then `verify --task-id <id> --repo-dir <wt>` (independent reviewer only; audits ancestry, write scope, symlinks/gitlinks, `output_contract`; does not auto-run repo tests; preserves `PASS`).
8. `withdraw [--in-flight keep|release]` (writes local `WITHDRAWN` first) and `status [--sync] [--format md|json]`.

## Trust Boundary

Plain Git blocks accidental overwrites, duplicate claims, and stale leases, not
a malicious remote or a teammate forging JSON directly. Disable force pushes
and restrict push access to trusted teammates.
