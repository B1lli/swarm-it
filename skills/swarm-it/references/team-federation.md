# Team Federation Reference (Optional Git-Based Companion)

`swarm_it_team.py` lets small teams share idle AI capacity across machines via
a plain shared Git repo of structured JSON files. Single-user `swarm_it.py`
stays 100% unchanged and within its 12-subcommand budget.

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

Local state lives under `<gitdir>/swarm-team/`: `policy.json`, `WITHDRAWN`,
`last_sync.json`, `receipts/<task_id>.json`, and `team.lock`.

## Quota Math & `SWARM_IT_REMOTE_CLI` Bridge

```text
reserve = max(10.0%, team.reserve_floor_pct, member.reserve_pct)
usable  = max(0, min(remaining - reserve, max_contribution - contributed) - inflight)
```

`swarm_it_team.py quota status` emits `{"global_policy": ..., "machines": [...]}`
for `swarm_it.py census` via `SWARM_IT_REMOTE_CLI` (run `status --sync` before
`census` to refresh cache freshness):

```bash
export SWARM_IT_TEAM_REPO="/path/to/local/team-coord.git"
export SWARM_IT_REMOTE_CLI="<skill_dir>/scripts/swarm_it_team.py"
PYTHONDONTWRITEBYTECODE=1 python3 -B "<skill_dir>/scripts/swarm_it.py" census
```

In `quota status`, eligible peers emit `remaining_pct = 10 + usable` with
`effective_stop_below_pct = 10.0`, so `census` derives `usable_pct == usable`
(raw offers remain visible to teammates in `members/<id>.json`; `census --reserve-pct`
above 10% adds an extra margin).

## Workflow & CAS Semantics

1. `init --team-repo <dir> --member <id> [--remote <url>]`
2. `advertise --opt-in --remaining-pct 90 --reserve-pct 20 --max-contribution-pct 40 --allowed-repo app-core --allowed-repo app-docs --allowed-branch-prefix team/`
3. `submit --tasks examples/sample_team_tasks.json` (checks DAG cycles, `repo:path` scopes; rejects `HEAD` base)
4. `claim --task-id <id>` (or `--next`, opt. `--base-oid <sha>`): non-rewind fetch, pending receipt, non-force CAS push with jittered retries and lost-ack / timeout ancestry recovery (never `pull --rebase`).
5. `complete --task-id <id> --commit <sha> [--used-pct 4] [--repo-dir <wt>]` (fenced by `claim_id`, `epoch`, active lease; omitted `--used-pct` settles full reservation).
6. `verify --task-id <id> --repo-dir <wt>` (independent reviewer only; checks ancestry, non-empty diff, `--ignore-submodules=none`, blocks symlinks/gitlinks, runs `run_verify_scope` + `verify_output_contract` in detached worktree; preserves `PASS`).
7. `withdraw [--in-flight keep|release]`: writes local `WITHDRAWN` kill switch before networking and publishes `opt_in: false`.
8. `status [--sync] [--format md|json]`

## Trust Boundary

Plain Git blocks accidental overwrites, duplicate claims, and stale leases, not
a malicious remote serving split histories or a teammate forging JSON directly.
Disable force pushes and restrict push access to trusted teammates.
