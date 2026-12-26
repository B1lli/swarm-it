# Team Federation Reference (Optional Git-Based Companion)

`swarm_it_team.py` shares idle AI quota across machines via a plain Git repo of
JSON files. Single-user `swarm_it.py` stays unchanged (12-subcommand budget).

## Security and Ownership Rules

- Zero API keys, tokens, cookies, or account ownership are shared; each machine
  runs under its own authenticated CLI environment.
- Explicit `--opt-in` required; `--authorized-paid` blocked; `NO_RESET_FOREVER`
  holds across re-advertises; `T1`/`T2` require `flagship`.
- Reserve floor clamped `>= 10.0%`; `--allowed-repo` and trailing-slash
  `--allowed-branch-prefix team/` bound claims.
- Coordination objects are never checked out; Git plumbing reads only `100644`
  blobs `<= 64 KiB` from known paths. Strings failing `cjk_boundary_redact`
  (secrets, emails, home paths) are rejected. Prompt bodies stay in work repos.

## Two Common Setup Paths

Omitting `--team-repo` and `SWARM_IT_TEAM_REPO` defaults to
`$XDG_DATA_HOME/swarm-it/team/default.git` (`~/.local/share/swarm-it/team/default.git`).

1. **One person, multiple machines (LAN / ZeroTier / Tailscale)**:
   Run `init --member host-a` on your primary machine (no GitHub repo needed),
   then join from your second machine via SSH URL:
   ```bash
   S="<skill_dir>/scripts/swarm_it_team.py"
   PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" init --member host-a
   PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" join --remote ssh://host-a/path/to/default.git \
     --member m4-air --opt-in --auto-quota --reserve-pct 20 --max-contribution-pct 40 --allowed-repo app-core
   ```
2. **Teammates / small team**:
   Create a private empty Git repo (GitHub/GitLab/Gitea, JSON only, force push
   disabled). Host runs `init --member dev-a --remote <git-url>` and shares the
   printed `join_command`. Teammates run `join --auto-quota` and leave with `withdraw`.

`--auto-quota` reads real local Codex/Claude telemetry via `swarm_it.py census --skip-remote`
(optional `--auto-pool <id>`; defaults to highest usable eligible pool). Missing,
stale, or reserve-capped telemetry fails closed and prompts for `--remaining-pct <N>`.

## Quota Bridge (`SWARM_IT_REMOTE_CLI`)

```text
reserve = max(10.0%, team.reserve_floor_pct, member.reserve_pct)
usable  = max(0, min(remaining - reserve, max_contribution - contributed) - inflight)
```

`quota status` auto-fetches when `last_sync.json` is missing or `> 30s` old
(timeout `<= 3s`, offline fallback marks `stale_cache`). Pass `--no-sync` for
strictly offline checks.

```bash
export SWARM_IT_REMOTE_CLI="<skill_dir>/scripts/swarm_it_team.py"
PYTHONDONTWRITEBYTECODE=1 python3 -B "<skill_dir>/scripts/swarm_it.py" census --skip-local
```

Eligible peers emit `remaining_pct = 10 + usable` with `effective_stop_below_pct = 10.0`.

## Workflow & CAS Semantics

1. `init --member <id> [--remote <url>] [--team-repo <dir>]`: prints `join_command`; omitting `--team-id` adopts remote ID (mismatch fails closed).
2. `join --remote <url> --member <id> --opt-in (--auto-quota | --remaining-pct <N>) --max-contribution-pct <N> --allowed-repo <repo>`: 1-step `init` + `advertise` (`team/` prefix default).
3. `submit --tasks examples/sample_team_tasks.json` (`id` or `task_id`; rejects `HEAD` and cycles).
4. `claim --task-id <id>` (or `--next`): non-rewind CAS push with pending receipt recovery; work on `<claim.branch>`, commit, push.
5. `complete --task-id <id> --commit <sha> [--used-pct 4] [--repo-dir <wt>]`: fenced by `claim_id`, `epoch`, active lease.
6. Verifier repo: `git fetch origin`, then `verify --task-id <id> --repo-dir <wt>` (independent reviewer; preserves `PASS`).
7. `withdraw [--in-flight keep|release]` (writes local `WITHDRAWN` first) and `status [--sync] [--format md|json]`.

## Trust Boundary

Plain Git stops accidental overwrites, duplicate claims, and stale leases, not
a malicious remote or forged JSON. Disable force push and restrict push access.
