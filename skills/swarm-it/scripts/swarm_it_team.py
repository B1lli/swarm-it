#!/usr/bin/env python3
"""swarm_it_team.py: Optional Git-based team federation companion for swarm-it.

Pure Python 3.9+ stdlib + git CLI. Zero daemons, zero central servers, zero
credential sharing. Integrates with `swarm_it.py census` via SWARM_IT_REMOTE_CLI
(`[script, "quota", "status"]` reading SWARM_IT_TEAM_REPO).
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import math
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple, Union

# Prevent direct shebang execution (e.g. SWARM_IT_REMOTE_CLI) from writing __pycache__.
sys.dont_write_bytecode = True

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from swarm_it_lib import io_safety as _io  # noqa: E402
from swarm_it_lib import ops as _ops  # noqa: E402

TEAM_REPO_ENV = "SWARM_IT_TEAM_REPO"
TEAM_SCHEMA = 1
DEFAULT_REF = "refs/heads/main"
RESERVE_FLOOR_BP = 1000  # 10.00% hard floor (INV-3)
RESERVE_FLOOR_PCT = 10.0
DEFAULT_LEASE_SEC = 14400
MAX_LEASE_SEC = 86400
DEFAULT_CLOCK_SKEW_SEC = 300
DEFAULT_HEARTBEAT_TTL_SEC = 21600
DEFAULT_CACHE_STALE_SEC = 900
DEFAULT_AUTO_SYNC_SEC = 30.0
DEFAULT_FETCH_TIMEOUT_SEC = 5.0
DEFAULT_AUTO_FETCH_TIMEOUT_SEC = 3.0
DEFAULT_VERIFY_TIMEOUT_SEC = 60.0
MAX_JSON_BYTES = 65536
MAX_CHANGED_FILES = 200
MAX_CAS_TRIES = 8
MAX_BACKOFF_SEC = 4.0
DEFAULT_TASK_BUDGET_PCT = 5.0
DEFAULT_MAX_TASKS = 50
DEFAULT_MAX_CONCURRENT = 3
GIT_IDENTITY_NAME = "swarm-it-team"
GIT_IDENTITY_EMAIL = "noreply@localhost"

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_HEX_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_TOKEN_RE = re.compile(r"^[0-9a-f]{16,64}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_FLAGSHIP_TOK_RE = re.compile(r"(?:opus|o3|o1|gpt-5|gemini-pro|flagship|codex|claude)", re.I)
_LEAN_TOK_RE = re.compile(r"(?:flash|lite|haiku|lean|mini|nano)", re.I)
_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9._:/@+\-=]+$")
_LOCAL_QUOTA_SOURCES = frozenset({"codex_telemetry", "claude_telemetry"})
_TIERS = frozenset({"T1", "T2", "T3", "T4"})
_MODEL_TIERS = frozenset({"flagship", "standard", "lean"})
_SIZE_BUDGET_PCT = {"S": 2.0, "M": 5.0, "L": 10.0}
_CLAIM_STATES = frozenset({"active", "released", "done"})
_RESULT_STATUSES = frozenset({"completed", "failed", "blocked"})
_VERDICTS = frozenset({"PASS", "DRIFT", "BLOCK"})
_CONTRACT_KEYS = frozenset({"expected_files", "min_bytes", "json_validate", "summary_field"})

_TEAM_KEYS = frozenset(
    {
        "schema", "team_id", "ref", "reserve_floor_pct", "authorized_paid",
        "reset_policy", "default_lease_sec", "clock_skew_sec", "heartbeat_ttl_sec",
    }
)
_MEMBER_KEYS = frozenset(
    {
        "schema", "member_id", "epoch", "opt_in", "status", "authorized_paid",
        "updated_at", "max_tasks", "max_concurrent", "allowed_repos",
        "allowed_branch_prefixes", "quotas",
    }
)
_QUOTA_KEYS = frozenset(
    {
        "provider", "model_tier", "remaining_pct", "reserve_pct",
        "max_contribution_pct", "contributed_pct", "reset_at", "measured_at",
        "expires_at", "is_metered_paid", "authorized_paid",
    }
)
_TASK_KEYS = frozenset(
    {
        "schema", "task_id", "submitter", "repo", "base_ref", "branch_prefix",
        "write_scope", "depends_on", "tier", "priority", "size", "budget_pct",
        "prefer", "output_contract", "max_diff_lines", "brief_path", "summary",
        "allow_gitlinks", "created_at",
    }
)
_CLAIM_KEYS = frozenset(
    {
        "schema", "task_id", "claim_id", "epoch", "member_id", "member_epoch",
        "state", "claimed_at", "expires_at", "branch", "reserved_bp",
        "base_oid", "used_pct", "released_at", "completed_at",
    }
)
_RESULT_KEYS = frozenset(
    {
        "schema", "task_id", "claim_id", "epoch", "member_id", "branch",
        "commit_oid", "base_oid", "status", "completed_at", "used_pct",
        "scope_verdict", "contract_ok", "changed_files", "changed_files_total",
        "summary",
    }
)
_VERDICT_KEYS = frozenset(
    {
        "schema", "task_id", "claim_id", "epoch", "commit_oid", "base_oid",
        "verifier", "verdict", "contract_ok", "changed_files",
        "changed_files_total", "verified_at", "reason",
    }
)
_BUCKET_KEYS = {
    "team": _TEAM_KEYS, "members": _MEMBER_KEYS, "tasks": _TASK_KEYS,
    "claims": _CLAIM_KEYS, "results": _RESULT_KEYS, "verdicts": _VERDICT_KEYS,
}


class TeamError(RuntimeError):
    """Domain error mapped to a stable non-zero exit code."""

    def __init__(self, code: str, message: str, exit_code: int = 2) -> None:
        clean = _io.cjk_boundary_redact(str(message))[:240]
        super().__init__(clean)
        self.code = code
        self.message = clean
        self.exit_code = exit_code


# ---------------------------------------------------------------------------
# Time, validation, redaction, and quota math helpers
# ---------------------------------------------------------------------------

def _is_int(v: Any) -> bool:
    return type(v) is int


def _is_num(v: Any) -> bool:
    return type(v) in (int, float) and math.isfinite(float(v))


def _now_ts(now_override: Optional[str] = None) -> float:
    if now_override:
        ts = _parse_ts(now_override)
        if ts is None:
            raise TeamError("BAD_TIMESTAMP", "invalid --now timestamp")
        return ts
    return dt.datetime.now(dt.timezone.utc).timestamp()


def _parse_ts(val: Any) -> Optional[float]:
    if not isinstance(val, str) or not val.strip():
        return None
    s = val.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def _fmt_iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_bp(val: Any, name: str, *, lo: int = 0, hi: int = 10000, mode: str = "nearest") -> int:
    if not _is_num(val):
        raise TeamError("BAD_NUMBER", f"{name} must be a finite number")
    f = float(val)
    if f < (lo / 100.0) or f > (hi / 100.0):
        raise TeamError("OUT_OF_RANGE", f"{name} must be in [{lo / 100.0}, {hi / 100.0}]")
    scaled = f * 100.0
    if mode == "floor":
        bp = int(math.floor(scaled + 1e-9))
    elif mode == "ceil":
        bp = int(math.ceil(scaled - 1e-9))
    else:
        bp = int(round(scaled))
    if bp < lo or bp > hi:
        raise TeamError("OUT_OF_RANGE", f"{name} must be in [{lo / 100.0}, {hi / 100.0}]")
    return bp


def _check_id(raw: Any, label: str = "id") -> str:
    if not isinstance(raw, str) or not _ID_RE.match(raw) or ".." in raw:
        raise TeamError("BAD_ID", f"invalid {label}")
    return raw


def _check_clean_str(raw: Any, label: str, max_len: int = 240, *, allow_empty: bool = False) -> str:
    if not isinstance(raw, str):
        raise TeamError("BAD_INPUT", f"{label} must be string")
    if _CTRL_RE.search(raw):
        raise TeamError("BAD_INPUT", f"{label} contains control characters")
    s = raw.strip()
    if not allow_empty and not s:
        raise TeamError("BAD_INPUT", f"{label} must be non-empty")
    if len(s) > max_len:
        raise TeamError("BAD_INPUT", f"{label} exceeds {max_len} chars")
    if _io.cjk_boundary_redact(s) != s:
        raise TeamError("LEAK_BLOCKED", f"{label} contains sensitive data (secret, email, or home path)", 3)
    return s


def _sanitize_text(raw: str, max_len: int = 200) -> str:
    no_ctrl = _CTRL_RE.sub(" ", str(raw))
    return _io.cjk_boundary_redact(no_ctrl).strip()[:max_len]


def _check_keys(obj: Any, allowed: Union[Set[str], FrozenSet[str]], label: str) -> Dict[str, Any]:
    if not isinstance(obj, dict):
        raise TeamError("BAD_SCHEMA", f"{label} must be a JSON object")
    extra = sorted(set(obj.keys()) - set(allowed))
    if extra:
        raise TeamError("UNKNOWN_KEY", f"{label} has unexpected keys: {extra}")
    return obj


def _is_valid_branch_name(branch: str) -> bool:
    if (
        not branch
        or len(branch) > 200
        or branch.startswith("-")
        or branch in ("HEAD", "@")
        or "@{" in branch
        or _CTRL_RE.search(branch)
    ):
        return False
    try:
        proc = subprocess.run(
            ["git", "check-ref-format", f"refs/heads/{branch}"],
            capture_output=True, text=True, env=_safe_git_env(), timeout=2.0, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _check_branch_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or len(prefix) > 120 or _CTRL_RE.search(prefix) or not prefix.endswith("/"):
        raise TeamError("BAD_PREFIX", "branch prefix must be <=120 chars and end with '/'")
    if prefix.startswith(("-", "/")) or ".." in prefix or "\\" in prefix or "*" in prefix or "@{" in prefix:
        raise TeamError("BAD_PREFIX", "unsafe branch prefix")
    if not _is_valid_branch_name(prefix + "probe"):
        raise TeamError("BAD_PREFIX", "invalid branch prefix")
    return prefix


def _check_branch_name(branch: str) -> str:
    if not isinstance(branch, str) or not _is_valid_branch_name(branch):
        raise TeamError("BAD_BRANCH", "invalid branch name")
    return branch


def _check_oid_or_ref(val: str, label: str = "base_ref") -> str:
    s = _check_clean_str(val, label, 128)
    if s in ("HEAD", "@") or "@{" in s or s.startswith("-") or "\\" in s or ".." in s:
        raise TeamError("BAD_REF", f"ambiguous or unsafe {label}")
    if _HEX_RE.match(s):
        return s
    if not _is_valid_branch_name(s):
        raise TeamError("BAD_REF", f"invalid {label}")
    return s


def _has_sensitive_segment(path_str: str) -> bool:
    return any(_io.is_sensitive_filename(seg) for seg in path_str.replace("\\", "/").split("/") if seg)


def _parse_scope(raw: str, default_repo: str) -> Tuple[str, str]:
    """Canonicalize 'repo:path' or bare 'path' into (repo_id, norm_rel_path)."""
    if not isinstance(raw, str) or len(raw) > 220 or _CTRL_RE.search(raw) or "\\" in raw:
        raise TeamError("BAD_SCOPE", "unsafe write_scope entry")
    s = raw.strip()
    repo_part, path_part = s.split(":", 1) if ":" in s else (default_repo, s)
    repo_id = _check_id(repo_part, "scope repo")
    p = path_part.strip()
    if p in ("", "*", "**"):
        return (repo_id, "")
    while p.startswith("./"):
        p = p[2:]
    if p.endswith("/**"):
        p = p[:-3]
    elif p.endswith("/*"):
        p = p[:-2]
    p = p.rstrip("/")
    if not p or p in ("*", "**"):
        return (repo_id, "")
    if any(ch in p for ch in ("*", "?", "[", "]")):
        raise TeamError("BAD_SCOPE", "glob wildcards are not allowed inside write_scope paths")
    if not _io.is_safe_rel_path(p):
        raise TeamError("BAD_SCOPE", "traversal or unsafe path in write_scope")
    norm = _io.norm_rel_posix(p).rstrip("/")
    if not norm or norm == ".." or norm.startswith("../") or "/../" in norm:
        raise TeamError("BAD_SCOPE", "escaped path in write_scope")
    if _has_sensitive_segment(norm):
        raise TeamError("SENSITIVE_SCOPE", "sensitive path rejected in write_scope", 3)
    return (repo_id, norm)


def _canonical_scope_str(raw: str, default_repo: str) -> str:
    repo_id, path = _parse_scope(raw, default_repo)
    out = f"{repo_id}:{path}" if path else f"{repo_id}:"
    if len(out) > 220:
        raise TeamError("BAD_SCOPE", "write_scope exceeds 220 chars")
    return out


def _scopes_collide(a: Tuple[str, str], b: Tuple[str, str]) -> bool:
    """Component-aware collision: src/a and src/ab do NOT collide."""
    if a[0] != b[0]:
        return False
    pa, pb = a[1], b[1]
    return not pa or not pb or pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/")


def _any_scope_collision(
    scopes_a: Sequence[Tuple[str, str]], scopes_b: Sequence[Tuple[str, str]]
) -> Optional[str]:
    for sa in scopes_a:
        for sb in scopes_b:
            if _scopes_collide(sa, sb):
                return f"{sa[0]}:{sa[1]}"
    return None


def _check_dag_acyclic(tasks: Dict[str, Dict[str, Any]]) -> None:
    """Iterative Kahn topological sort (handles arbitrarily deep chains)."""
    indeg: Dict[str, int] = {tid: 0 for tid in tasks}
    adj: Dict[str, List[str]] = {tid: [] for tid in tasks}
    for tid, task in tasks.items():
        for dep in task.get("depends_on") or []:
            if dep in tasks:
                adj[dep].append(tid)
                indeg[tid] += 1
    q = collections.deque(sorted(tid for tid, d in indeg.items() if d == 0))
    seen = 0
    while q:
        u = q.popleft()
        seen += 1
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)
    if seen != len(tasks):
        cyc = sorted(tid for tid, d in indeg.items() if d > 0)
        raise TeamError("DAG_CYCLE", f"dependency cycle detected involving {cyc[0]}", 3)


def _compute_quota_bp(
    quota: Dict[str, Any], *, outstanding_bp: int = 0, floor_bp: int = RESERVE_FLOOR_BP
) -> Tuple[int, int, int, int, List[str]]:
    """Return (remaining_bp, reserve_bp, cap_avail_bp, usable_bp, reasons)."""
    reasons: List[str] = []
    if bool(quota.get("is_metered_paid")) or bool(quota.get("authorized_paid")):
        reasons.append("paid_not_allowed")
    rem_bp = _to_bp(quota.get("remaining_pct", 0.0), "remaining_pct", mode="floor")
    raw_res_bp = _to_bp(quota.get("reserve_pct", RESERVE_FLOOR_PCT), "reserve_pct", mode="ceil")
    res_bp = max(RESERVE_FLOOR_BP, floor_bp, raw_res_bp)
    max_c_bp = _to_bp(quota.get("max_contribution_pct", 0.0), "max_contribution_pct", mode="floor")
    contrib_bp = _to_bp(quota.get("contributed_pct", 0.0), "contributed_pct", mode="ceil")
    rem_avail_bp = max(0, rem_bp - res_bp)
    cap_avail_bp = max(0, max_c_bp - contrib_bp)
    usable_bp = max(0, min(rem_avail_bp, cap_avail_bp) - max(0, outstanding_bp))
    if rem_avail_bp <= 0:
        reasons.append("at_or_below_reserve")
    elif cap_avail_bp <= 0:
        reasons.append("contribution_cap_reached")
    elif usable_bp <= 0:
        reasons.append("reserved_by_inflight")
    if "paid_not_allowed" in reasons:
        usable_bp = 0
    return (rem_bp, res_bp, cap_avail_bp, usable_bp, reasons)


def _claim_blocks_others(claim: Dict[str, Any], now: float, skew_sec: int) -> bool:
    if claim.get("state") != "active":
        return False
    exp_ts = _parse_ts(claim.get("expires_at"))
    return exp_ts is not None and now <= (exp_ts + skew_sec)


def _member_outstanding_bp(claims: Dict[str, Dict[str, Any]], member_id: str, now: float, skew_sec: int) -> int:
    return sum(
        int(c["reserved_bp"])
        for c in claims.values()
        if c.get("member_id") == member_id and _claim_blocks_others(c, now, skew_sec)
    )


def _member_task_counts(
    claims: Dict[str, Dict[str, Any]], member_id: str, now: float, skew_sec: int
) -> Tuple[int, int]:
    active = 0
    total = 0
    for c in claims.values():
        if c.get("member_id") != member_id:
            continue
        if _claim_blocks_others(c, now, skew_sec):
            active += 1
            total += 1
        elif c.get("state") == "done":
            total += 1
    return (active, total)


def _redact_json_strings(obj: Any, label: str) -> None:
    if isinstance(obj, str):
        _check_clean_str(obj, label, max_len=240, allow_empty=True)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _redact_json_strings(item, f"{label}[{idx}]")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _redact_json_strings(str(k), f"{label}.key")
            _redact_json_strings(v, f"{label}.{k}")


def _public_provider_label(raw_prov: str, model_tier: str) -> str:
    """Map provider + tier so untouched swarm_it.py infer_pool_tier matches exact tier."""
    if model_tier == "lean":
        base = re.sub(r"-+", "-", _FLAGSHIP_TOK_RE.sub("", raw_prov)).strip("-._") or "team"
        return base if _LEAN_TOK_RE.search(base) else f"{base}-lean"
    if model_tier == "standard":
        base = re.sub(r"-+", "-", _LEAN_TOK_RE.sub("", _FLAGSHIP_TOK_RE.sub("", raw_prov))).strip("-._") or "team"
        return base if "sonnet" in base.lower() else f"{base}-sonnet"
    return raw_prov


# ---------------------------------------------------------------------------
# Hardened Git plumbing (no working-tree checkout of coordination repo)
# ---------------------------------------------------------------------------

def _safe_git_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env: Dict[str, str] = {}
    for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSH_AUTH_SOCK"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(
        {
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_LITERAL_PATHSPECS": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "https:ssh:file",
            "GIT_AUTHOR_NAME": GIT_IDENTITY_NAME,
            "GIT_AUTHOR_EMAIL": GIT_IDENTITY_EMAIL,
            "GIT_COMMITTER_NAME": GIT_IDENTITY_NAME,
            "GIT_COMMITTER_EMAIL": GIT_IDENTITY_EMAIL,
        }
    )
    if extra:
        env.update(extra)
    return env


def _git(
    git_dir: Optional[pathlib.Path],
    args: Sequence[str],
    *,
    input_bytes: Optional[bytes] = None,
    timeout_sec: float = 10.0,
    work_tree: Optional[pathlib.Path] = None,
    extra_env: Optional[Dict[str, str]] = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    cmd = [
        "git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotepath=false",
        "-c", "submodule.recurse=false", "-c", "core.fsmonitor=false",
        "-c", "diff.external=", "-c", "diff.ignoreSubmodules=none",
    ]
    if work_tree is not None:
        cmd.extend(["-C", str(work_tree)])
    elif git_dir is not None:
        cmd.extend(["--git-dir", str(git_dir)])
    cmd.extend(args)
    try:
        proc = subprocess.run(
            cmd, input=input_bytes, capture_output=True, timeout=timeout_sec,
            env=_safe_git_env(extra_env), check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TeamError("GIT_TIMEOUT", f"git {args[0]} timed out", 4) from exc
    except OSError as exc:
        raise TeamError("GIT_ERROR", f"git invocation failed: {type(exc).__name__}", 4) from exc
    if check and proc.returncode != 0:
        err = _sanitize_text(proc.stderr.decode("utf-8", errors="replace"), 200)
        raise TeamError("GIT_ERROR", f"git {args[0]} failed: {err}", 4)
    return proc


def _resolve_git_dir(repo_path: pathlib.Path) -> pathlib.Path:
    rp = repo_path.expanduser().resolve()
    if not rp.exists():
        raise TeamError("REPO_MISSING", f"team repo not found: {rp.name}", 2)
    if (rp / "HEAD").is_file() and (rp / "objects").is_dir():
        return rp
    dot_git = rp / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        out = _git(None, ["rev-parse", "--git-dir"], work_tree=rp, check=True).stdout.decode("utf-8").strip()
        p = pathlib.Path(out)
        return p if p.is_absolute() else (rp / p).resolve()
    raise TeamError("BAD_REPO", f"not a git repository: {rp.name}", 2)


def _local_dir(git_dir: pathlib.Path) -> pathlib.Path:
    return git_dir / "swarm-team"


def _policy_path(git_dir: pathlib.Path) -> pathlib.Path:
    return _local_dir(git_dir) / "policy.json"


def _withdrawn_flag(git_dir: pathlib.Path) -> pathlib.Path:
    return _local_dir(git_dir) / "WITHDRAWN"


def _sync_meta_path(git_dir: pathlib.Path) -> pathlib.Path:
    return _local_dir(git_dir) / "last_sync.json"


def _receipt_path(git_dir: pathlib.Path, task_id: str, *, pending: bool = False) -> pathlib.Path:
    suf = ".pending.json" if pending else ".json"
    return _local_dir(git_dir) / "receipts" / f"{_check_id(task_id, 'task_id')}{suf}"


def _validate_ref_full(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.startswith("refs/heads/"):
        raise TeamError("BAD_REF", "invalid coordination ref", 2)
    return f"refs/heads/{_check_branch_name(raw[len('refs/heads/'):])}"


def _load_policy(git_dir: pathlib.Path) -> Dict[str, Any]:
    pp = _policy_path(git_dir)
    if not pp.is_file() or pp.is_symlink():
        raise TeamError("NOT_INITIALIZED", "local team policy missing; run init first", 2)
    data = _io.read_json_strict(str(pp))
    if not isinstance(data, dict):
        raise TeamError("BAD_POLICY", "policy.json must be an object", 2)
    if data.get("ref") is not None:
        data["ref"] = _validate_ref_full(data["ref"])
    return data


def _read_json_opt(path: pathlib.Path) -> Optional[Dict[str, Any]]:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = _io.read_json_strict(str(path))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _unlink_quiet(path: pathlib.Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _default_team_repo() -> pathlib.Path:
    return _io.xdg_data_dir() / "team" / "default.git"


def _resolve_repo_arg(team_repo: Optional[str]) -> pathlib.Path:
    raw = team_repo or os.environ.get(TEAM_REPO_ENV, "")
    return pathlib.Path(raw) if raw else _default_team_repo()


def _resolve_ctx(
    team_repo: Optional[str], member_override: Optional[str] = None, *, key: str = "member_id"
) -> Tuple[pathlib.Path, Dict[str, Any], str, str]:
    git_dir = _resolve_git_dir(_resolve_repo_arg(team_repo))
    pol = _load_policy(git_dir)
    mid = _check_id(member_override or pol.get("member_id"), key)
    return (git_dir, pol, mid, str(pol.get("ref") or DEFAULT_REF))


def _shell_arg(val: str) -> str:
    return val if _SAFE_ARG_RE.match(val) else "'" + val.replace("'", "'\\''") + "'"


def _render_join_command(remote: Optional[str]) -> str:
    return (
        f"PYTHONDONTWRITEBYTECODE=1 python3 -B swarm_it_team.py join "
        f"--remote {_shell_arg(remote) if remote else '<git-url>'} "
        "--member <member-id> --opt-in --auto-quota "
        "--reserve-pct 20 --max-contribution-pct 40 --allowed-repo <repo-id>"
    )


def _save_policy(git_dir: pathlib.Path, policy: Dict[str, Any]) -> None:
    _io.atomic_write_text_durable(str(_policy_path(git_dir)), json.dumps(policy, indent=2) + "\n", mode=0o600)


def _record_sync_meta(git_dir: pathlib.Path, ref: str, tip: Optional[str]) -> None:
    meta = {"ref": ref, "tip": tip, "synced_at": time.time()}
    _io.atomic_write_text_durable(str(_sync_meta_path(git_dir)), json.dumps(meta) + "\n", mode=0o600)


def _sync_age_sec(git_dir: pathlib.Path, ref: str, *, expected_tip: Optional[str] = None,
                  check_tip: bool = False) -> Optional[float]:
    meta = _read_json_opt(_sync_meta_path(git_dir))
    if not meta or meta.get("ref") != ref or (check_tip and meta.get("tip") != expected_tip):
        return None
    st = meta.get("synced_at")
    return max(0.0, time.time() - float(st)) if _is_num(st) else None


def _is_sync_cache_stale(git_dir: pathlib.Path, ref: str, tip: Optional[str]) -> bool:
    if not _has_origin(git_dir):
        return False
    age = _sync_age_sec(git_dir, ref, expected_tip=tip, check_tip=True)
    return age is None or age > DEFAULT_CACHE_STALE_SEC


def _fetch_tip_locked(
    git_dir: pathlib.Path, ref: str, *, timeout_sec: float = DEFAULT_FETCH_TIMEOUT_SEC,
    lock_timeout_sec: float = 10.0,
) -> Optional[str]:
    with _io.file_lock(str(_local_dir(git_dir) / "team.lock"), timeout_sec=lock_timeout_sec):
        return _fetch_tip(git_dir, ref, timeout_sec=timeout_sec)


def _has_origin(git_dir: pathlib.Path) -> bool:
    proc = _git(git_dir, ["remote", "get-url", "origin"], check=False)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _tracking_ref(ref: str) -> str:
    full = _validate_ref_full(ref)
    return f"refs/remotes/origin/{full[len('refs/heads/'):]}"


def _local_tip(git_dir: pathlib.Path, ref: str) -> Optional[str]:
    tref = _tracking_ref(ref) if _has_origin(git_dir) else _validate_ref_full(ref)
    proc = _git(git_dir, ["rev-parse", "--verify", tref], check=False)
    if proc.returncode != 0:
        return None
    oid = proc.stdout.decode("utf-8").strip()
    return oid if _HEX_RE.match(oid) else None


def _fetch_tip(git_dir: pathlib.Path, ref: str, *, timeout_sec: float = DEFAULT_FETCH_TIMEOUT_SEC) -> Optional[str]:
    """Fetch authoritative ref without '+' (so history rewind/delete fails closed)."""
    full = _validate_ref_full(ref)
    if not _has_origin(git_dir):
        return _local_tip(git_dir, full)
    deadline = time.monotonic() + timeout_sec
    ls_out = _git(git_dir, ["ls-remote", "--heads", "origin", "--", full], timeout_sec=timeout_sec, check=True)
    if not ls_out.stdout.strip():
        if _local_tip(git_dir, full) is not None:
            raise TeamError("REWIND_OR_FETCH", "remote ref disappeared (possible history wipe)", 4)
        _record_sync_meta(git_dir, full, None)
        return None
    tref = _tracking_ref(full)
    rem_t = max(0.2, deadline - time.monotonic())
    proc = _git(git_dir, ["fetch", "--no-tags", "origin", f"{full}:{tref}"], timeout_sec=rem_t, check=False)
    if proc.returncode != 0:
        err = _sanitize_text(proc.stderr.decode("utf-8", errors="replace"), 200)
        raise TeamError("REWIND_OR_FETCH", f"fetch failed closed (possible rewind): {err}", 4)
    oid = _git(git_dir, ["rev-parse", "--verify", tref], check=True).stdout.decode("utf-8").strip()
    if not _HEX_RE.match(oid):
        raise TeamError("BAD_OID", "invalid fetched tip OID", 4)
    _record_sync_meta(git_dir, full, oid)
    return oid


def _is_ancestor(git_dir: pathlib.Path, anc: str, desc: str) -> bool:
    if not _HEX_RE.match(anc) or not _HEX_RE.match(desc):
        return False
    return _git(git_dir, ["merge-base", "--is-ancestor", anc, desc], check=False).returncode == 0


def _known_coord_path(rel: str) -> Optional[Tuple[str, str]]:
    if rel == "team.json":
        return ("team", "team")
    parts = rel.split("/")
    if len(parts) != 2 or not parts[1].endswith(".json"):
        return None
    bucket, fname = parts[0], parts[1][:-5]
    if bucket not in ("members", "tasks", "claims", "results", "verdicts"):
        return None
    if not _ID_RE.match(fname) or ".." in fname:
        return None
    return (bucket, fname)


def _read_blobs(git_dir: pathlib.Path, oids: Sequence[str]) -> Dict[str, bytes]:
    if not oids:
        return {}
    uniq = sorted(set(oids))
    proc = _git(git_dir, ["cat-file", "--batch"], input_bytes=("\n".join(uniq) + "\n").encode("ascii"), check=True)
    out: Dict[str, bytes] = {}
    buf = proc.stdout
    pos = 0
    for _ in uniq:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            break
        hdr = buf[pos:nl].decode("ascii", errors="replace").split()
        pos = nl + 1
        if len(hdr) < 2 or hdr[1] == "missing":
            continue
        if len(hdr) < 3 or not hdr[2].isdigit():
            break
        oid, otype, sz = hdr[0], hdr[1], int(hdr[2])
        if pos + sz > len(buf):
            break
        if otype == "blob" and 0 <= sz <= MAX_JSON_BYTES:
            out[oid] = buf[pos : pos + sz]
        pos += sz + 1
    return out


def _is_str_list(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _validate_loaded_record(bucket: str, name: str, obj: Dict[str, Any]) -> bool:
    if not isinstance(obj, dict) or type(obj.get("schema")) is not int or obj.get("schema") != TEAM_SCHEMA:
        return False
    if set(obj.keys()) - _BUCKET_KEYS[bucket]:
        return False
    id_field = {"members": "member_id", "tasks": "task_id", "claims": "task_id",
                "results": "task_id", "verdicts": "task_id"}.get(bucket)
    if id_field and obj.get(id_field) != name:
        return False
    try:
        _redact_json_strings(obj, bucket)
        if bucket == "team":
            if (
                not isinstance(obj.get("team_id"), str)
                or not _ID_RE.match(obj["team_id"])
                or not _is_num(obj.get("reserve_floor_pct"))
                or type(obj.get("authorized_paid")) is not bool
                or obj.get("reset_policy") != "NO_RESET_FOREVER"
                or not _is_int(obj.get("default_lease_sec"))
                or not _is_int(obj.get("clock_skew_sec"))
                or not _is_int(obj.get("heartbeat_ttl_sec"))
            ):
                return False
        elif bucket == "members":
            if (
                not _is_int(obj.get("epoch")) or obj["epoch"] < 1
                or type(obj.get("opt_in")) is not bool
                or obj.get("status") not in ("active", "withdrawn")
                or type(obj.get("authorized_paid")) is not bool
                or _parse_ts(obj.get("updated_at")) is None
                or not _is_int(obj.get("max_tasks")) or obj["max_tasks"] < 0
                or not _is_int(obj.get("max_concurrent")) or obj["max_concurrent"] < 0
                or not _is_str_list(obj.get("allowed_repos"))
                or not _is_str_list(obj.get("allowed_branch_prefixes"))
                or not isinstance(obj.get("quotas"), list)
            ):
                return False
            for q in obj["quotas"]:
                if (
                    not isinstance(q, dict) or (set(q.keys()) - _QUOTA_KEYS)
                    or not isinstance(q.get("provider"), str)
                    or q.get("model_tier") not in _MODEL_TIERS
                    or not _is_num(q.get("remaining_pct"))
                    or not _is_num(q.get("reserve_pct"))
                    or not _is_num(q.get("max_contribution_pct"))
                    or not _is_num(q.get("contributed_pct"))
                ):
                    return False
        elif bucket == "tasks":
            if (
                not isinstance(obj.get("repo"), str) or not _ID_RE.match(obj["repo"])
                or not isinstance(obj.get("submitter"), str) or not _ID_RE.match(obj["submitter"])
                or not isinstance(obj.get("base_ref"), str)
                or not isinstance(obj.get("branch_prefix"), str)
                or not _is_str_list(obj.get("write_scope"))
                or not _is_str_list(obj.get("depends_on"))
                or obj.get("tier") not in _TIERS
                or not _is_int(obj.get("priority"))
                or not _is_num(obj.get("budget_pct"))
            ):
                return False
        elif bucket == "claims":
            rb = obj.get("reserved_bp")
            if (
                obj.get("state") not in _CLAIM_STATES
                or not _is_int(obj.get("epoch")) or obj["epoch"] < 1
                or not _is_int(rb) or rb < 0 or rb > 10000
                or not isinstance(obj.get("claim_id"), str) or not _TOKEN_RE.match(obj["claim_id"])
                or not isinstance(obj.get("member_id"), str) or not _ID_RE.match(obj["member_id"])
                or not isinstance(obj.get("branch"), str)
                or _parse_ts(obj.get("expires_at")) is None
            ):
                return False
        elif bucket == "results":
            if (
                obj.get("status") not in _RESULT_STATUSES
                or not _is_int(obj.get("epoch")) or obj["epoch"] < 1
                or not isinstance(obj.get("claim_id"), str) or not _TOKEN_RE.match(obj["claim_id"])
                or not isinstance(obj.get("member_id"), str) or not _ID_RE.match(obj["member_id"])
                or not isinstance(obj.get("commit_oid"), str) or not _HEX_RE.match(obj["commit_oid"])
            ):
                return False
        elif bucket == "verdicts":
            if (
                obj.get("verdict") not in _VERDICTS
                or type(obj.get("contract_ok")) is not bool
                or not _is_int(obj.get("epoch")) or obj["epoch"] < 1
                or not isinstance(obj.get("claim_id"), str) or not _TOKEN_RE.match(obj["claim_id"])
                or not isinstance(obj.get("commit_oid"), str) or not _HEX_RE.match(obj["commit_oid"])
                or not isinstance(obj.get("verifier"), str) or not _ID_RE.match(obj["verifier"])
            ):
                return False
    except TeamError:
        return False
    return True


def _load_state(git_dir: pathlib.Path, tip: Optional[str]) -> Dict[str, Any]:
    state: Dict[str, Any] = {
        "team": None, "members": {}, "tasks": {}, "claims": {},
        "results": {}, "verdicts": {}, "ignored": [], "unknown_files": [],
    }
    if not tip:
        return state
    proc = _git(git_dir, ["ls-tree", "-r", "-z", "-l", tip], check=True)
    entries: List[Tuple[str, str, str]] = []
    for rec in proc.stdout.split(b"\x00"):
        if not rec or b"\t" not in rec:
            continue
        meta, raw_path = rec.split(b"\t", 1)
        rel = raw_path.decode("utf-8", errors="replace")
        parts = meta.decode("ascii", errors="replace").split()
        slot = _known_coord_path(rel)
        if slot is None:
            state["unknown_files"].append(rel)
            continue
        if (
            len(parts) < 4
            or parts[0] != "100644"
            or parts[1] != "blob"
            or not parts[3].isdigit()
            or int(parts[3]) > MAX_JSON_BYTES
        ):
            state["ignored"].append(rel)
            continue
        entries.append((slot[0], slot[1], parts[2]))
    blobs = _read_blobs(git_dir, [e[2] for e in entries])
    for bucket, name, oid in entries:
        rel = "team.json" if bucket == "team" else f"{bucket}/{name}.json"
        raw = blobs.get(oid)
        if raw is None:
            state["ignored"].append(rel)
            continue
        try:
            obj = _io.loads_json_strict(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            state["ignored"].append(rel)
            continue
        if not isinstance(obj, dict) or not _validate_loaded_record(bucket, name, obj):
            state["ignored"].append(rel)
            continue
        if bucket == "team":
            state["team"] = obj
        else:
            state[bucket][name] = obj
    return state


def _encode_json(obj: Dict[str, Any], *, bucket: Optional[str] = None, name: Optional[str] = None) -> bytes:
    if bucket is not None and name is not None and not _validate_loaded_record(bucket, name, obj):
        raise TeamError("SCHEMA_WRITE_REJECT", f"refusing to write unreadable {bucket}/{name}", 3)
    return (json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _build_commit(
    git_dir: pathlib.Path, parent: Optional[str], updates: Dict[str, Optional[bytes]], message: str
) -> str:
    with tempfile.TemporaryDirectory(prefix="swarm-team-idx-") as tmp:
        idx_env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        if parent:
            _git(git_dir, ["read-tree", parent], extra_env=idx_env, check=True)
        for rel, data in sorted(updates.items()):
            slot = _known_coord_path(rel)
            if slot is None:
                raise TeamError("BAD_COORD_PATH", f"refusing to write unexpected path: {rel}", 3)
            if data is None:
                _git(git_dir, ["update-index", "--force-remove", "--", rel], extra_env=idx_env, check=True)
            else:
                if len(data) > MAX_JSON_BYTES:
                    raise TeamError("OVERSIZE_JSON", f"payload exceeds {MAX_JSON_BYTES} bytes: {rel}", 2)
                parsed = _io.loads_json_strict(data.decode("utf-8"))
                if not _validate_loaded_record(slot[0], slot[1], parsed):
                    raise TeamError("SCHEMA_WRITE_REJECT", f"record failed write-time validation: {rel}", 3)
                h = _git(git_dir, ["hash-object", "-w", "--stdin"], input_bytes=data, extra_env=idx_env, check=True)
                oid = h.stdout.decode("ascii").strip()
                _git(
                    git_dir,
                    ["update-index", "--add", "--cacheinfo", f"100644,{oid},{rel}"],
                    extra_env=idx_env, check=True,
                )
        tree_oid = _git(git_dir, ["write-tree"], extra_env=idx_env, check=True).stdout.decode("ascii").strip()
    args = ["commit-tree", tree_oid, *(["-p", parent] if parent else []), "-m", message]
    return _git(git_dir, args, check=True).stdout.decode("ascii").strip()


def _push_cas(git_dir: pathlib.Path, new_commit: str, expected_parent: Optional[str], ref: str) -> bool:
    full = _validate_ref_full(ref)
    if not _has_origin(git_dir):
        old_oid = expected_parent if expected_parent else ("0" * len(new_commit))
        return _git(git_dir, ["update-ref", full, new_commit, old_oid], check=False).returncode == 0
    err_txt = ""
    try:
        proc = _git(git_dir, ["push", "origin", "--", f"{new_commit}:{full}"], timeout_sec=10.0, check=False)
        if proc.returncode == 0:
            _git(git_dir, ["update-ref", _tracking_ref(full), new_commit], check=False)
            _record_sync_meta(git_dir, full, new_commit)
            return True
        err_txt = _sanitize_text(proc.stderr.decode("utf-8", errors="replace"), 200)
    except TeamError as exc:
        if exc.code != "GIT_TIMEOUT":
            raise
        err_txt = exc.message
    try:
        remote_tip = _fetch_tip(git_dir, full)
    except TeamError:
        raise TeamError("GIT_ERROR", f"push uncertain and refetch failed: {err_txt}", 4)
    if remote_tip and _is_ancestor(git_dir, new_commit, remote_tip):
        return True
    if remote_tip == expected_parent:
        raise TeamError("GIT_ERROR", f"push rejected without tip advance: {err_txt}", 4)
    return False


def _transact(
    git_dir: pathlib.Path,
    ref: str,
    mutate: Callable[[Dict[str, Any]], Tuple[Dict[str, Optional[bytes]], Any]],
    message: str,
    *,
    max_tries: int = MAX_CAS_TRIES,
    pre_push: Optional[Callable[[Any], None]] = None,
    on_commit: Optional[Callable[[Any], None]] = None,
    allow_corrupt: bool = False,
) -> Tuple[Optional[str], Any]:
    lock_p = _local_dir(git_dir) / "team.lock"
    with _io.file_lock(str(lock_p), timeout_sec=15.0):
        for attempt in range(max_tries):
            tip = _fetch_tip(git_dir, ref)
            state = _load_state(git_dir, tip)
            if not allow_corrupt and state["ignored"]:
                raise TeamError("CORRUPT_COORD_STATE", f"unreadable record blocks mutation: {state['ignored'][0]}", 4)
            updates, meta = mutate(state)
            if not updates:
                if on_commit:
                    on_commit(meta)
                return (tip, meta)
            new_commit = _build_commit(git_dir, tip, updates, message)
            if pre_push:
                pre_push(meta)
            if _push_cas(git_dir, new_commit, tip, ref):
                if on_commit:
                    on_commit(meta)
                return (new_commit, meta)
            cap_s = min(MAX_BACKOFF_SEC, 0.08 * (2 ** attempt))
            time.sleep((secrets.randbelow(1000) / 1000.0) * cap_s)
    raise TeamError("CAS_CONTENTION", "CAS push contention exhausted retries; do not start work", 4)


def _write_receipt(git_dir: pathlib.Path, task_id: str, receipt: Dict[str, Any], *, pending: bool = False) -> None:
    _io.atomic_write_text_durable(
        str(_receipt_path(git_dir, task_id, pending=pending)),
        json.dumps(receipt, indent=2) + "\n",
        mode=0o600,
    )


def _read_receipt(git_dir: pathlib.Path, task_id: str, *, pending: bool = False) -> Optional[Dict[str, Any]]:
    return _read_json_opt(_receipt_path(git_dir, task_id, pending=pending))


def _promote_pending_receipt(git_dir: pathlib.Path, task_id: str, receipt: Dict[str, Any]) -> None:
    _write_receipt(git_dir, task_id, receipt, pending=False)
    _unlink_quiet(_receipt_path(git_dir, task_id, pending=True))


# ---------------------------------------------------------------------------
# Eligibility & quota status (SWARM_IT_REMOTE_CLI contract)
# ---------------------------------------------------------------------------

def _team_policy_params(state: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """Return (floor_bp, default_lease_sec, skew_sec, ttl_sec) enforcing team.json."""
    team = state.get("team") or {}
    if team:
        if bool(team.get("authorized_paid")):
            raise TeamError("PAID_FORBIDDEN", "team.json enables authorized_paid", 3)
        if team.get("reset_policy") != "NO_RESET_FOREVER":
            raise TeamError("BAD_TEAM_POLICY", "team.json reset_policy must be NO_RESET_FOREVER", 3)
    floor_bp = max(
        RESERVE_FLOOR_BP,
        _to_bp(team.get("reserve_floor_pct", RESERVE_FLOOR_PCT), "reserve_floor_pct", mode="ceil"),
    )
    def_lease = max(60, min(MAX_LEASE_SEC, int(team.get("default_lease_sec", DEFAULT_LEASE_SEC))))
    skew_sec = max(0, min(3600, int(team.get("clock_skew_sec", DEFAULT_CLOCK_SKEW_SEC))))
    ttl_sec = max(60, int(team.get("heartbeat_ttl_sec", DEFAULT_HEARTBEAT_TTL_SEC)))
    return (floor_bp, def_lease, skew_sec, ttl_sec)


def _probe_local_quota(
    pool_id: Optional[str], *, reserve_pct: float, now_iso: Optional[str] = None
) -> Tuple[float, Optional[str], str, str, str]:
    """Read real local Codex/Claude telemetry via swarm_it.py census --skip-remote."""
    script = pathlib.Path(__file__).resolve().parent / "swarm_it.py"
    if not script.is_file():
        raise TeamError("AUTO_QUOTA_UNAVAILABLE", "swarm_it.py missing; pass --remaining-pct <N>", 2)
    cmd = [sys.executable, "-B", str(script), "census", "--skip-remote",
           "--reserve-pct", str(max(RESERVE_FLOOR_PCT, reserve_pct)), "--format", "json"]
    if now_iso:
        cmd.extend(["--now", now_iso])
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=10.0,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"), check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TeamError("AUTO_QUOTA_UNAVAILABLE",
                        f"local census failed ({type(exc).__name__}); pass --remaining-pct <N>", 2) from exc
    if proc.returncode != 0:
        raise TeamError("AUTO_QUOTA_UNAVAILABLE",
                        f"local census exit {proc.returncode}; pass --remaining-pct <N>", 2)
    try:
        payload = _io.loads_json_strict(proc.stdout)
    except ValueError as exc:
        raise TeamError("AUTO_QUOTA_UNAVAILABLE", "invalid local census JSON; pass --remaining-pct <N>", 2) from exc
    pools = [
        p for p in (payload.get("pools") if isinstance(payload, dict) else None) or []
        if isinstance(p, dict) and str(p.get("source") or "") in _LOCAL_QUOTA_SOURCES
    ]
    if pool_id:
        match = [p for p in pools if p.get("id") == pool_id]
        if not match:
            raise TeamError("AUTO_QUOTA_UNAVAILABLE",
                            f"local pool '{pool_id}' not found; pass --remaining-pct <N>", 2)
        pools = match
    elig = [
        p for p in pools
        if bool(p.get("eligible")) and _is_num(p.get("remaining_pct"))
        and "stale" not in (p.get("reasons") or []) and not bool(p.get("is_metered_paid"))
    ]
    if not elig:
        hint = ",".join(str(r) for p in pools for r in (p.get("reasons") or []) if r) or "none_detected"
        raise TeamError("AUTO_QUOTA_UNAVAILABLE",
                        f"no eligible local Codex/Claude quota ({hint}); pass --remaining-pct <N>", 2)
    best = max(elig, key=lambda p: (float(p.get("usable_pct") or 0.0), float(p["remaining_pct"])))
    raw_prov = str(best.get("provider") or "codex")
    auto_prov = _check_id(raw_prov[6:] if raw_prov.startswith("local-") else raw_prov, "provider")
    tier = str(best.get("model_tier") or "flagship")
    rst = str(best["reset_at"]) if isinstance(best.get("reset_at"), str) else None
    return (float(best["remaining_pct"]), rst, auto_prov, tier if tier in _MODEL_TIERS else "flagship", str(best["id"]))


def _verdict_matches(
    ver: Optional[Dict[str, Any]], claim_or_res: Optional[Dict[str, Any]],
    *, commit_oid: Optional[str] = None, require_pass: bool = False,
) -> bool:
    if not ver or not claim_or_res:
        return False
    if require_pass and ver.get("verdict") != "PASS":
        return False
    if commit_oid is not None and ver.get("commit_oid") != commit_oid:
        return False
    return (
        ver.get("claim_id") == claim_or_res.get("claim_id")
        and int(ver.get("epoch", -1)) == int(claim_or_res.get("epoch", -2))
    )


def _is_dep_satisfied(dep_id: str, state: Dict[str, Any]) -> bool:
    res, ver = state["results"].get(dep_id), state["verdicts"].get(dep_id)
    return bool(
        res and ver and res.get("status") == "completed" and ver.get("contract_ok")
        and ver.get("verifier") != res.get("member_id")
        and _verdict_matches(ver, res, commit_oid=str(res.get("commit_oid") or ""), require_pass=True)
    )


def _task_repo_and_scopes(task: Dict[str, Any]) -> Tuple[str, List[Tuple[str, str]]]:
    repo_id = _check_id(task.get("repo"), "task.repo")
    raw_scopes = task.get("write_scope") or []
    if not isinstance(raw_scopes, list):
        raise TeamError("BAD_SCHEMA", "write_scope must be a list")
    return (repo_id, [_parse_scope(str(s), repo_id) for s in raw_scopes])


def _member_allowed_for_task(member: Dict[str, Any], task: Dict[str, Any]) -> Tuple[bool, str]:
    allowed_repos = set(member.get("allowed_repos") or [])
    repo_id, scopes = _task_repo_and_scopes(task)
    needed_repos = {repo_id} | {s[0] for s in scopes}
    missing = sorted(needed_repos - allowed_repos)
    if missing:
        return (False, f"repo_not_allowed:{missing[0]}")
    prefixes = list(member.get("allowed_branch_prefixes") or [])
    b_pref = str(task.get("branch_prefix") or "")
    if not any(b_pref == p or b_pref.startswith(p) for p in prefixes if p.endswith("/")):
        return (False, f"branch_prefix_not_allowed:{b_pref}")
    return (True, "ok")


def _build_quota_status(
    team_repo: Optional[str], *, sync: bool = False, auto_sync: bool = False, now_iso: Optional[str] = None,
    preloaded_state: Optional[Dict[str, Any]] = None, cache_stale_override: Optional[bool] = None,
) -> Dict[str, Any]:
    global_policy = {"stop_dispatch_below_pct": RESERVE_FLOOR_PCT, "dispatch_paused": False}
    rp = _resolve_repo_arg(team_repo).expanduser()
    if not rp.exists():
        return {"global_policy": global_policy, "machines": []}
    try:
        git_dir = _resolve_git_dir(rp)
    except TeamError:
        return {"global_policy": global_policy, "machines": []}

    now = _now_ts(now_iso)
    local_pol = _read_json_opt(_policy_path(git_dir)) or {}
    ref = str(local_pol.get("ref") or DEFAULT_REF)
    local_withdrawn, local_mid = _withdrawn_flag(git_dir).is_file(), str(local_pol.get("member_id") or "")
    cache_stale = bool(cache_stale_override) if cache_stale_override is not None else False
    if preloaded_state is not None:
        state = preloaded_state
    else:
        has_orig = _has_origin(git_dir)
        age = _sync_age_sec(git_dir, ref) if (auto_sync and has_orig and not sync) else None
        need_fetch = has_orig and (sync or (auto_sync and (age is None or age > DEFAULT_AUTO_SYNC_SEC)))
        if need_fetch:
            ft = DEFAULT_FETCH_TIMEOUT_SEC if sync else DEFAULT_AUTO_FETCH_TIMEOUT_SEC
            try:
                tip = _fetch_tip_locked(git_dir, ref, timeout_sec=ft, lock_timeout_sec=(10.0 if sync else ft))
            except (TeamError, TimeoutError, OSError):
                tip, cache_stale = _local_tip(git_dir, ref), True
        else:
            tip = _local_tip(git_dir, ref)
            if now_iso is None:
                cache_stale = _is_sync_cache_stale(git_dir, ref, tip)
        state = _load_state(git_dir, tip)

    try:
        floor_bp, _, skew_sec, ttl_sec = _team_policy_params(state)
    except TeamError:
        return {"global_policy": {"stop_dispatch_below_pct": RESERVE_FLOOR_PCT, "dispatch_paused": True},
                "machines": []}

    machines: List[Dict[str, Any]] = []
    for mid in sorted(state["members"]):
        m = state["members"][mid]
        opt_in = bool(m.get("opt_in")) and m.get("status") == "active" and not (local_withdrawn and mid == local_mid)
        upd_ts = _parse_ts(m.get("updated_at"))
        is_stale = upd_ts is None or (now - upd_ts) > ttl_sec or cache_stale
        active_cnt, total_cnt = _member_task_counts(state["claims"], mid, now, skew_sec)
        out_bp = _member_outstanding_bp(state["claims"], mid, now, skew_sec)
        task_blocked = total_cnt >= int(m["max_tasks"]) or active_cnt >= int(m["max_concurrent"])
        m_reason = (
            "withdrawn" if not opt_in
            else ("stale_cache" if cache_stale else ("stale_member" if is_stale else (
                "task_cap_reached" if task_blocked else None
            )))
        )
        quotas_out: List[Dict[str, Any]] = []
        best_usable, best_reset = 0.0, None
        for q in m.get("quotas") or []:
            try:
                _, _, _, usable_bp, q_reasons = _compute_quota_bp(q, outstanding_bp=out_bp, floor_bp=floor_bp)
            except TeamError:
                q_reasons, usable_bp = ["invalid_quota"], 0
            if bool(m.get("authorized_paid")):
                q_reasons.append("paid_not_allowed")
            raw_rst, exp_ts = q.get("reset_at"), _parse_ts(q.get("expires_at"))
            reset_ts = _parse_ts(raw_rst)
            if raw_rst is not None and (reset_ts is None or reset_ts <= now):
                q_reasons.append("reset_passed_stale")
            if exp_ts is None or exp_ts <= now:
                q_reasons.append("offer_expired")
            usable_pct, blocked = round(usable_bp / 100.0, 2), bool(m_reason) or bool(q_reasons)
            m_tier = str(q.get("model_tier") or "standard")
            quotas_out.append(
                {
                    "provider": _public_provider_label(str(q.get("provider") or "codex"), m_tier),
                    "model_tier": m_tier,
                    "status": "exhausted" if usable_pct <= 0.0 else ("blocked" if blocked else "eligible"),
                    "blocked": blocked,
                    "remaining_pct": (
                        round(RESERVE_FLOOR_PCT + usable_pct, 2) if (not blocked and usable_pct > 0) else 0.0
                    ),
                    "reset_at": raw_rst, "updated_at": q.get("measured_at") or m.get("updated_at"),
                }
            )
            if not blocked and usable_pct > best_usable:
                best_usable, best_reset = usable_pct, raw_rst
        gate_blocked = bool(m_reason) or best_usable <= 0.0
        machines.append(
            {
                "id": mid, "online": opt_in and not is_stale, "last_seen_at": m.get("updated_at"),
                "metadata": {
                    "view": "shared", "allowed_repos": list(m["allowed_repos"]),
                    "allowed_branch_prefixes": list(m["allowed_branch_prefixes"]),
                    "active_claims": active_cnt, "max_concurrent": int(m["max_concurrent"]),
                },
                "dispatch_gate": {
                    "blocked": gate_blocked,
                    "reason": m_reason or ("no_shared_quota" if best_usable <= 0.0 else None),
                    "effective_stop_below_pct": RESERVE_FLOOR_PCT,
                    "remaining_pct": round(RESERVE_FLOOR_PCT + best_usable, 2) if not gate_blocked else 0.0,
                    "reset_at": best_reset,
                },
                "quota_policy": {"dispatch_paused": not opt_in},
                "quotas": quotas_out,
            }
        )
    return {"global_policy": global_policy, "machines": machines}


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def cmd_init(args: argparse.Namespace) -> Dict[str, Any]:
    rp = _resolve_repo_arg(args.team_repo).expanduser().resolve()
    member_id = _check_id(args.member, "member_id")
    explicit_tid = _check_id(args.team_id, "team_id") if args.team_id is not None else None
    full_ref = f"refs/heads/{_check_branch_name(args.ref.removeprefix('refs/heads/'))}"
    if not rp.exists():
        rp.mkdir(parents=True, exist_ok=True)
        _git(None, ["init", "--bare", str(rp)], check=True)
    git_dir = _resolve_git_dir(rp)
    if args.remote:
        if (
            _CTRL_RE.search(args.remote)
            or args.remote.startswith("-")
            or args.remote.lower().startswith(("ext::", "fd::"))
        ):
            raise TeamError("BAD_REMOTE", "unsafe remote URL or path")
        _git(git_dir, ["remote", "set-url" if _has_origin(git_dir) else "add", "origin", "--", args.remote], check=True)
    prev_pol = _read_json_opt(_policy_path(git_dir)) or {}
    repo_map = dict(prev_pol.get("repo_map") or {})
    for spec in args.repo_map or []:
        if "=" not in spec:
            raise TeamError("BAD_REPO_MAP", "expected alias=path")
        alias, path_s = spec.split("=", 1)
        repo_map[_check_id(alias, "repo alias")] = str(pathlib.Path(path_s).expanduser().resolve())
    trusted = (
        [_check_id(x, "submitter") for x in args.trusted_submitter]
        if args.trusted_submitter else list(prev_pol.get("trusted_submitters") or [])
    )

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        if state["team"] is not None:
            remote_tid = str(state["team"]["team_id"])
            if explicit_tid is not None and explicit_tid != remote_tid:
                raise TeamError("TEAM_ID_MISMATCH", f"remote team_id is {remote_tid}, not {explicit_tid}", 3)
            return ({}, {"team_created": False, "team_id": remote_tid})
        if state["unknown_files"]:
            raise TeamError("NOT_A_TEAM_REPO", "refusing to init over non-empty project branch", 3)
        eff_tid = explicit_tid or "default-team"
        team_obj = {
            "schema": TEAM_SCHEMA, "team_id": eff_tid, "ref": full_ref,
            "reserve_floor_pct": RESERVE_FLOOR_PCT, "authorized_paid": False,
            "reset_policy": "NO_RESET_FOREVER", "default_lease_sec": DEFAULT_LEASE_SEC,
            "clock_skew_sec": DEFAULT_CLOCK_SKEW_SEC, "heartbeat_ttl_sec": DEFAULT_HEARTBEAT_TTL_SEC,
        }
        return ({"team.json": _encode_json(team_obj, bucket="team", name="team")},
                {"team_created": True, "team_id": eff_tid})

    tip, meta = _transact(
        git_dir, full_ref, _mutate, "swarm-team: init",
        on_commit=lambda m: _save_policy(git_dir, {
            "schema": TEAM_SCHEMA, "team_id": m["team_id"], "member_id": member_id,
            "ref": full_ref, "repo_map": repo_map, "trusted_submitters": trusted,
        }),
    )
    return {"ok": True, "team_repo": str(rp), "member_id": member_id, "tip": tip,
            "join_command": _render_join_command(args.remote), **meta}


def _parse_adv_opts(args: argparse.Namespace, *, default_prefix: Optional[str] = None) -> Dict[str, Any]:
    if not args.opt_in:
        raise TeamError("OPT_IN_REQUIRED", "explicit --opt-in required (use withdraw to revoke)", 3)
    if args.authorized_paid:
        raise TeamError("PAID_FORBIDDEN", "team federation forbids authorized_paid metered pools", 3)
    raw_prefs = list(args.allowed_branch_prefix or []) or ([default_prefix] if default_prefix else [])
    allowed_repos = sorted({_check_id(r, "allowed_repo") for r in (args.allowed_repo or [])})
    prefixes = sorted({_check_branch_prefix(p) for p in raw_prefs})
    if not allowed_repos or not prefixes:
        raise TeamError("EMPTY_ALLOWLIST", "at least one --allowed-repo and --allowed-branch-prefix required", 2)
    eff_res_bp = max(RESERVE_FLOOR_BP, _to_bp(args.reserve_pct, "reserve_pct", mode="ceil"))
    max_c_bp = _to_bp(args.max_contribution_pct, "max_contribution_pct", mode="floor")
    if args.auto_quota and args.remaining_pct is not None:
        raise TeamError("BAD_INPUT", "pass either --auto-quota or --remaining-pct, not both", 2)
    if args.auto_pool and not args.auto_quota:
        raise TeamError("BAD_INPUT", "--auto-pool requires --auto-quota", 2)
    if args.auto_quota:
        rem_pct, auto_rst, auto_prov, auto_tier, picked_id = _probe_local_quota(
            args.auto_pool, reserve_pct=eff_res_bp / 100.0, now_iso=args.now,
        )
        quota_src, raw_rst = f"auto:{picked_id}", args.reset_at if args.reset_at is not None else auto_rst
        prov, tier = _check_id(args.provider or auto_prov, "provider"), args.model_tier or auto_tier
    elif args.remaining_pct is not None:
        rem_pct, quota_src, raw_rst = args.remaining_pct, "manual", args.reset_at
        prov, tier = _check_id(args.provider or "codex", "provider"), args.model_tier or "flagship"
    else:
        raise TeamError("BAD_INPUT", "pass --auto-quota or --remaining-pct <N>", 2)
    if tier not in _MODEL_TIERS:
        raise TeamError("BAD_TIER", f"invalid model_tier: {tier}")
    norm_rst: Optional[str] = None
    if raw_rst is not None:
        parsed_rst = _parse_ts(raw_rst)
        if parsed_rst is None:
            raise TeamError("BAD_TIMESTAMP", "invalid --reset-at timestamp")
        norm_rst = _fmt_iso(parsed_rst)
    return {
        "allowed_repos": allowed_repos, "prefixes": prefixes, "eff_res_bp": eff_res_bp,
        "rem_bp_in": _to_bp(rem_pct, "remaining_pct", mode="floor"), "max_c_bp": max_c_bp,
        "init_contrib_bp": (
            _to_bp(args.contributed_pct, "contributed_pct", mode="ceil") if args.contributed_pct is not None else None
        ),
        "norm_rst": norm_rst, "ttl_min": max(5, min(1440, int(args.ttl_min))),
        "prov": prov, "tier": tier, "quota_src": quota_src,
    }


def cmd_advertise(
    args: argparse.Namespace, *, parsed_opts: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    opts = parsed_opts or _parse_adv_opts(args)
    git_dir, pol, mid, ref = _resolve_ctx(args.team_repo, args.member)
    adv_started_ns = time.time_ns()

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        wflag = _withdrawn_flag(git_dir)
        if mid == pol.get("member_id") and wflag.exists() and wflag.stat().st_mtime_ns > adv_started_ns:
            raise TeamError("WITHDRAWN", "withdrawal occurred during advertise", 3)
        now = _now_ts(args.now)
        floor_bp, _, skew_sec, _ = _team_policy_params(state)
        prev = state["members"].get(mid) or {}
        prev_q = next((q for q in (prev.get("quotas") or []) if isinstance(q, dict)), {})
        prev_c_bp = _to_bp(prev_q.get("contributed_pct", 0.0), "contributed_pct", mode="ceil") if prev_q else 0
        prev_rst = _parse_ts(prev_q.get("reset_at"))
        eff_rst = opts["norm_rst"] if opts["norm_rst"] is not None else prev_q.get("reset_at")
        new_rst = _parse_ts(eff_rst)
        # Prevent two-step reset bypass: while contributed_pct > 0 and window active, cannot move reset earlier.
        if prev_c_bp > 0 and prev_rst is not None and now < prev_rst and (new_rst is None or new_rst < prev_rst):
            raise TeamError("NO_RESET_FOREVER", "cannot pull reset_at earlier during active contribution window", 3)
        init_c = opts["init_contrib_bp"]
        if init_c is not None and init_c < prev_c_bp and (
            prev_rst is None or new_rst is None or now < prev_rst or new_rst <= prev_rst
        ):
            raise TeamError(
                "NO_RESET_FOREVER", "cannot lower contributed_pct before prior reset expires with a later window", 3,
            )
        q_obj = {
            "provider": opts["prov"], "model_tier": opts["tier"],
            "remaining_pct": opts["rem_bp_in"] / 100.0,
            "reserve_pct": max(opts["eff_res_bp"], floor_bp) / 100.0,
            "max_contribution_pct": opts["max_c_bp"] / 100.0,
            "contributed_pct": (prev_c_bp if init_c is None else init_c) / 100.0,
            "reset_at": eff_rst, "measured_at": _fmt_iso(now),
            "expires_at": _fmt_iso(now + opts["ttl_min"] * 60),
            "is_metered_paid": False, "authorized_paid": False,
        }
        member_obj = {
            "schema": TEAM_SCHEMA, "member_id": mid, "epoch": int(prev.get("epoch", 0)) + 1,
            "opt_in": True, "status": "active", "authorized_paid": False, "updated_at": _fmt_iso(now),
            "max_tasks": max(1, int(args.max_tasks)), "max_concurrent": max(1, int(args.max_concurrent)),
            "allowed_repos": opts["allowed_repos"], "allowed_branch_prefixes": opts["prefixes"], "quotas": [q_obj],
        }
        _, _, _, usable_bp, q_reasons = _compute_quota_bp(
            q_obj, outstanding_bp=_member_outstanding_bp(state["claims"], mid, now, skew_sec), floor_bp=floor_bp,
        )
        return (
            {f"members/{mid}.json": _encode_json(member_obj, bucket="members", name=mid)},
            {
                "member_id": mid, "epoch": member_obj["epoch"], "provider": opts["prov"],
                "remaining_pct": q_obj["remaining_pct"], "quota_source": opts["quota_src"],
                "effective_reserve_pct": q_obj["reserve_pct"],
                "usable_shared_pct": round(usable_bp / 100.0, 2), "reasons": q_reasons,
            },
        )

    def _clear_withdrawn(_meta: Any) -> None:
        wflag = _withdrawn_flag(git_dir)
        if wflag.exists() and mid == pol.get("member_id") and wflag.stat().st_mtime_ns <= adv_started_ns:
            _unlink_quiet(wflag)

    tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: advertise {mid}", on_commit=_clear_withdrawn)
    return {"ok": True, "tip": tip, **meta}


def cmd_join(args: argparse.Namespace) -> Dict[str, Any]:
    opts = _parse_adv_opts(args, default_prefix="team/")
    init_res = cmd_init(args)
    adv_res = cmd_advertise(args, parsed_opts=opts)
    return {
        **adv_res, "team_repo": init_res["team_repo"], "team_id": init_res["team_id"],
        "team_created": init_res["team_created"], "join_command": init_res["join_command"],
    }


def cmd_withdraw(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir, pol, mid, ref = _resolve_ctx(args.team_repo, args.member)
    if mid == pol.get("member_id"):
        _io.atomic_write_text_durable(str(_withdrawn_flag(git_dir)), _fmt_iso(_now_ts(args.now)) + "\n", mode=0o600)
    release_inflight = args.in_flight == "release"

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        now = _now_ts(args.now)
        prev = state["members"].get(mid) or {}
        member_obj = {
            "schema": TEAM_SCHEMA, "member_id": mid, "epoch": int(prev.get("epoch", 0)) + 1,
            "opt_in": False, "status": "withdrawn", "authorized_paid": False, "updated_at": _fmt_iso(now),
            "max_tasks": int(prev.get("max_tasks", 0)), "max_concurrent": 0,
            "allowed_repos": [], "allowed_branch_prefixes": [], "quotas": list(prev.get("quotas") or []),
        }
        updates: Dict[str, Optional[bytes]] = {
            f"members/{mid}.json": _encode_json(member_obj, bucket="members", name=mid)
        }
        released, kept = [], []
        for tid, claim in sorted(state["claims"].items()):
            if claim.get("member_id") == mid and claim.get("state") == "active":
                if release_inflight:
                    new_c = dict(claim, state="released", released_at=_fmt_iso(now))
                    updates[f"claims/{tid}.json"] = _encode_json(new_c, bucket="claims", name=tid)
                    released.append(tid)
                else:
                    kept.append(tid)
        return (updates, {"epoch": member_obj["epoch"], "released_tasks": released, "kept_tasks": kept})

    try:
        tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: withdraw {mid}")
    except TeamError as exc:
        return {"ok": False, "member_id": mid, "status": "LOCAL_ONLY", "error": exc.code, "message": exc.message}
    return {"ok": True, "member_id": mid, "status": "withdrawn", "tip": tip, **meta}


def _validate_task_dict(raw: Dict[str, Any], default_submitter: str, now_iso: str) -> Dict[str, Any]:
    _check_keys(raw, _TASK_KEYS, "task")
    tid = _check_id(raw.get("task_id"), "task_id")
    submitter = _check_id(raw.get("submitter") or default_submitter, "submitter")
    repo_id = _check_id(raw.get("repo"), "task.repo")
    base_ref = _check_oid_or_ref(str(raw.get("base_ref") or "main"), "base_ref")
    b_pref = _check_branch_prefix(str(raw.get("branch_prefix") or "team/"))
    raw_scopes = raw.get("write_scope")
    if raw_scopes is None:
        raw_scopes = []
    if not isinstance(raw_scopes, list):
        raise TeamError("BAD_SCHEMA", f"task {tid}: write_scope must be list")
    canon_scopes = [_canonical_scope_str(str(s), repo_id) for s in raw_scopes]
    raw_deps = raw.get("depends_on")
    if raw_deps is None:
        raw_deps = []
    if not isinstance(raw_deps, list):
        raise TeamError("BAD_SCHEMA", f"task {tid}: depends_on must be list")
    clean_deps = sorted({_check_id(d, "depends_on") for d in raw_deps})
    if tid in clean_deps:
        raise TeamError("DAG_CYCLE", f"task {tid} cannot depend on itself", 3)
    tier = str(raw.get("tier") or "T3").upper()
    if tier not in _TIERS:
        raise TeamError("BAD_TIER", f"task {tid}: invalid tier")
    pri_raw = raw.get("priority", 50)
    if not _is_int(pri_raw):
        raise TeamError("BAD_SCHEMA", f"task {tid}: priority must be int")
    size = str(raw.get("size") or "M").upper()
    if size not in _SIZE_BUDGET_PCT:
        raise TeamError("BAD_SIZE", f"task {tid}: size must be S, M, or L")
    budget_bp = _to_bp(raw.get("budget_pct", _SIZE_BUDGET_PCT[size]), "budget_pct", lo=1, hi=10000, mode="ceil")
    prefer = _check_id(raw["prefer"], "prefer") if raw.get("prefer") else None
    brief_path = str(raw.get("brief_path") or "")
    if brief_path:
        brief_path = _check_clean_str(brief_path, "brief_path", max_len=240)
        if not _io.is_safe_rel_path(brief_path) or _has_sensitive_segment(brief_path):
            raise TeamError("BAD_BRIEF_PATH", f"task {tid}: unsafe brief_path")
    contract = raw.get("output_contract")
    if contract is not None:
        _check_keys(contract, _CONTRACT_KEYS, f"task.{tid}.output_contract")
        _redact_json_strings(contract, f"task.{tid}.output_contract")
        if "min_bytes" in contract and (not _is_int(contract["min_bytes"]) or contract["min_bytes"] < 0):
            raise TeamError("BAD_CONTRACT", f"task {tid}: min_bytes must be non-negative int")
        ef_list = contract.get("expected_files")
        if ef_list is not None:
            if not isinstance(ef_list, list):
                raise TeamError("BAD_CONTRACT", f"task {tid}: expected_files must be a list")
            for ef in ef_list:
                if not isinstance(ef, str) or not _io.is_safe_rel_path(ef) or _has_sensitive_segment(ef):
                    raise TeamError("BAD_CONTRACT", f"task {tid}: unsafe expected_files entry")
    max_lines = raw.get("max_diff_lines")
    if max_lines is not None and (not _is_int(max_lines) or max_lines < 1):
        raise TeamError("BAD_SCHEMA", f"task {tid}: max_diff_lines must be positive int")
    summary = _check_clean_str(str(raw.get("summary") or f"Task {tid}"), "summary", max_len=200)
    return {
        "schema": TEAM_SCHEMA, "task_id": tid, "submitter": submitter, "repo": repo_id,
        "base_ref": base_ref, "branch_prefix": b_pref, "write_scope": canon_scopes,
        "depends_on": clean_deps, "tier": tier, "priority": max(1, min(100, pri_raw)),
        "size": size, "budget_pct": budget_bp / 100.0, "prefer": prefer,
        "output_contract": contract, "max_diff_lines": max_lines, "brief_path": brief_path,
        "summary": summary, "allow_gitlinks": bool(raw.get("allow_gitlinks", False)),
        "created_at": now_iso,
    }


def cmd_submit(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir, _, submitter, ref = _resolve_ctx(args.team_repo, args.submitter, key="submitter")
    now_iso = _fmt_iso(_now_ts(args.now))
    batch: List[Dict[str, Any]] = []
    if args.tasks:
        doc = _io.read_json_strict(args.tasks)
        if isinstance(doc, dict):
            _check_keys(doc, {"tasks"}, "tasks_file")
            raw_items = doc.get("tasks")
        else:
            raw_items = doc
        if not isinstance(raw_items, list) or not raw_items:
            raise TeamError("BAD_SCHEMA", "tasks JSON must be a non-empty list or object with 'tasks'")
        for item in raw_items:
            if not isinstance(item, dict):
                raise TeamError("BAD_SCHEMA", "each task must be an object")
            norm_item = dict(item)
            if "id" in norm_item:
                if "task_id" in norm_item and norm_item["id"] != norm_item["task_id"]:
                    raise TeamError("BAD_SCHEMA", "conflicting 'id' and 'task_id' fields")
                norm_item["task_id"] = norm_item.pop("id")
            batch.append(_validate_task_dict(norm_item, submitter, now_iso))
    else:
        raw_single: Dict[str, Any] = {
            "task_id": args.task_id, "submitter": submitter, "repo": args.repo,
            "base_ref": args.base_ref, "branch_prefix": args.branch_prefix,
            "write_scope": list(args.write_scope or []), "depends_on": list(args.depends_on or []),
            "tier": args.tier, "priority": args.priority, "size": args.size,
            "budget_pct": args.budget_pct if args.budget_pct is not None else _SIZE_BUDGET_PCT[args.size],
            "prefer": args.prefer, "summary": args.summary,
            "brief_path": args.brief_path or "", "max_diff_lines": args.max_diff_lines,
        }
        batch.append(_validate_task_dict(raw_single, submitter, now_iso))

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        merged = dict(state["tasks"])
        updates: Dict[str, Optional[bytes]] = {}
        ids: List[str] = []
        for t in batch:
            tid = t["task_id"]
            if tid in merged:
                raise TeamError("TASK_EXISTS", f"task {tid} already exists or is duplicated in batch", 3)
            merged[tid] = t
            updates[f"tasks/{tid}.json"] = _encode_json(t, bucket="tasks", name=tid)
            ids.append(tid)
        for t in batch:
            missing = [d for d in t["depends_on"] if d not in merged]
            if missing:
                raise TeamError("MISSING_DEP", f"task {t['task_id']} depends on unknown task {missing[0]}", 2)
        _check_dag_acyclic(merged)
        return (updates, {"submitted": ids})

    tip, meta = _transact(git_dir, ref, _mutate, "swarm-team: submit tasks")
    return {"ok": True, "tip": tip, **meta}


def _verdict_matches_claim(ver: Optional[Dict[str, Any]], claim: Optional[Dict[str, Any]]) -> bool:
    return bool(
        ver and claim
        and ver.get("claim_id") == claim.get("claim_id")
        and int(ver.get("epoch", -1)) == int(claim.get("epoch", -2))
    )


def _settle_member_usage(
    state: Dict[str, Any], mid: str, used_bp: int
) -> Optional[Tuple[str, bytes]]:
    member = state["members"].get(mid)
    if not member or used_bp <= 0 or not member.get("quotas"):
        return None
    new_m = dict(member)
    new_qs = [dict(q) for q in member["quotas"] if isinstance(q, dict)]
    if not new_qs:
        return None
    cur_bp = _to_bp(new_qs[0].get("contributed_pct", 0.0), "contributed_pct", mode="ceil")
    rem_bp = _to_bp(new_qs[0].get("remaining_pct", 0.0), "remaining_pct", mode="floor")
    new_qs[0]["contributed_pct"] = min(10000, cur_bp + used_bp) / 100.0
    new_qs[0]["remaining_pct"] = max(0, rem_bp - used_bp) / 100.0
    new_m["quotas"] = new_qs
    return (f"members/{mid}.json", _encode_json(new_m, bucket="members", name=mid))


def _evaluate_claim_candidate(
    state: Dict[str, Any], tid: str, mid: str, now: float, floor_bp: int, skew_sec: int,
    ttl_sec: int, lease_sec: int, receipt: Optional[Dict[str, Any]],
    pending_rec: Optional[Dict[str, Any]], trusted_submitters: Set[str],
    *, allow_renewal: bool = True, fixed_claim_id: Optional[str] = None,
    base_oid: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], str, Optional[Tuple[str, int]]]:
    task = state["tasks"].get(tid)
    if not task:
        return (None, "TASK_NOT_FOUND", None)
    if trusted_submitters and task.get("submitter") not in trusted_submitters:
        return (None, "UNTRUSTED_SUBMITTER", None)
    member = state["members"].get(mid)
    if not member or not member.get("opt_in") or member.get("status") != "active":
        return (None, "WITHDRAWN", None)
    if bool(member.get("authorized_paid")):
        return (None, "PAID_NOT_ALLOWED", None)
    upd_ts = _parse_ts(member.get("updated_at"))
    if upd_ts is None or (now - upd_ts) > ttl_sec:
        return (None, "STALE_MEMBER", None)
    ok_allow, allow_reason = _member_allowed_for_task(member, task)
    if not ok_allow:
        return (None, allow_reason, None)
    for dep in task.get("depends_on") or []:
        if not _is_dep_satisfied(dep, state):
            return (None, f"DEP_NOT_VERIFIED:{dep}", None)
    existing = state["claims"].get(tid)
    existing_ver = state["verdicts"].get(tid)
    cur_ver = existing_ver if _verdict_matches_claim(existing_ver, existing) else None
    if existing and existing.get("state") == "done":
        if not cur_ver or cur_ver.get("verdict") == "PASS":
            return (None, "ALREADY_COMPLETED", None)
    next_epoch = 1
    claim_id = fixed_claim_id or secrets.token_hex(16)
    is_renewal = False
    takeover_settle: Optional[Tuple[str, int]] = None
    if existing:
        next_epoch = int(existing["epoch"]) + 1
        if existing.get("state") == "active":
            exp_ts = _parse_ts(existing.get("expires_at")) or 0.0
            # Adopt a pending pre-push receipt if push succeeded before crash/timeout.
            if (
                pending_rec
                and pending_rec.get("claim_id") == existing.get("claim_id")
                and existing.get("member_id") == mid
                and now <= exp_ts
            ):
                return (dict(existing), "adopted", None)
            if (
                allow_renewal
                and receipt
                and receipt.get("claim_id") == existing.get("claim_id")
                and existing.get("member_id") == mid
                and now <= exp_ts
            ):
                is_renewal = True
                next_epoch = int(existing["epoch"])
                claim_id = str(existing["claim_id"])
            elif existing.get("member_id") == mid and now <= (exp_ts + skew_sec) and not allow_renewal:
                return (None, "ALREADY_OWNED", None)
            elif now <= (exp_ts + skew_sec):
                return (None, "ALREADY_CLAIMED", None)
            else:
                takeover_settle = (str(existing["member_id"]), int(existing["reserved_bp"]))
    _, my_scopes = _task_repo_and_scopes(task)
    for other_id, other_c in state["claims"].items():
        if other_id == tid:
            continue
        o_state = other_c.get("state")
        o_ver_raw = state["verdicts"].get(other_id)
        o_ver = o_ver_raw if _verdict_matches_claim(o_ver_raw, other_c) else None
        active_or_pending = _claim_blocks_others(other_c, now, skew_sec) or (o_state == "done" and not o_ver)
        if not active_or_pending:
            continue
        o_task = state["tasks"].get(other_id)
        if not o_task:
            continue
        _, o_scopes = _task_repo_and_scopes(o_task)
        hit = _any_scope_collision(my_scopes, o_scopes)
        if hit:
            return (None, f"SCOPE_COLLISION:{other_id}:{hit}", None)
    active_cnt, total_cnt = _member_task_counts(state["claims"], mid, now, skew_sec)
    if not is_renewal:
        if active_cnt >= int(member["max_concurrent"]):
            return (None, "CONCURRENCY_CAP", None)
        if total_cnt >= int(member["max_tasks"]):
            return (None, "TASK_CAP", None)
    out_bp = _member_outstanding_bp(state["claims"], mid, now, skew_sec)
    if is_renewal and existing:
        out_bp = max(0, out_bp - int(existing["reserved_bp"]))
    budget_bp = _to_bp(task.get("budget_pct", DEFAULT_TASK_BUDGET_PCT), "budget_pct", lo=1, hi=10000, mode="ceil")
    quotas = member.get("quotas") or []
    if not quotas:
        return (None, "NO_QUOTA_OFFER", None)
    task_tier = str(task.get("tier") or "T3").upper()
    max_usable = 0
    saw_tier_ok = False
    for q in quotas:
        if task_tier in ("T1", "T2") and q.get("model_tier") != "flagship":
            continue
        saw_tier_ok = True
        raw_rst = q.get("reset_at")
        reset_ts = _parse_ts(raw_rst)
        exp_ts = _parse_ts(q.get("expires_at"))
        if (raw_rst is not None and (reset_ts is None or reset_ts <= now)) or exp_ts is None or exp_ts <= now:
            continue
        try:
            _, _, _, u_bp, q_reasons = _compute_quota_bp(q, outstanding_bp=out_bp, floor_bp=floor_bp)
        except TeamError:
            continue
        if not any(r in ("paid_not_allowed", "at_or_below_reserve") for r in q_reasons):
            max_usable = max(max_usable, u_bp)
    if not saw_tier_ok:
        return (None, "TIER_MISMATCH", None)
    if budget_bp > max_usable:
        return (None, "INSUFFICIENT_QUOTA", None)
    branch = _check_branch_name(f"{task['branch_prefix']}{tid}-e{next_epoch}")
    claim_obj: Dict[str, Any] = {
        "schema": TEAM_SCHEMA, "task_id": tid, "claim_id": claim_id, "epoch": next_epoch,
        "member_id": mid, "member_epoch": int(member["epoch"]), "state": "active",
        "claimed_at": _fmt_iso(now), "expires_at": _fmt_iso(now + lease_sec),
        "branch": branch, "reserved_bp": budget_bp,
    }
    if base_oid:
        claim_obj["base_oid"] = base_oid
    return (claim_obj, "renewed" if is_renewal else "claimed", takeover_settle)


def cmd_claim(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir, pol, mid, ref = _resolve_ctx(args.team_repo, args.member)
    trusted = set(pol.get("trusted_submitters") or [])
    target_tid: Optional[str] = None if args.next else _check_id(args.task_id, "task_id")
    base_oid: Optional[str] = None
    if args.base_oid:
        if not _HEX_RE.match(args.base_oid):
            raise TeamError("BAD_OID", "base_oid must be a full hex SHA", 2)
        base_oid = args.base_oid
    attempt_tokens: Dict[str, str] = {}

    def _check_not_withdrawn() -> None:
        if _withdrawn_flag(git_dir).is_file() and mid == pol.get("member_id"):
            raise TeamError("WITHDRAWN", "local kill switch active; run advertise --opt-in first", 3)

    _check_not_withdrawn()

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        _check_not_withdrawn()
        now = _now_ts(args.now)
        floor_bp, def_lease, skew_sec, ttl_sec = _team_policy_params(state)
        lease_sec = max(60, min(MAX_LEASE_SEC, int(args.lease_sec if args.lease_sec is not None else def_lease)))
        cand_ids = (
            [target_tid]
            if target_tid is not None
            else [
                str(t["task_id"])
                for t in sorted(
                    state["tasks"].values(),
                    key=lambda t: (0 if t.get("prefer") == mid else 1, -int(t["priority"]), str(t["task_id"])),
                )
            ]
        )
        last_reason = "NO_ELIGIBLE_TASK"
        for tid in cand_ids:
            tok = attempt_tokens.setdefault(tid, secrets.token_hex(16))
            rec = _read_receipt(git_dir, tid)
            pend = _read_receipt(git_dir, tid, pending=True)
            claim_obj, status, settle = _evaluate_claim_candidate(
                state, tid, mid, now, floor_bp, skew_sec, ttl_sec, lease_sec, rec, pend, trusted,
                allow_renewal=(target_tid is not None), fixed_claim_id=tok, base_oid=base_oid,
            )
            if claim_obj is None:
                last_reason = status
                if target_tid is not None:
                    raise TeamError(status, f"cannot claim {tid}: {status}", 3)
                continue
            if status == "adopted":
                return ({}, {"status": "claimed", "claim": claim_obj, "adopted": True})
            updates: Dict[str, Optional[bytes]] = {
                f"claims/{tid}.json": _encode_json(claim_obj, bucket="claims", name=tid)
            }
            if settle:
                s_upd = _settle_member_usage(state, settle[0], settle[1])
                if s_upd:
                    updates[s_upd[0]] = s_upd[1]
            return (updates, {"status": status, "claim": claim_obj})
        raise TeamError("NO_ELIGIBLE_TASK", f"no claimable task ({last_reason})", 3)

    written_pending: Set[str] = set()

    def _unlink_pending(tids: Sequence[str]) -> None:
        for ptid in tids:
            _unlink_quiet(_receipt_path(git_dir, ptid, pending=True))

    def _pre_push(meta: Dict[str, Any]) -> None:
        _check_not_withdrawn()
        c = meta["claim"]
        ptid = str(c["task_id"])
        _write_receipt(git_dir, ptid, c, pending=True)
        written_pending.add(ptid)

    def _on_commit(meta: Dict[str, Any]) -> None:
        c = meta["claim"]
        win_tid = str(c["task_id"])
        _promote_pending_receipt(git_dir, win_tid, c)
        _unlink_pending([t for t in written_pending if t != win_tid])

    try:
        tip, meta = _transact(
            git_dir, ref, _mutate, f"swarm-team: claim {target_tid or 'next'}",
            pre_push=_pre_push, on_commit=_on_commit,
        )
    except TeamError as exc:
        if exc.code not in ("GIT_TIMEOUT", "GIT_ERROR", "CAS_CONTENTION"):
            _unlink_pending(list(written_pending))
        raise
    return {"ok": True, "tip": tip, **meta}


def cmd_release(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir, _, mid, ref = _resolve_ctx(args.team_repo, args.member)
    tid = _check_id(args.task_id, "task_id")
    claim_id = args.claim_id or (_read_receipt(git_dir, tid) or {}).get("claim_id")

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        now_iso = _fmt_iso(_now_ts(args.now))
        claim = state["claims"].get(tid)
        if not claim:
            raise TeamError("NO_ACTIVE_CLAIM", f"no active claim for {tid}", 3)
        if claim.get("member_id") != mid or (claim_id and claim.get("claim_id") != claim_id):
            raise TeamError("FENCED", f"claim ownership mismatch for {tid}", 3)
        if claim.get("state") == "released":
            return ({}, {"released": tid, "epoch": claim["epoch"], "idempotent": True})
        if claim.get("state") != "active":
            raise TeamError("NO_ACTIVE_CLAIM", f"no active claim for {tid}", 3)
        new_c = dict(claim, state="released", released_at=now_iso)
        return ({f"claims/{tid}.json": _encode_json(new_c, bucket="claims", name=tid)},
                {"released": tid, "epoch": new_c["epoch"]})

    tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: release {tid}")
    return {"ok": True, "tip": tip, **meta}


def _strip_repo_scopes(task: Dict[str, Any]) -> List[str]:
    repo_id, scopes = _task_repo_and_scopes(task)
    return [s_path if s_path else "." for s_repo, s_path in scopes if s_repo == repo_id]


def _run_verify_scope_scrubbed(
    wt_path: str, allowed_scopes: Sequence[str], *, base_ref: str, max_diff_lines: Optional[int]
) -> Dict[str, Any]:
    saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("GIT_")}
    try:
        return _ops.run_verify_scope(wt_path, allowed_scopes, base_ref=base_ref, max_diff_lines=max_diff_lines)
    finally:
        os.environ.update(saved)


def _verify_commit_in_repo(
    repo_dir: pathlib.Path, task: Dict[str, Any], commit_oid: str,
    *, pinned_base_oid: Optional[str] = None, allow_gitlinks: bool = False,
) -> Tuple[str, bool, List[str], int, str, str]:
    """Verify ancestor, symlink/gitlink ban, run_verify_scope, and output_contract.

    Raises TeamError('VERIFY_ENV_ERROR') on local repo/checkout environment issues so
    callers never overwrite a valid PASS verdict due to missing local refs/dirs.
    Returns (verdict, contract_ok, changed_files_capped, total_changed, reason, base_oid).
    """
    if not repo_dir.is_dir():
        raise TeamError("VERIFY_ENV_ERROR", "repo_dir does not exist", 4)
    if not _HEX_RE.match(commit_oid):
        return ("BLOCK", False, [], 0, "invalid_commit_oid", "")
    if pinned_base_oid:
        if not _HEX_RE.match(pinned_base_oid):
            return ("BLOCK", False, [], 0, "invalid_base_oid", "")
        base_spec = pinned_base_oid
    else:
        try:
            base_spec = _check_oid_or_ref(str(task.get("base_ref") or ""), "base_ref")
        except TeamError:
            return ("BLOCK", False, [], 0, "ambiguous_base_ref", "")
    base_proc = _git(None, ["rev-parse", "--verify", f"{base_spec}^{{commit}}"], work_tree=repo_dir, check=False)
    if base_proc.returncode != 0:
        raise TeamError("VERIFY_ENV_ERROR", "base_ref not found in verifier repo", 4)
    base_oid = base_proc.stdout.decode("ascii").strip()
    c_proc = _git(None, ["rev-parse", "--verify", f"{commit_oid}^{{commit}}"], work_tree=repo_dir, check=False)
    if c_proc.returncode != 0:
        raise TeamError(
            "VERIFY_ENV_ERROR",
            "commit_oid not found in verifier repo; run 'git fetch origin' in the verifier repo first",
            4,
        )
    anc_proc = _git(None, ["merge-base", "--is-ancestor", base_oid, commit_oid], work_tree=repo_dir, check=False)
    if anc_proc.returncode > 1:
        raise TeamError("VERIFY_ENV_ERROR", "git merge-base error", 4)
    if anc_proc.returncode != 0:
        return ("BLOCK", False, [], 0, "commit_not_descendant_of_base", base_oid)
    raw_diff = _git(
        None,
        ["diff", "--raw", "-z", "--no-renames", "--ignore-submodules=none", base_oid, commit_oid, "--"],
        work_tree=repo_dir, timeout_sec=DEFAULT_VERIFY_TIMEOUT_SEC, check=False,
    )
    if raw_diff.returncode != 0:
        raise TeamError("VERIFY_ENV_ERROR", "git diff failed in verifier repo", 4)
    parts = [p for p in raw_diff.stdout.split(b"\x00") if p]
    changed: List[str] = []
    idx = 0
    while idx + 1 < len(parts):
        meta = parts[idx].decode("ascii", errors="replace").split()
        rel = parts[idx + 1].decode("utf-8", errors="replace")
        idx += 2
        if len(meta) >= 5:
            if meta[1] == "120000":
                return ("BLOCK", False, [_sanitize_text(rel)], 1, "symlink_rejected", base_oid)
            if meta[1] == "160000" and not allow_gitlinks:
                return ("BLOCK", False, [_sanitize_text(rel)], 1, "gitlink_rejected", base_oid)
        if _has_sensitive_segment(rel):
            return ("BLOCK", False, [_sanitize_text(rel)], 1, "sensitive_path_rejected", base_oid)
        changed.append(rel)
    if base_oid == commit_oid or (not changed and bool(task.get("write_scope"))):
        return ("BLOCK", False, [], 0, "empty_diff", base_oid)
    created_wt = False
    with tempfile.TemporaryDirectory(prefix="swarm-team-wt-") as wt_tmp:
        wt_path = pathlib.Path(wt_tmp) / "wt"
        try:
            add_p = _git(
                None, ["worktree", "add", "--detach", "--", str(wt_path), commit_oid],
                work_tree=repo_dir, timeout_sec=DEFAULT_VERIFY_TIMEOUT_SEC, check=False,
            )
            if add_p.returncode != 0:
                raise TeamError("VERIFY_ENV_ERROR", "worktree checkout failed", 4)
            created_wt = True
            stripped = _strip_repo_scopes(task)
            if "." in stripped:
                explicit = [s for s in stripped if s != "."]
                forbid_norm = [_io.norm_rel_posix(x).rstrip("/") for x in _ops._FORBIDDEN_DEFAULT_PREFIXES]
                non_forbid = [
                    p for p in changed
                    if not any(
                        _io.norm_rel_posix(p) == pref or _io.norm_rel_posix(p).startswith(pref + "/")
                        for pref in forbid_norm
                    )
                ]
                eff_scopes = explicit + non_forbid
            else:
                eff_scopes = stripped
            vs = _run_verify_scope_scrubbed(
                str(wt_path), eff_scopes, base_ref=base_oid, max_diff_lines=task.get("max_diff_lines")
            )
            verdict = str(vs.get("verdict") or "BLOCK")
            reason = "ok" if verdict == "PASS" else str(vs.get("reason") or verdict.lower())
            contract_ok = True
            if task.get("output_contract"):
                c_ok, _, c_reason = _io.verify_output_contract(task, base_dir=str(wt_path))
                contract_ok = bool(c_ok)
                if not contract_ok:
                    reason = c_reason
                    if verdict == "PASS":
                        verdict = "BLOCK"
            safe_changed = [_sanitize_text(p) for p in sorted(changed)[:MAX_CHANGED_FILES]]
            return (verdict, contract_ok, safe_changed, len(changed), _sanitize_text(reason, 160), base_oid)
        finally:
            if created_wt:
                try:
                    _git(
                        None, ["worktree", "remove", "--force", "--force", "--", str(wt_path)],
                        work_tree=repo_dir, timeout_sec=15.0, check=False,
                    )
                except TeamError:
                    pass


def cmd_complete(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir, _, mid, ref = _resolve_ctx(args.team_repo, args.member)
    tid = _check_id(args.task_id, "task_id")
    rec = _read_receipt(git_dir, tid)
    claim_id = args.claim_id or (rec or {}).get("claim_id")
    if not claim_id or not _TOKEN_RE.match(str(claim_id)):
        raise TeamError("MISSING_CLAIM_ID", "valid --claim-id or local receipt required", 3)
    epoch = args.epoch if args.epoch is not None else (rec or {}).get("epoch")
    if epoch is None:
        raise TeamError("MISSING_EPOCH", "valid --epoch or local receipt required", 3)
    commit_oid = _check_clean_str(args.commit, "commit", 64)
    if not _HEX_RE.match(commit_oid):
        raise TeamError("BAD_OID", "commit must be a full hex SHA", 2)
    explicit_used_bp = _to_bp(args.used_pct, "used_pct", mode="ceil") if args.used_pct is not None else None
    summary, status = _check_clean_str(args.summary or f"Completed {tid}", "summary", max_len=240), args.status

    # Pre-run optional local verification outside team.lock so slow checkouts never starve withdraw.
    local_check: Optional[Tuple[str, bool, List[str], int, str, str]] = None
    if args.repo_dir:
        st_pre = _load_state(git_dir, _local_tip(git_dir, ref))
        t_pre, c_pre = st_pre["tasks"].get(tid), st_pre["claims"].get(tid)
        if t_pre and c_pre:
            local_check = _verify_commit_in_repo(
                pathlib.Path(args.repo_dir).expanduser().resolve(), t_pre, commit_oid,
                pinned_base_oid=c_pre.get("base_oid"), allow_gitlinks=bool(t_pre.get("allow_gitlinks", False)),
            )

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        now = _now_ts(args.now)
        now_iso, claim, task = _fmt_iso(now), state["claims"].get(tid), state["tasks"].get(tid)
        if not task or not claim:
            raise TeamError("TASK_OR_CLAIM_MISSING", f"missing task or claim for {tid}", 3)
        used_bp = explicit_used_bp if explicit_used_bp is not None else int(claim["reserved_bp"])
        prev_res = state["results"].get(tid)
        if (
            prev_res and prev_res.get("claim_id") == claim_id and int(prev_res.get("epoch", -1)) == int(epoch)
            and prev_res.get("commit_oid") == commit_oid and prev_res.get("member_id") == mid
            and prev_res.get("status") == status and prev_res.get("used_pct") == (used_bp / 100.0)
            and claim.get("claim_id") == claim_id
        ):
            return ({}, {"result": prev_res, "idempotent": True})
        if (
            claim.get("state") != "active" or claim.get("member_id") != mid or claim.get("claim_id") != claim_id
            or int(claim["epoch"]) != int(epoch) or now > (_parse_ts(claim.get("expires_at")) or 0.0)
        ):
            raise TeamError("LEASE_LOST", f"fencing or expiry mismatch for {tid}", 3)
        scope_verdict, contract_ok, changed_files, total_ch, pinned_base = (
            "UNVERIFIED", False, [], 0, claim.get("base_oid") or "",
        )
        if args.repo_dir:
            chk = local_check or _verify_commit_in_repo(
                pathlib.Path(args.repo_dir).expanduser().resolve(), task, commit_oid,
                pinned_base_oid=claim.get("base_oid"), allow_gitlinks=bool(task.get("allow_gitlinks", False)),
            )
            scope_verdict, contract_ok, changed_files, total_ch, reason, pinned_base = chk
            if status == "completed" and scope_verdict == "BLOCK":
                raise TeamError("VERIFY_BLOCKED", f"local completion check blocked: {reason}", 3)
        time_key = "completed_at" if status == "completed" else "released_at"
        new_claim = dict(
            claim, state=("done" if status == "completed" else "released"),
            used_pct=used_bp / 100.0, **{time_key: now_iso},
        )
        res_obj: Dict[str, Any] = {
            "schema": TEAM_SCHEMA, "task_id": tid, "claim_id": claim_id, "epoch": int(epoch),
            "member_id": mid, "branch": str(claim["branch"]), "commit_oid": commit_oid,
            "status": status, "completed_at": now_iso, "used_pct": used_bp / 100.0,
            "scope_verdict": scope_verdict, "contract_ok": contract_ok,
            "changed_files": changed_files, "changed_files_total": total_ch, "summary": summary,
        }
        if pinned_base:
            res_obj["base_oid"] = pinned_base
        updates: Dict[str, Optional[bytes]] = {
            f"claims/{tid}.json": _encode_json(new_claim, bucket="claims", name=tid),
            f"results/{tid}.json": _encode_json(res_obj, bucket="results", name=tid),
        }
        s_upd = _settle_member_usage(state, mid, used_bp)
        if s_upd:
            updates[s_upd[0]] = s_upd[1]
        return (updates, {"result": res_obj})

    tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: complete {tid}")
    return {"ok": True, "tip": tip, **meta}


def cmd_verify(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir, _, verifier, ref = _resolve_ctx(args.team_repo, args.verifier, key="verifier")
    tid, repo_dir = _check_id(args.task_id, "task_id"), pathlib.Path(args.repo_dir).expanduser().resolve()
    # Fetch and run verification outside the CAS write lock to prevent lock starvation.
    pre_tip = _fetch_tip_locked(git_dir, ref)
    pre_state = _load_state(git_dir, pre_tip)
    task, res, claim = pre_state["tasks"].get(tid), pre_state["results"].get(tid), pre_state["claims"].get(tid)
    if not task or not res or not claim:
        raise TeamError("MISSING_RESULT", f"missing task, claim, or result for {tid}", 3)
    if res.get("claim_id") != claim.get("claim_id") or int(res["epoch"]) != int(claim["epoch"]):
        raise TeamError("FENCED", "result does not match current claim epoch", 3)
    if verifier == claim.get("member_id"):
        raise TeamError("SELF_VERIFY_FORBIDDEN", "claimant cannot verify their own result", 3)
    prev_v = pre_state["verdicts"].get(tid)
    if _verdict_matches(prev_v, res, commit_oid=str(res["commit_oid"]), require_pass=True):
        return {"ok": True, "tip": pre_tip, "verdict": prev_v, "idempotent": True}
    if res.get("status") != "completed":
        verdict, contract_ok, safe_changed, total_ch, safe_reason, base_oid = (
            "BLOCK", False, [], 0, "result_not_completed", ""
        )
    else:
        verdict, contract_ok, safe_changed, total_ch, safe_reason, base_oid = _verify_commit_in_repo(
            repo_dir, task, str(res["commit_oid"]),
            pinned_base_oid=claim.get("base_oid") or res.get("base_oid"),
            allow_gitlinks=bool(task.get("allow_gitlinks", False)),
        )
    target_cid, target_ep, target_oid = str(res["claim_id"]), int(res["epoch"]), str(res["commit_oid"])

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        cur_r, cur_c = state["results"].get(tid), state["claims"].get(tid)
        if (
            not cur_r or not cur_c or cur_r.get("claim_id") != target_cid or int(cur_r["epoch"]) != target_ep
            or cur_r.get("commit_oid") != target_oid or cur_c.get("claim_id") != target_cid
        ):
            raise TeamError("FENCED", "result changed during verification; rerun verify", 3)
        cur_v = state["verdicts"].get(tid)
        if _verdict_matches(cur_v, cur_r, commit_oid=target_oid, require_pass=True):
            return ({}, {"verdict": cur_v, "idempotent": True})
        ver_obj: Dict[str, Any] = {
            "schema": TEAM_SCHEMA, "task_id": tid, "claim_id": target_cid, "epoch": target_ep,
            "commit_oid": target_oid, "verifier": verifier, "verdict": verdict,
            "contract_ok": contract_ok, "changed_files": safe_changed,
            "changed_files_total": total_ch, "verified_at": _fmt_iso(_now_ts(args.now)), "reason": safe_reason,
        }
        if base_oid:
            ver_obj["base_oid"] = base_oid
        return ({f"verdicts/{tid}.json": _encode_json(ver_obj, bucket="verdicts", name=tid)},
                {"verdict": ver_obj})

    tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: verify {tid}")
    return {"ok": meta["verdict"]["verdict"] == "PASS", "tip": tip, **meta}


def cmd_status(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir, _, _, ref = _resolve_ctx(args.team_repo)
    tip = _fetch_tip_locked(git_dir, ref) if args.sync else _local_tip(git_dir, ref)
    cache_stale = False if (args.sync or args.now is not None) else _is_sync_cache_stale(git_dir, ref, tip)
    state = _load_state(git_dir, tip)
    qstat = _build_quota_status(
        args.team_repo, sync=False, now_iso=args.now, preloaded_state=state, cache_stale_override=cache_stale,
    )
    return {
        "ok": True, "schema_version": "swarm-it.team-status.v1", "tip": tip,
        "team": state["team"], "local_withdrawn": _withdrawn_flag(git_dir).is_file(),
        "members": qstat["machines"],
        "tasks": sorted(state["tasks"].values(), key=lambda t: str(t["task_id"])),
        "claims": sorted(state["claims"].values(), key=lambda c: str(c["task_id"])),
        "results": sorted(state["results"].values(), key=lambda r: str(r["task_id"])),
        "verdicts": sorted(state["verdicts"].values(), key=lambda v: str(v["task_id"])),
        "ignored_entries": state["ignored"],
    }


def _render_status_md(data: Dict[str, Any]) -> str:
    lines = [
        "# Swarm-It Team Status", "",
        f"- Tip: `{data.get('tip') or 'empty'}` | Local withdrawn: **`{data['local_withdrawn']}`**", "",
        "## Members", "| Member | Online | Blocked | Reason | Shared Rem | Repos |",
        "| :--- | :---: | :---: | :--- | ---: | :--- |",
    ]
    for m in data["members"]:
        dg = m["dispatch_gate"]
        repos = ",".join(m["metadata"]["allowed_repos"]) or "-"
        lines.append(
            f"| `{m['id']}` | `{m['online']}` | `{dg['blocked']}` | `{dg['reason'] or 'ok'}` | "
            f"{dg['remaining_pct']}% | `{repos}` |"
        )
    lines.extend(["", "## Tasks"])
    claims = {c["task_id"]: c for c in data["claims"]}
    verdicts = {v["task_id"]: v for v in data["verdicts"]}
    for t in data["tasks"]:
        tid = t["task_id"]
        c = claims.get(tid)
        v = verdicts.get(tid)
        st = f"{c['state']}({c['member_id']},e{c['epoch']})" if c else "open"
        lines.append(f"- `{tid}` [{t['repo']}] tier=`{t['tier']}` state=`{st}` verdict=`{v['verdict'] if v else '-'}`")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="swarm_it_team.py", description="Git-based opt-in team federation for swarm-it.")
    sub = p.add_subparsers(dest="cmd", required=True)
    req, flg, app = {"required": True}, {"action": "store_true"}, {"action": "append"}
    init_opts = (
        ("--team-repo", {}), ("--member", req), ("--team-id", {"default": None}),
        ("--ref", {"default": "main"}), ("--remote", {"default": None}),
        ("--repo-map", app), ("--trusted-submitter", app),
    )
    adv_opts = (
        ("--opt-in", flg), ("--authorized-paid", flg), ("--auto-quota", flg), ("--auto-pool", {}),
        ("--provider", {"default": None}), ("--model-tier", {"default": None, "choices": sorted(_MODEL_TIERS)}),
        ("--remaining-pct", {"type": float, "default": None}),
        ("--reserve-pct", {"type": float, "default": RESERVE_FLOOR_PCT}),
        ("--max-contribution-pct", {"type": float, "required": True}),
        ("--contributed-pct", {"type": float, "default": None}),
        ("--max-tasks", {"type": int, "default": DEFAULT_MAX_TASKS}),
        ("--max-concurrent", {"type": int, "default": DEFAULT_MAX_CONCURRENT}),
        ("--allowed-repo", {**app, "required": True}), ("--reset-at", {}),
        ("--ttl-min", {"type": int, "default": 360}), ("--now", {}),
    )
    specs: Tuple[Tuple[str, str, Tuple[Tuple[str, Dict[str, Any]], ...]], ...] = (
        ("init", "Initialize or join a Git team coordination repo.", init_opts),
        ("join", "One-step init + opt-in advertise (defaults prefix to team/).",
         (*init_opts, *adv_opts, ("--allowed-branch-prefix", app))),
        ("advertise", "Opt in and publish expiring shared quota offer.",
         (("--team-repo", {}), ("--member", {}), *adv_opts, ("--allowed-branch-prefix", {**app, "required": True}))),
        ("withdraw", "Immediately revoke shared availability.", (
            ("--team-repo", {}), ("--member", {}),
            ("--in-flight", {"choices": ("keep", "release"), "default": "keep"}), ("--now", {}),
        )),
        ("quota", "SWARM_IT_REMOTE_CLI quota adapter.", (
            ("action", {"choices": ("status",)}), ("--team-repo", {}),
            ("--sync", flg), ("--no-sync", flg), ("--now", {}),
        )),
        ("submit", "Submit immutable task(s) with DAG and scope checks.", (
            ("--team-repo", {}), ("--submitter", {}), ("--tasks", {}), ("--task-id", {}),
            ("--repo", {}), ("--base-ref", {"default": "main"}), ("--branch-prefix", {"default": "team/"}),
            ("--write-scope", app), ("--depends-on", app), ("--tier", {"default": "T3"}),
            ("--priority", {"type": int, "default": 50}), ("--size", {"default": "M", "choices": ("S", "M", "L")}),
            ("--budget-pct", {"type": float}), ("--prefer", {}), ("--brief-path", {}),
            ("--max-diff-lines", {"type": int}), ("--summary", {}), ("--now", {}),
        )),
        ("release", "Release an active claim owned by this member.", (
            ("--team-repo", {}), ("--member", {}), ("--task-id", req), ("--claim-id", {}), ("--now", {}),
        )),
        ("complete", "Submit fenced completion result and settle quota.", (
            ("--team-repo", {}), ("--member", {}), ("--task-id", req), ("--claim-id", {}),
            ("--epoch", {"type": int}), ("--commit", req), ("--used-pct", {"type": float, "default": None}),
            ("--status", {"choices": ("completed", "failed", "blocked"), "default": "completed"}),
            ("--repo-dir", {}), ("--summary", {}), ("--now", {}),
        )),
        ("verify", "Independently verify result commit in detached worktree.", (
            ("--team-repo", {}), ("--verifier", {}), ("--task-id", req), ("--repo-dir", req), ("--now", {}),
        )),
        ("status", "Show team coordination state.", (
            ("--team-repo", {}), ("--sync", flg),
            ("--format", {"dest": "fmt", "choices": ("json", "md"), "default": "json"}), ("--now", {}),
        )),
    )
    for name, help_txt, opts in specs:
        sp = sub.add_parser(name, help=help_txt)
        for flag, kw in opts:
            eff = dict(kw)
            if eff.get("action") == "append" and "default" not in eff:
                eff["default"] = []
            sp.add_argument(flag, **eff)
    p_cl = sub.add_parser("claim", help="CAS-claim a task or renew an existing lease.")
    p_cl.add_argument("--team-repo", default=None)
    p_cl.add_argument("--member", default=None)
    grp = p_cl.add_mutually_exclusive_group(required=True)
    grp.add_argument("--task-id", default=None)
    grp.add_argument("--next", action="store_true")
    p_cl.add_argument("--lease-sec", type=int, default=None)
    p_cl.add_argument("--base-oid", default=None)
    p_cl.add_argument("--now", default=None)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "quota":
            res = _build_quota_status(
                args.team_repo, sync=(args.sync and not args.no_sync),
                auto_sync=(not args.sync and not args.no_sync), now_iso=args.now,
            )
            print(json.dumps(res, indent=2))
            return 0
        handlers = {
            "init": cmd_init, "join": cmd_join, "advertise": cmd_advertise, "withdraw": cmd_withdraw,
            "submit": cmd_submit, "claim": cmd_claim, "release": cmd_release,
            "complete": cmd_complete, "verify": cmd_verify, "status": cmd_status,
        }
        res = handlers[args.cmd](args)
        if args.cmd == "status" and args.fmt == "md":
            print(_render_status_md(res), end="")
        else:
            print(json.dumps(res, indent=2))
        return 0 if res.get("ok", True) else 3
    except TeamError as exc:
        print(json.dumps({"ok": False, "error": exc.code, "message": exc.message}), file=sys.stderr)
        return exc.exit_code
    except (ValueError, TimeoutError, OSError) as exc:
        msg = _sanitize_text(str(exc), 240)
        print(json.dumps({"ok": False, "error": "RUNTIME_ERROR", "message": msg}), file=sys.stderr)
        return 4 if isinstance(exc, (TimeoutError, OSError)) else 2


if __name__ == "__main__":
    raise SystemExit(main())
