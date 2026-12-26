# Team Federation Reference (Optional Git-Based Companion)

`swarm_it_team.py` enables small teams to share idle AI capacity across machines
using a plain shared Git repository of structured JSON files. Single-user
`swarm_it.py` stays 100% unchanged and within its 12-subcommand budget.

## Security and Ownership Rules

- No API keys, tokens, cookies, or account ownership are ever shared.
- Every member runs tasks locally under their own authenticated CLI environment.
- Explicit `--opt-in` is mandatory; metered paid pools (`--authorized-paid`) are
  rejected and `NO_RESET_FOREVER` applies across the team.
- Personal reserve floor is clamped to `>= 10.0%` in both local checks and
  `quota status`.
- Repository allowlists (`--allowed-repo`) and trailing-slash branch prefixes
  (`--allowed-branch-prefix team/`) bound every claim.
- Coordination Git objects are never checked out into a working tree; plumbing
  commands (`ls-tree`, `cat-file --batch`, `hash-object`, `write-tree`,
  `commit-tree`) read only `100644` blobs `<= 64 KiB` from known paths.
- Strings are rejected if `cjk_boundary_redact` finds secrets, emails, or home
  paths. Prompt bodies stay in the work repo, never in coordination JSON.

## Coordination Layout

```text
team.json                 # schema, reserve floor (10%), clock skew, TTL
members/<member_id>.json  # opt_in, epoch, allowlists, quota offer
tasks/<task_id>.json      # immutable task, repo, base_ref, repo:path scope, DAG
claims/<task_id>.json     # active/released/done lease, claim_id, epoch, budget
results/<task_id>.json    # fenced commit_oid, used_pct, scope_verdict
verdicts/<task_id>.json   # independent PASS/DRIFT/BLOCK verdict
```

Local-only state stays under `<gitdir>/swarm-team/`: `policy.json`,
`WITHDRAWN` kill switch, `receipts/<task_id>.json`, and `team.lock`.

## Quota Math & `SWARM_IT_REMOTE_CLI` Bridge

```text
reserve   = max(10.0%, member.reserve_pct)
usable    = max(0, min(remaining - reserve, max_contribution - contributed) - inflight)
```

`swarm_it_team.py quota status` emits `{"global_policy": ..., "machines": [...]}`
for `swarm_it.py census` via `SWARM_IT_REMOTE_CLI`:

```bash
export SWARM_IT_TEAM_REPO="/path/to/local/team-coord.git"
export SWARM_IT_REMOTE_CLI="<skill_dir>/scripts/swarm_it_team.py"
PYTHONDONTWRITEBYTECODE=1 python3 -B "<skill_dir>/scripts/swarm_it.py" census
```

Eligible peers expose `remaining_pct = 10 + usable` with
`effective_stop_below_pct = 10.0`, so `census` derives `usable_pct == usable`
without revealing a teammate's private total balance (note: `census --reserve-pct`
above 10% applies an extra reserve margin).

## Workflow & CAS Semantics

1. `init --team-repo <dir> --member <id> [--remote <url>]`
2. `advertise --opt-in --remaining-pct 90 --reserve-pct 20 --max-contribution-pct 40 --allowed-repo core --allowed-branch-prefix team/`
3. `submit --tasks examples/sample_team_tasks.json` (validates DAG cycles and `repo:path` scopes)
4. `claim --task-id <id>` (or `--next`): fetches without `+`, re-validates on tip, commits on single parent, pushes without force, retries with jitter, checks ancestry on lost ack. Never uses `pull --rebase`.
5. `complete --task-id <id> --commit <sha> --used-pct 4 [--repo-dir <wt>]` (fenced by `claim_id` + `epoch`; settles `contributed_pct`)
6. `verify --task-id <id> --repo-dir <wt>` (checks base ancestry, blocks symlinks and undeclared gitlinks, runs `run_verify_scope` and `verify_output_contract` in a detached temp worktree)
7. `withdraw [--in-flight keep|release]`: writes local `WITHDRAWN` flag before networking, stops new claims immediately even offline, and publishes `opt_in: false`.
8. `status [--sync] [--format md|json]`

## Trust Boundary

Plain Git blocks non-fast-forward overwrites and stale leases (`epoch` fencing).
It does not protect against a malicious remote serving split histories or a
collaborator forging JSON directly via push. Disable force pushes on the remote
and restrict push access to trusted teammates.
