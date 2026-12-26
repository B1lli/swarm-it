#!/usr/bin/env python3
"""swarm_it_team.py: Optional Git-based team federation companion for swarm-it.

Pure Python 3.9+ stdlib + git CLI. Zero daemons, zero central servers, zero
credential sharing. Integrates with `swarm_it.py census` via SWARM_IT_REMOTE_CLI
(`[script, "quota", "status"]` reading SWARM_IT_TEAM_REPO).
"""

from __future__ import annotations

import argparse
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
DEFAULT_FETCH_TIMEOUT_SEC = 5.0
MAX_JSON_BYTES = 65536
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
_TIERS = frozenset({"T1", "T2", "T3", "T4"})
_MODEL_TIERS = frozenset({"flagship", "standard", "lean"})
_SIZE_BUDGET_PCT = {"S": 2.0, "M": 5.0, "L": 10.0}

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
        "used_pct", "released_at", "completed_at",
    }
)
_RESULT_KEYS = frozenset(
    {
        "schema", "task_id", "claim_id", "epoch", "member_id", "branch",
        "commit_oid", "status", "completed_at", "used_pct", "scope_verdict",
        "contract_ok", "changed_files", "summary",
    }
)
_VERDICT_KEYS = frozenset(
    {
        "schema", "task_id", "claim_id", "epoch", "commit_oid", "verifier",
        "verdict", "contract_ok", "changed_files", "verified_at", "reason",
    }
)
_CONTRACT_KEYS = frozenset({"expected_files", "min_bytes", "json_validate", "summary_field"})
_CLAIM_STATES = frozenset({"active", "released", "done"})
_RESULT_STATUSES = frozenset({"completed", "failed", "blocked"})
_VERDICTS = frozenset({"PASS", "DRIFT", "BLOCK"})


class TeamError(RuntimeError):
    """Domain error mapped to a stable non-zero exit code."""

    def __init__(self, code: str, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


# ---------------------------------------------------------------------------
# Time, validation, redaction, and quota math helpers
# ---------------------------------------------------------------------------

def _now_ts(now_override: Optional[str] = None) -> float:
    if now_override:
        ts = _parse_ts(now_override)
        if ts is None:
            raise TeamError("BAD_TIMESTAMP", f"invalid --now timestamp: {now_override}")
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


def _to_bp(val: Any, name: str, *, lo: int = 0, hi: int = 10000) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise TeamError("BAD_NUMBER", f"{name} must be numeric")
    f = float(val)
    if not math.isfinite(f):
        raise TeamError("BAD_NUMBER", f"{name} must be finite")
    bp = int(round(f * 100.0))
    if bp < lo or bp > hi:
        raise TeamError("OUT_OF_RANGE", f"{name} must be in [{lo / 100.0}, {hi / 100.0}]")
    return bp


def _check_id(raw: Any, label: str = "id") -> str:
    if not isinstance(raw, str) or not _ID_RE.match(raw) or ".." in raw:
        raise TeamError("BAD_ID", f"invalid {label}: {raw!r}")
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


def _check_keys(obj: Any, allowed: Union[Set[str], FrozenSet[str]], label: str) -> Dict[str, Any]:
    if not isinstance(obj, dict):
        raise TeamError("BAD_SCHEMA", f"{label} must be a JSON object")
    extra = sorted(set(obj.keys()) - set(allowed))
    if extra:
        raise TeamError("UNKNOWN_KEY", f"{label} has unexpected keys: {extra}")
    return obj


def _check_branch_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or _CTRL_RE.search(prefix) or not prefix.endswith("/"):
        raise TeamError("BAD_PREFIX", f"branch prefix must end with '/': {prefix!r}")
    if prefix.startswith("-") or prefix.startswith("/") or ".." in prefix or "\\" in prefix or "*" in prefix:
        raise TeamError("BAD_PREFIX", f"unsafe branch prefix: {prefix!r}")
    probe = prefix + "probe"
    if not _is_valid_branch_name(probe):
        raise TeamError("BAD_PREFIX", f"invalid branch prefix: {prefix!r}")
    return prefix


def _check_branch_name(branch: str) -> str:
    if not isinstance(branch, str) or not branch or branch.startswith("-") or _CTRL_RE.search(branch):
        raise TeamError("BAD_BRANCH", f"invalid branch name: {branch!r}")
    if not _is_valid_branch_name(branch):
        raise TeamError("BAD_BRANCH", f"git rejected branch name: {branch!r}")
    return branch


def _is_valid_branch_name(branch: str) -> bool:
    if not branch or branch.startswith("-") or _CTRL_RE.search(branch):
        return False
    proc = subprocess.run(
        ["git", "check-ref-format", "--branch", branch],
        capture_output=True, text=True, env=_safe_git_env(), timeout=2.0, check=False,
    )
    return proc.returncode == 0


def _check_oid_or_ref(val: str, label: str = "base_ref") -> str:
    s = _check_clean_str(val, label, 128)
    if s.startswith("-") or "\\" in s or ".." in s:
        raise TeamError("BAD_REF", f"unsafe {label}: {s!r}")
    if _HEX_RE.match(s):
        return s
    if not _is_valid_branch_name(s) and s != "HEAD":
        raise TeamError("BAD_REF", f"invalid {label}: {s!r}")
    return s


def _parse_scope(raw: str, default_repo: str) -> Tuple[str, str]:
    """Canonicalize 'repo:path' or bare 'path' into (repo_id, norm_rel_path)."""
    if not isinstance(raw, str) or _CTRL_RE.search(raw) or "\\" in raw:
        raise TeamError("BAD_SCOPE", f"unsafe write_scope entry: {raw!r}")
    s = raw.strip()
    if ":" in s:
        repo_part, path_part = s.split(":", 1)
    else:
        repo_part, path_part = default_repo, s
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
    if not _io.is_safe_rel_path(p):
        raise TeamError("BAD_SCOPE", f"traversal or unsafe path in write_scope: {raw!r}")
    norm = _io.norm_rel_posix(p).rstrip("/")
    if not norm or norm == ".." or norm.startswith("../") or "/../" in norm:
        raise TeamError("BAD_SCOPE", f"escaped path in write_scope: {raw!r}")
    for seg in norm.split("/"):
        if _io.is_sensitive_filename(seg):
            raise TeamError("SENSITIVE_SCOPE", f"sensitive path rejected in write_scope: {raw!r}", 3)
    return (repo_id, norm)


def _canonical_scope_str(raw: str, default_repo: str) -> str:
    repo_id, path = _parse_scope(raw, default_repo)
    return f"{repo_id}:{path}" if path else f"{repo_id}:"


def _scopes_collide(a: Tuple[str, str], b: Tuple[str, str]) -> bool:
    """Component-aware collision: src/a and src/ab do NOT collide."""
    if a[0] != b[0]:
        return False
    pa, pb = a[1], b[1]
    if not pa or not pb:
        return True
    if pa == pb:
        return True
    return pa.startswith(pb + "/") or pb.startswith(pa + "/")


def _any_scope_collision(
    scopes_a: Sequence[Tuple[str, str]], scopes_b: Sequence[Tuple[str, str]]
) -> Optional[str]:
    for sa in scopes_a:
        for sb in scopes_b:
            if _scopes_collide(sa, sb):
                return f"{sa[0]}:{sa[1]}"
    return None


def _check_dag_acyclic(tasks: Dict[str, Dict[str, Any]]) -> None:
    """3-color DFS cycle detection (avoids graphlib import for Py3.9 allowlist)."""
    state: Dict[str, int] = {}

    def _visit(tid: str) -> None:
        st = state.get(tid, 0)
        if st == 2:
            return
        if st == 1:
            raise TeamError("DAG_CYCLE", f"dependency cycle detected involving {tid}", 3)
        state[tid] = 1
        task = tasks.get(tid)
        if task:
            for dep in task.get("depends_on") or []:
                if dep in tasks:
                    _visit(dep)
        state[tid] = 2

    for tid in sorted(tasks):
        _visit(tid)


def _compute_quota_bp(
    quota: Dict[str, Any], *, outstanding_bp: int = 0
) -> Tuple[int, int, int, int, List[str]]:
    """Return (remaining_bp, reserve_bp, cap_avail_bp, usable_bp, reasons)."""
    reasons: List[str] = []
    if bool(quota.get("is_metered_paid")) or bool(quota.get("authorized_paid")):
        reasons.append("paid_not_allowed")
    rem_bp = _to_bp(quota.get("remaining_pct", 0.0), "remaining_pct")
    raw_res_bp = _to_bp(quota.get("reserve_pct", RESERVE_FLOOR_PCT), "reserve_pct")
    res_bp = max(RESERVE_FLOOR_BP, raw_res_bp)
    max_c_bp = _to_bp(quota.get("max_contribution_pct", 0.0), "max_contribution_pct")
    contrib_bp = _to_bp(quota.get("contributed_pct", 0.0), "contributed_pct")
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


def _member_outstanding_bp(claims: Dict[str, Dict[str, Any]], member_id: str) -> int:
    return sum(
        int(c.get("reserved_bp", 0))
        for c in claims.values()
        if c.get("member_id") == member_id and c.get("state") == "active"
    )


def _member_task_counts(claims: Dict[str, Dict[str, Any]], member_id: str) -> Tuple[int, int]:
    active = 0
    total = 0
    for c in claims.values():
        if c.get("member_id") != member_id:
            continue
        if c.get("state") == "active":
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
        "-c", "submodule.recurse=false", "-c", "core.fsmonitor=false", "-c", "diff.external=",
    ]
    if work_tree is not None:
        cmd.extend(["-C", str(work_tree)])
    elif git_dir is not None:
        cmd.extend(["--git-dir", str(git_dir)])
    cmd.extend(args)
    try:
        proc = subprocess.run(
            cmd,
            input=input_bytes,
            capture_output=True,
            timeout=timeout_sec,
            env=_safe_git_env(extra_env),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TeamError("GIT_ERROR", f"git invocation failed: {type(exc).__name__}", 4) from exc
    if check and proc.returncode != 0:
        err = _io.cjk_boundary_redact(proc.stderr.decode("utf-8", errors="replace").strip()[:240])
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
        proc = _git(None, ["rev-parse", "--git-dir"], work_tree=rp, check=True)
        out = proc.stdout.decode("utf-8").strip()
        p = pathlib.Path(out)
        return p if p.is_absolute() else (rp / p).resolve()
    raise TeamError("BAD_REPO", f"not a git repository: {rp.name}", 2)


def _local_dir(git_dir: pathlib.Path) -> pathlib.Path:
    return git_dir / "swarm-team"


def _policy_path(git_dir: pathlib.Path) -> pathlib.Path:
    return _local_dir(git_dir) / "policy.json"


def _withdrawn_flag(git_dir: pathlib.Path) -> pathlib.Path:
    return _local_dir(git_dir) / "WITHDRAWN"


def _receipt_path(git_dir: pathlib.Path, task_id: str) -> pathlib.Path:
    return _local_dir(git_dir) / "receipts" / f"{_check_id(task_id, 'task_id')}.json"


def _validate_ref_full(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.startswith("refs/heads/"):
        raise TeamError("BAD_REF", f"invalid coordination ref: {raw!r}", 2)
    short = raw[len("refs/heads/"):]
    return f"refs/heads/{_check_branch_name(short)}"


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


def _save_policy(git_dir: pathlib.Path, policy: Dict[str, Any]) -> None:
    _io.atomic_write_text_durable(str(_policy_path(git_dir)), json.dumps(policy, indent=2) + "\n", mode=0o600)


def _has_origin(git_dir: pathlib.Path) -> bool:
    proc = _git(git_dir, ["remote", "get-url", "origin"], check=False)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _tracking_ref(ref: str) -> str:
    full = _validate_ref_full(ref)
    short = full[len("refs/heads/"):]
    return f"refs/remotes/origin/{short}"


def _fetch_tip(git_dir: pathlib.Path, ref: str, *, timeout_sec: float = DEFAULT_FETCH_TIMEOUT_SEC) -> Optional[str]:
    """Fetch authoritative ref without '+' (so history rewind/delete fails closed)."""
    full = _validate_ref_full(ref)
    if not _has_origin(git_dir):
        proc = _git(git_dir, ["rev-parse", "--verify", full], check=False)
        return proc.stdout.decode("utf-8").strip() if proc.returncode == 0 else None
    ls_out = _git(git_dir, ["ls-remote", "--heads", "origin", "--", full], timeout_sec=timeout_sec, check=True)
    if not ls_out.stdout.strip():
        if _local_tip(git_dir, full) is not None:
            raise TeamError("REWIND_OR_FETCH", "remote ref disappeared (possible history wipe)", 4)
        return None
    tref = _tracking_ref(full)
    proc = _git(git_dir, ["fetch", "--no-tags", "origin", f"{full}:{tref}"], timeout_sec=timeout_sec, check=False)
    if proc.returncode != 0:
        err = _io.cjk_boundary_redact(proc.stderr.decode("utf-8", errors="replace").strip()[:200])
        raise TeamError("REWIND_OR_FETCH", f"fetch failed closed (possible rewind): {err}", 4)
    rev = _git(git_dir, ["rev-parse", "--verify", tref], check=True)
    oid = rev.stdout.decode("utf-8").strip()
    if not _HEX_RE.match(oid):
        raise TeamError("BAD_OID", "invalid fetched tip OID", 4)
    return oid


def _local_tip(git_dir: pathlib.Path, ref: str) -> Optional[str]:
    tref = _tracking_ref(ref) if _has_origin(git_dir) else ref
    proc = _git(git_dir, ["rev-parse", "--verify", tref], check=False)
    if proc.returncode != 0:
        return None
    oid = proc.stdout.decode("utf-8").strip()
    return oid if _HEX_RE.match(oid) else None


def _is_ancestor(git_dir: pathlib.Path, anc: str, desc: str) -> bool:
    if not _HEX_RE.match(anc) or not _HEX_RE.match(desc):
        return False
    proc = _git(git_dir, ["merge-base", "--is-ancestor", anc, desc], check=False)
    return proc.returncode == 0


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


def _validate_loaded_record(bucket: str, name: str, obj: Dict[str, Any]) -> bool:
    if obj.get("schema") != TEAM_SCHEMA:
        return False
    allowed_map = {
        "team": _TEAM_KEYS,
        "members": _MEMBER_KEYS,
        "tasks": _TASK_KEYS,
        "claims": _CLAIM_KEYS,
        "results": _RESULT_KEYS,
        "verdicts": _VERDICT_KEYS,
    }
    if set(obj.keys()) - allowed_map[bucket]:
        return False
    id_field = {"members": "member_id", "tasks": "task_id", "claims": "task_id",
                "results": "task_id", "verdicts": "task_id"}.get(bucket)
    if id_field and obj.get(id_field) != name:
        return False
    if bucket == "members":
        qs = obj.get("quotas")
        if not isinstance(qs, list):
            return False
        for q in qs:
            if not isinstance(q, dict) or (set(q.keys()) - _QUOTA_KEYS):
                return False
    elif bucket == "claims":
        if obj.get("state") not in _CLAIM_STATES:
            return False
        rb = obj.get("reserved_bp", 0)
        if isinstance(rb, bool) or not isinstance(rb, int) or rb < 0 or rb > 10000:
            return False
    elif bucket == "results" and obj.get("status") not in _RESULT_STATUSES:
        return False
    elif bucket == "verdicts" and obj.get("verdict") not in _VERDICTS:
        return False
    try:
        _redact_json_strings(obj, bucket)
    except TeamError:
        return False
    return True


def _load_state(git_dir: pathlib.Path, tip: Optional[str]) -> Dict[str, Any]:
    state: Dict[str, Any] = {
        "team": None,
        "members": {},
        "tasks": {},
        "claims": {},
        "results": {},
        "verdicts": {},
        "ignored": [],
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
        if len(parts) < 4:
            state["ignored"].append(rel)
            continue
        mode, otype, oid, sz_s = parts[0], parts[1], parts[2], parts[3]
        slot = _known_coord_path(rel)
        if slot is None or mode != "100644" or otype != "blob" or not sz_s.isdigit() or int(sz_s) > MAX_JSON_BYTES:
            state["ignored"].append(rel)
            continue
        entries.append((slot[0], slot[1], oid))
    blobs = _read_blobs(git_dir, [e[2] for e in entries])
    for bucket, name, oid in entries:
        raw = blobs.get(oid)
        if raw is None:
            state["ignored"].append(f"{bucket}/{name}.json")
            continue
        try:
            obj = _io.loads_json_strict(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            state["ignored"].append(f"{bucket}/{name}.json")
            continue
        if not isinstance(obj, dict) or not _validate_loaded_record(bucket, name, obj):
            state["ignored"].append(f"{bucket}/{name}.json")
            continue
        if bucket == "team":
            state["team"] = obj
        else:
            state[bucket][name] = obj
    return state


def _build_commit(
    git_dir: pathlib.Path, parent: Optional[str], updates: Dict[str, Optional[bytes]], message: str
) -> str:
    with tempfile.TemporaryDirectory(prefix="swarm-team-idx-") as tmp:
        idx_env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        if parent:
            _git(git_dir, ["read-tree", parent], extra_env=idx_env, check=True)
        for rel, data in sorted(updates.items()):
            if _known_coord_path(rel) is None:
                raise TeamError("BAD_COORD_PATH", f"refusing to write unexpected path: {rel}", 3)
            if data is None:
                _git(git_dir, ["update-index", "--force-remove", "--", rel], extra_env=idx_env, check=True)
            else:
                if len(data) > MAX_JSON_BYTES:
                    raise TeamError("OVERSIZE_JSON", f"payload exceeds {MAX_JSON_BYTES} bytes: {rel}", 2)
                h = _git(git_dir, ["hash-object", "-w", "--stdin"], input_bytes=data, extra_env=idx_env, check=True)
                oid = h.stdout.decode("ascii").strip()
                _git(
                    git_dir,
                    ["update-index", "--add", "--cacheinfo", f"100644,{oid},{rel}"],
                    extra_env=idx_env,
                    check=True,
                )
        tree_oid = _git(git_dir, ["write-tree"], extra_env=idx_env, check=True).stdout.decode("ascii").strip()
    args = ["commit-tree", tree_oid]
    if parent:
        args.extend(["-p", parent])
    args.extend(["-m", message])
    return _git(git_dir, args, check=True).stdout.decode("ascii").strip()


def _push_cas(git_dir: pathlib.Path, new_commit: str, expected_parent: Optional[str], ref: str) -> bool:
    full = _validate_ref_full(ref)
    if not _has_origin(git_dir):
        old_oid = expected_parent if expected_parent else ("0" * len(new_commit))
        proc = _git(git_dir, ["update-ref", full, new_commit, old_oid], check=False)
        return proc.returncode == 0
    proc = _git(git_dir, ["push", "origin", "--", f"{new_commit}:{full}"], timeout_sec=10.0, check=False)
    if proc.returncode == 0:
        _git(git_dir, ["update-ref", _tracking_ref(full), new_commit], check=False)
        return True
    err_txt = _io.cjk_boundary_redact(proc.stderr.decode("utf-8", errors="replace").strip()[:200])
    try:
        remote_tip = _fetch_tip(git_dir, full)
    except TeamError:
        raise TeamError("GIT_ERROR", f"push failed and refetch failed: {err_txt}", 4)
    if remote_tip and _is_ancestor(git_dir, new_commit, remote_tip):
        return True
    if remote_tip == expected_parent:
        raise TeamError("GIT_ERROR", f"push rejected without tip advance: {err_txt}", 4)
    return False


def _encode_json(obj: Dict[str, Any]) -> bytes:
    return (json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _transact(
    git_dir: pathlib.Path,
    ref: str,
    mutate: Callable[[Dict[str, Any]], Tuple[Dict[str, Optional[bytes]], Any]],
    message: str,
    *,
    max_tries: int = MAX_CAS_TRIES,
    on_commit: Optional[Callable[[Any], None]] = None,
) -> Tuple[Optional[str], Any]:
    lock_p = _local_dir(git_dir) / "team.lock"
    with _io.file_lock(str(lock_p), timeout_sec=15.0):
        for attempt in range(max_tries):
            tip = _fetch_tip(git_dir, ref)
            state = _load_state(git_dir, tip)
            updates, meta = mutate(state)
            if not updates:
                if on_commit:
                    on_commit(meta)
                return (tip, meta)
            new_commit = _build_commit(git_dir, tip, updates, message)
            if _push_cas(git_dir, new_commit, tip, ref):
                if on_commit:
                    on_commit(meta)
                return (new_commit, meta)
            cap_s = min(MAX_BACKOFF_SEC, 0.08 * (2 ** attempt))
            time.sleep((secrets.randbelow(1000) / 1000.0) * cap_s)
    raise TeamError("CAS_CONTENTION", "CAS push contention exhausted retries; do not start work", 4)


def _write_receipt(git_dir: pathlib.Path, task_id: str, receipt: Dict[str, Any]) -> None:
    _io.atomic_write_text_durable(
        str(_receipt_path(git_dir, task_id)),
        json.dumps(receipt, indent=2) + "\n",
        mode=0o600,
    )


def _read_receipt(git_dir: pathlib.Path, task_id: str) -> Optional[Dict[str, Any]]:
    rp = _receipt_path(git_dir, task_id)
    if not rp.is_file() or rp.is_symlink():
        return None
    try:
        data = _io.read_json_strict(str(rp))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _resolve_repo_arg(team_repo: Optional[str]) -> pathlib.Path:
    raw = team_repo or os.environ.get(TEAM_REPO_ENV, "")
    if not raw:
        raise TeamError("NO_TEAM_REPO", f"set --team-repo or {TEAM_REPO_ENV}", 2)
    return pathlib.Path(raw)


# ---------------------------------------------------------------------------
# Eligibility & quota status (SWARM_IT_REMOTE_CLI contract)
# ---------------------------------------------------------------------------

def _is_dep_satisfied(dep_id: str, state: Dict[str, Any]) -> bool:
    res = state["results"].get(dep_id)
    ver = state["verdicts"].get(dep_id)
    if not res or not ver:
        return False
    if res.get("status") != "completed" or ver.get("verdict") != "PASS" or not ver.get("contract_ok"):
        return False
    return (
        res.get("claim_id") == ver.get("claim_id")
        and res.get("epoch") == ver.get("epoch")
        and res.get("commit_oid") == ver.get("commit_oid")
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
    team_repo: Optional[str], *, sync: bool = False, now_iso: Optional[str] = None,
    preloaded_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    global_policy = {"stop_dispatch_below_pct": RESERVE_FLOOR_PCT, "dispatch_paused": False}
    raw = team_repo or os.environ.get(TEAM_REPO_ENV, "")
    if not raw:
        return {"global_policy": global_policy, "machines": []}
    rp = pathlib.Path(raw).expanduser()
    if not rp.exists():
        return {"global_policy": global_policy, "machines": []}
    try:
        git_dir = _resolve_git_dir(rp)
    except TeamError:
        return {"global_policy": global_policy, "machines": []}

    now = _now_ts(now_iso)
    local_pol: Dict[str, Any] = {}
    try:
        local_pol = _load_policy(git_dir)
    except TeamError:
        pass
    ref = str(local_pol.get("ref") or DEFAULT_REF)
    local_withdrawn = _withdrawn_flag(git_dir).is_file()
    local_mid = str(local_pol.get("member_id") or "")

    cache_stale = False
    if preloaded_state is not None:
        state = preloaded_state
    else:
        if sync and _has_origin(git_dir):
            try:
                tip = _fetch_tip(git_dir, ref, timeout_sec=DEFAULT_FETCH_TIMEOUT_SEC)
            except TeamError:
                tip = _local_tip(git_dir, ref)
                cache_stale = True
        else:
            tip = _local_tip(git_dir, ref)
            if now_iso is None and _has_origin(git_dir):
                fh = git_dir / "FETCH_HEAD"
                if fh.is_file() and (time.time() - fh.stat().st_mtime) > DEFAULT_CACHE_STALE_SEC:
                    cache_stale = True
        state = _load_state(git_dir, tip)
    team = state.get("team") or {}
    ttl_sec = int(team.get("heartbeat_ttl_sec") or DEFAULT_HEARTBEAT_TTL_SEC)
    machines: List[Dict[str, Any]] = []

    for mid in sorted(state["members"]):
        m = state["members"][mid]
        is_self_withdrawn = local_withdrawn and mid == local_mid
        opt_in = bool(m.get("opt_in")) and m.get("status") == "active" and not is_self_withdrawn
        upd_ts = _parse_ts(m.get("updated_at"))
        is_stale = upd_ts is None or (now - upd_ts) > ttl_sec or cache_stale
        active_cnt, total_cnt = _member_task_counts(state["claims"], mid)
        out_bp = _member_outstanding_bp(state["claims"], mid)
        cap_tasks = int(m.get("max_tasks", DEFAULT_MAX_TASKS))
        cap_conc = int(m.get("max_concurrent", DEFAULT_MAX_CONCURRENT))
        task_blocked = total_cnt >= cap_tasks or active_cnt >= cap_conc
        m_reason: Optional[str] = None
        if not opt_in:
            m_reason = "withdrawn"
        elif is_stale:
            m_reason = "stale_cache" if cache_stale else "stale_member"
        elif task_blocked:
            m_reason = "task_cap_reached"
        online = opt_in and not is_stale
        paused = not opt_in

        quotas_out: List[Dict[str, Any]] = []
        best_usable = 0.0
        best_reset: Optional[str] = None
        for q in m.get("quotas") or []:
            if not isinstance(q, dict):
                continue
            try:
                _, _, _, usable_bp, q_reasons = _compute_quota_bp(q, outstanding_bp=out_bp)
            except TeamError:
                quotas_out.append(
                    {
                        "provider": str(q.get("provider") or "unknown"),
                        "status": "blocked",
                        "blocked": True,
                        "remaining_pct": 0.0,
                        "reset_at": None,
                        "updated_at": q.get("measured_at") or m.get("updated_at"),
                    }
                )
                continue
            if bool(m.get("authorized_paid")):
                q_reasons.append("paid_not_allowed")
            reset_ts = _parse_ts(q.get("reset_at"))
            exp_ts = _parse_ts(q.get("expires_at"))
            if reset_ts is not None and reset_ts <= now:
                q_reasons.append("reset_passed_stale")
            if exp_ts is None or exp_ts <= now:
                q_reasons.append("offer_expired")
            usable_pct = round(usable_bp / 100.0, 2)
            blocked = bool(m_reason) or bool(q_reasons)
            # Expose shared headroom only (10 + usable) so private remaining balance stays hidden.
            shared_rem = round(RESERVE_FLOOR_PCT + usable_pct, 2) if (not blocked and usable_pct > 0) else 0.0
            status_lbl = "exhausted" if usable_pct <= 0.0 else ("blocked" if blocked else "eligible")
            raw_prov = str(q.get("provider") or "codex")
            m_tier = str(q.get("model_tier") or "standard")
            # Encode non-flagship tier in provider label so untouched swarm_it.py infers lean/standard accurately.
            if m_tier == "lean" and "lean" not in raw_prov.lower():
                pub_prov = f"{raw_prov}-lean"
            elif m_tier == "standard" and "sonnet" not in raw_prov.lower() and "standard" not in raw_prov.lower():
                pub_prov = f"{raw_prov}-sonnet"
            else:
                pub_prov = raw_prov
            quotas_out.append(
                {
                    "provider": pub_prov,
                    "model_tier": m_tier,
                    "status": status_lbl,
                    "blocked": blocked,
                    "remaining_pct": shared_rem,
                    "reset_at": q.get("reset_at"),
                    "updated_at": q.get("measured_at") or m.get("updated_at"),
                }
            )
            if not blocked and usable_pct > best_usable:
                best_usable = usable_pct
                best_reset = q.get("reset_at")

        gate_blocked = bool(m_reason) or best_usable <= 0.0
        gate_reason = m_reason or ("no_shared_quota" if best_usable <= 0.0 else None)
        gate_rem = round(RESERVE_FLOOR_PCT + best_usable, 2) if not gate_blocked else 0.0
        machines.append(
            {
                "id": mid,
                "online": online,
                "last_seen_at": m.get("updated_at"),
                "metadata": {
                    "view": "shared",
                    "allowed_repos": list(m.get("allowed_repos") or []),
                    "allowed_branch_prefixes": list(m.get("allowed_branch_prefixes") or []),
                    "active_claims": active_cnt,
                    "max_concurrent": cap_conc,
                },
                "dispatch_gate": {
                    "blocked": gate_blocked,
                    "reason": gate_reason,
                    "effective_stop_below_pct": RESERVE_FLOOR_PCT,
                    "remaining_pct": gate_rem,
                    "reset_at": best_reset,
                },
                "quota_policy": {"dispatch_paused": paused},
                "quotas": quotas_out,
            }
        )
    return {"global_policy": global_policy, "machines": machines}


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def cmd_init(args: argparse.Namespace) -> Dict[str, Any]:
    rp = pathlib.Path(args.team_repo).expanduser().resolve()
    member_id = _check_id(args.member, "member_id")
    team_id = _check_id(args.team_id or "default-team", "team_id")
    raw_ref = args.ref[len("refs/heads/"):] if args.ref.startswith("refs/heads/") else args.ref
    ref = _check_branch_name(raw_ref)
    full_ref = f"refs/heads/{ref}"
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
        if _has_origin(git_dir):
            _git(git_dir, ["remote", "set-url", "origin", "--", args.remote], check=True)
        else:
            _git(git_dir, ["remote", "add", "origin", "--", args.remote], check=True)
    repo_map: Dict[str, str] = {}
    for spec in args.repo_map or []:
        if "=" not in spec:
            raise TeamError("BAD_REPO_MAP", f"expected alias=path, got {spec!r}")
        alias, path_s = spec.split("=", 1)
        repo_map[_check_id(alias, "repo alias")] = str(pathlib.Path(path_s).expanduser().resolve())
    policy = {
        "schema": TEAM_SCHEMA,
        "team_id": team_id,
        "member_id": member_id,
        "ref": full_ref,
        "repo_map": repo_map,
        "trusted_submitters": [_check_id(x, "submitter") for x in (args.trusted_submitter or [])],
    }
    _save_policy(git_dir, policy)

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        if state["team"] is not None:
            return ({}, {"team_created": False, "team_id": state["team"].get("team_id")})
        team_obj = {
            "schema": TEAM_SCHEMA,
            "team_id": team_id,
            "ref": full_ref,
            "reserve_floor_pct": RESERVE_FLOOR_PCT,
            "authorized_paid": False,
            "reset_policy": "NO_RESET_FOREVER",
            "default_lease_sec": DEFAULT_LEASE_SEC,
            "clock_skew_sec": DEFAULT_CLOCK_SKEW_SEC,
            "heartbeat_ttl_sec": DEFAULT_HEARTBEAT_TTL_SEC,
        }
        return ({"team.json": _encode_json(team_obj)}, {"team_created": True, "team_id": team_id})

    tip, meta = _transact(git_dir, full_ref, _mutate, "swarm-team: init")
    return {"ok": True, "team_repo": str(rp), "member_id": member_id, "tip": tip, **meta}


def cmd_advertise(args: argparse.Namespace) -> Dict[str, Any]:
    if not args.opt_in:
        raise TeamError("OPT_IN_REQUIRED", "explicit --opt-in required (use withdraw to revoke)", 3)
    if args.authorized_paid:
        raise TeamError("PAID_FORBIDDEN", "team federation forbids authorized_paid metered pools", 3)
    git_dir = _resolve_git_dir(_resolve_repo_arg(args.team_repo))
    pol = _load_policy(git_dir)
    mid = _check_id(args.member or pol.get("member_id"), "member_id")
    ref = str(pol.get("ref") or DEFAULT_REF)
    now = _now_ts(args.now)
    allowed_repos = sorted({_check_id(r, "allowed_repo") for r in (args.allowed_repo or [])})
    if not allowed_repos:
        raise TeamError("EMPTY_ALLOWLIST", "at least one --allowed-repo is required", 2)
    prefixes = sorted({_check_branch_prefix(p) for p in (args.allowed_branch_prefix or [])})
    if not prefixes:
        raise TeamError("EMPTY_ALLOWLIST", "at least one --allowed-branch-prefix ending in '/' is required", 2)
    raw_res_bp = _to_bp(args.reserve_pct, "reserve_pct")
    eff_res_bp = max(RESERVE_FLOOR_BP, raw_res_bp)
    eff_res = eff_res_bp / 100.0
    adv_started_ns = time.time_ns()
    reset_at = args.reset_at
    if reset_at and _parse_ts(reset_at) is None:
        raise TeamError("BAD_TIMESTAMP", f"invalid --reset-at: {reset_at}")
    ttl_min = max(5, min(1440, int(args.ttl_min)))
    tier = args.model_tier
    if tier not in _MODEL_TIERS:
        raise TeamError("BAD_TIER", f"invalid model_tier: {tier}")
    raw_contrib = args.contributed_pct
    if raw_contrib is not None:
        init_contrib_bp = _to_bp(raw_contrib, "contributed_pct")
    else:
        init_contrib_bp = None
    q_base: Dict[str, Any] = {
        "provider": _check_id(args.provider, "provider"),
        "model_tier": tier,
        "remaining_pct": _to_bp(args.remaining_pct, "remaining_pct") / 100.0,
        "reserve_pct": _to_bp(eff_res, "reserve_pct") / 100.0,
        "max_contribution_pct": _to_bp(args.max_contribution_pct, "max_contribution_pct") / 100.0,
        "contributed_pct": (init_contrib_bp or 0) / 100.0,
        "reset_at": reset_at,
        "measured_at": _fmt_iso(now),
        "expires_at": _fmt_iso(now + ttl_min * 60),
        "is_metered_paid": False,
        "authorized_paid": False,
    }
    _compute_quota_bp(q_base)

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        prev = state["members"].get(mid) or {}
        next_epoch = int(prev.get("epoch", 0)) + 1
        q_obj = dict(q_base)
        prev_qs = prev.get("quotas") or []
        prev_q = prev_qs[0] if prev_qs and isinstance(prev_qs[0], dict) else {}
        prev_contrib_bp = _to_bp(prev_q.get("contributed_pct", 0.0), "contributed_pct") if prev_q else 0
        if init_contrib_bp is None:
            q_obj["contributed_pct"] = prev_contrib_bp / 100.0
        elif init_contrib_bp < prev_contrib_bp:
            prev_rst = _parse_ts(prev_q.get("reset_at"))
            new_rst = _parse_ts(reset_at)
            if prev_rst is None or new_rst is None or now < prev_rst or new_rst <= prev_rst:
                raise TeamError(
                    "NO_RESET_FOREVER",
                    "cannot lower contributed_pct before prior reset expires with a later window",
                    3,
                )
        member_obj = {
            "schema": TEAM_SCHEMA,
            "member_id": mid,
            "epoch": next_epoch,
            "opt_in": True,
            "status": "active",
            "authorized_paid": False,
            "updated_at": _fmt_iso(now),
            "max_tasks": max(1, int(args.max_tasks)),
            "max_concurrent": max(1, int(args.max_concurrent)),
            "allowed_repos": allowed_repos,
            "allowed_branch_prefixes": prefixes,
            "quotas": [q_obj],
        }
        out_bp = _member_outstanding_bp(state["claims"], mid)
        _, _, _, usable_bp, q_reasons = _compute_quota_bp(q_obj, outstanding_bp=out_bp)
        return (
            {f"members/{mid}.json": _encode_json(member_obj)},
            {
                "member_id": mid,
                "epoch": next_epoch,
                "effective_reserve_pct": q_obj["reserve_pct"],
                "usable_shared_pct": round(usable_bp / 100.0, 2),
                "reasons": q_reasons,
            },
        )

    def _clear_withdrawn(_meta: Any) -> None:
        wflag = _withdrawn_flag(git_dir)
        if wflag.exists() and mid == pol.get("member_id"):
            try:
                if wflag.stat().st_mtime_ns <= adv_started_ns:
                    wflag.unlink()
            except OSError:
                pass

    tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: advertise {mid}", on_commit=_clear_withdrawn)
    return {"ok": True, "tip": tip, **meta}


def cmd_withdraw(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir = _resolve_git_dir(_resolve_repo_arg(args.team_repo))
    pol = _load_policy(git_dir)
    mid = _check_id(args.member or pol.get("member_id"), "member_id")
    ref = str(pol.get("ref") or DEFAULT_REF)
    now = _now_ts(args.now)
    # Create local kill switch before lock or network so local claims stop instantly.
    if mid == pol.get("member_id"):
        _io.atomic_write_text_durable(str(_withdrawn_flag(git_dir)), _fmt_iso(now) + "\n", mode=0o600)
    release_inflight = args.in_flight == "release"

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        prev = state["members"].get(mid) or {}
        next_epoch = int(prev.get("epoch", 0)) + 1
        member_obj = {
            "schema": TEAM_SCHEMA,
            "member_id": mid,
            "epoch": next_epoch,
            "opt_in": False,
            "status": "withdrawn",
            "authorized_paid": False,
            "updated_at": _fmt_iso(now),
            "max_tasks": int(prev.get("max_tasks", 0)),
            "max_concurrent": 0,
            "allowed_repos": [],
            "allowed_branch_prefixes": [],
            "quotas": list(prev.get("quotas") or []),
        }
        updates: Dict[str, Optional[bytes]] = {f"members/{mid}.json": _encode_json(member_obj)}
        released: List[str] = []
        kept: List[str] = []
        for tid, claim in sorted(state["claims"].items()):
            if claim.get("member_id") == mid and claim.get("state") == "active":
                if release_inflight:
                    new_c = dict(claim, state="released", released_at=_fmt_iso(now))
                    updates[f"claims/{tid}.json"] = _encode_json(new_c)
                    released.append(tid)
                else:
                    kept.append(tid)
        return (updates, {"epoch": next_epoch, "released_tasks": released, "kept_tasks": kept})

    try:
        tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: withdraw {mid}")
    except TeamError as exc:
        return {
            "ok": False,
            "member_id": mid,
            "status": "LOCAL_ONLY",
            "error": exc.code,
            "message": exc.message,
        }
    return {"ok": True, "member_id": mid, "status": "withdrawn", "tip": tip, **meta}


def _validate_task_dict(raw: Dict[str, Any], default_submitter: str, now_iso: str) -> Dict[str, Any]:
    _check_keys(raw, _TASK_KEYS, "task")
    tid = _check_id(raw.get("task_id") or raw.get("id"), "task_id")
    submitter = _check_id(raw.get("submitter") or default_submitter, "submitter")
    repo_id = _check_id(raw.get("repo"), "task.repo")
    base_ref = _check_oid_or_ref(str(raw.get("base_ref") or "HEAD"), "base_ref")
    b_pref = _check_branch_prefix(str(raw.get("branch_prefix") or "team/"))
    raw_scopes = raw.get("write_scope") or []
    if not isinstance(raw_scopes, list):
        raise TeamError("BAD_SCHEMA", f"task {tid}: write_scope must be list")
    canon_scopes = [_canonical_scope_str(str(s), repo_id) for s in raw_scopes]
    deps = raw.get("depends_on") or []
    if not isinstance(deps, list):
        raise TeamError("BAD_SCHEMA", f"task {tid}: depends_on must be list")
    clean_deps = sorted({_check_id(d, "depends_on") for d in deps})
    if tid in clean_deps:
        raise TeamError("DAG_CYCLE", f"task {tid} cannot depend on itself", 3)
    tier = str(raw.get("tier") or "T3").upper()
    if tier not in _TIERS:
        raise TeamError("BAD_TIER", f"task {tid}: invalid tier {tier}")
    size = str(raw.get("size") or "M").upper()
    if size not in _SIZE_BUDGET_PCT:
        raise TeamError("BAD_SIZE", f"task {tid}: size must be S, M, or L")
    budget_bp = _to_bp(raw.get("budget_pct", _SIZE_BUDGET_PCT[size]), "budget_pct", lo=1, hi=10000)
    prefer = _check_id(raw["prefer"], "prefer") if raw.get("prefer") else None
    brief_path = str(raw.get("brief_path") or "")
    if brief_path:
        brief_path = _check_clean_str(brief_path, "brief_path", max_len=240)
        if not _io.is_safe_rel_path(brief_path) or any(
            _io.is_sensitive_filename(seg) for seg in brief_path.split("/")
        ):
            raise TeamError("BAD_BRIEF_PATH", f"task {tid}: unsafe brief_path")
    contract = raw.get("output_contract")
    if contract is not None:
        _check_keys(contract, _CONTRACT_KEYS, f"task.{tid}.output_contract")
        _redact_json_strings(contract, f"task.{tid}.output_contract")
        if "min_bytes" in contract:
            mb = contract["min_bytes"]
            if isinstance(mb, bool) or not isinstance(mb, int) or mb < 0:
                raise TeamError("BAD_CONTRACT", f"task {tid}: min_bytes must be non-negative int")
        ef_list = contract.get("expected_files")
        if ef_list is not None:
            if not isinstance(ef_list, list):
                raise TeamError("BAD_CONTRACT", f"task {tid}: expected_files must be a list")
            for ef in ef_list:
                if (
                    not isinstance(ef, str)
                    or not _io.is_safe_rel_path(ef)
                    or any(_io.is_sensitive_filename(seg) for seg in ef.split("/"))
                ):
                    raise TeamError("BAD_CONTRACT", f"task {tid}: unsafe expected_files entry")
    max_lines = raw.get("max_diff_lines")
    if max_lines is not None and (isinstance(max_lines, bool) or not isinstance(max_lines, int) or max_lines < 1):
        raise TeamError("BAD_SCHEMA", f"task {tid}: max_diff_lines must be positive int")
    summary = _check_clean_str(str(raw.get("summary") or f"Task {tid}"), "summary", max_len=200)
    return {
        "schema": TEAM_SCHEMA,
        "task_id": tid,
        "submitter": submitter,
        "repo": repo_id,
        "base_ref": base_ref,
        "branch_prefix": b_pref,
        "write_scope": canon_scopes,
        "depends_on": clean_deps,
        "tier": tier,
        "priority": max(1, min(100, int(raw.get("priority", 50)))),
        "size": size,
        "budget_pct": budget_bp / 100.0,
        "prefer": prefer,
        "output_contract": contract,
        "max_diff_lines": max_lines,
        "brief_path": brief_path,
        "summary": summary,
        "allow_gitlinks": bool(raw.get("allow_gitlinks", False)),
        "created_at": now_iso,
    }


def cmd_submit(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir = _resolve_git_dir(_resolve_repo_arg(args.team_repo))
    pol = _load_policy(git_dir)
    submitter = _check_id(args.submitter or pol.get("member_id"), "submitter")
    ref = str(pol.get("ref") or DEFAULT_REF)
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
            if "id" in norm_item and "task_id" not in norm_item:
                norm_item["task_id"] = norm_item.pop("id")
            batch.append(_validate_task_dict(norm_item, submitter, now_iso))
    else:
        raw_single: Dict[str, Any] = {
            "task_id": args.task_id,
            "submitter": submitter,
            "repo": args.repo,
            "base_ref": args.base_ref,
            "branch_prefix": args.branch_prefix,
            "write_scope": list(args.write_scope or []),
            "depends_on": list(args.depends_on or []),
            "tier": args.tier,
            "priority": args.priority,
            "size": args.size,
            "budget_pct": args.budget_pct if args.budget_pct is not None else _SIZE_BUDGET_PCT[args.size],
            "prefer": args.prefer,
            "summary": args.summary,
            "brief_path": args.brief_path or "",
            "max_diff_lines": args.max_diff_lines,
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
            updates[f"tasks/{tid}.json"] = _encode_json(t)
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
    if not ver or not claim:
        return False
    return (
        ver.get("claim_id") == claim.get("claim_id")
        and int(ver.get("epoch", -1)) == int(claim.get("epoch", -2))
    )


def _evaluate_claim_candidate(
    state: Dict[str, Any], tid: str, mid: str, now: float, skew_sec: int, lease_sec: int,
    receipt: Optional[Dict[str, Any]], trusted_submitters: Set[str],
    *, allow_renewal: bool = True,
) -> Tuple[Optional[Dict[str, Any]], str]:
    task = state["tasks"].get(tid)
    if not task:
        return (None, "TASK_NOT_FOUND")
    if trusted_submitters and task.get("submitter") not in trusted_submitters:
        return (None, "UNTRUSTED_SUBMITTER")
    member = state["members"].get(mid)
    if not member or not member.get("opt_in") or member.get("status") != "active":
        return (None, "WITHDRAWN")
    if bool(member.get("authorized_paid")):
        return (None, "PAID_NOT_ALLOWED")
    team = state.get("team") or {}
    ttl_sec = int(team.get("heartbeat_ttl_sec") or DEFAULT_HEARTBEAT_TTL_SEC)
    upd_ts = _parse_ts(member.get("updated_at"))
    if upd_ts is None or (now - upd_ts) > ttl_sec:
        return (None, "STALE_MEMBER")
    ok_allow, allow_reason = _member_allowed_for_task(member, task)
    if not ok_allow:
        return (None, allow_reason)
    for dep in task.get("depends_on") or []:
        if not _is_dep_satisfied(dep, state):
            return (None, f"DEP_NOT_VERIFIED:{dep}")
    existing = state["claims"].get(tid)
    existing_ver = state["verdicts"].get(tid)
    cur_ver = existing_ver if _verdict_matches_claim(existing_ver, existing) else None
    if existing and existing.get("state") == "done":
        if not cur_ver or cur_ver.get("verdict") == "PASS":
            return (None, "ALREADY_COMPLETED")
    # Check active lease ownership / expiry
    next_epoch = 1
    claim_id = secrets.token_hex(16)
    is_renewal = False
    if existing:
        next_epoch = int(existing.get("epoch", 0)) + 1
        if existing.get("state") == "active":
            exp_ts = _parse_ts(existing.get("expires_at")) or 0.0
            if (
                allow_renewal
                and receipt
                and receipt.get("claim_id") == existing.get("claim_id")
                and existing.get("member_id") == mid
            ):
                is_renewal = True
                next_epoch = int(existing.get("epoch", 1))
                claim_id = str(existing["claim_id"])
            elif existing.get("member_id") == mid and not allow_renewal:
                return (None, "ALREADY_OWNED")
            elif now <= (exp_ts + skew_sec):
                return (None, "ALREADY_CLAIMED")
    # Check write_scope collisions against other active or unverified claims
    _, my_scopes = _task_repo_and_scopes(task)
    for other_id, other_c in state["claims"].items():
        if other_id == tid:
            continue
        o_state = other_c.get("state")
        o_ver_raw = state["verdicts"].get(other_id)
        o_ver = o_ver_raw if _verdict_matches_claim(o_ver_raw, other_c) else None
        active_or_pending = o_state == "active" or (o_state == "done" and not o_ver)
        if not active_or_pending:
            continue
        o_task = state["tasks"].get(other_id)
        if not o_task:
            continue
        _, o_scopes = _task_repo_and_scopes(o_task)
        hit = _any_scope_collision(my_scopes, o_scopes)
        if hit:
            return (None, f"SCOPE_COLLISION:{other_id}:{hit}")
    # Check task caps and quota budget
    active_cnt, total_cnt = _member_task_counts(state["claims"], mid)
    if not is_renewal:
        if active_cnt >= int(member.get("max_concurrent", DEFAULT_MAX_CONCURRENT)):
            return (None, "CONCURRENCY_CAP")
        if total_cnt >= int(member.get("max_tasks", DEFAULT_MAX_TASKS)):
            return (None, "TASK_CAP")
    out_bp = _member_outstanding_bp(state["claims"], mid)
    if is_renewal and existing:
        out_bp = max(0, out_bp - int(existing.get("reserved_bp", 0)))
    budget_bp = _to_bp(task.get("budget_pct", DEFAULT_TASK_BUDGET_PCT), "budget_pct", lo=1, hi=10000)
    quotas = member.get("quotas") or []
    if not quotas:
        return (None, "NO_QUOTA_OFFER")
    task_tier = str(task.get("tier") or "T3").upper()
    max_usable = 0
    saw_tier_ok = False
    for q in quotas:
        if not isinstance(q, dict):
            continue
        if task_tier in ("T1", "T2") and q.get("model_tier") == "lean":
            continue
        saw_tier_ok = True
        reset_ts = _parse_ts(q.get("reset_at"))
        exp_ts = _parse_ts(q.get("expires_at"))
        if (reset_ts is not None and reset_ts <= now) or exp_ts is None or exp_ts <= now:
            continue
        _, _, _, u_bp, q_reasons = _compute_quota_bp(q, outstanding_bp=out_bp)
        if not any(r in ("paid_not_allowed", "at_or_below_reserve") for r in q_reasons):
            max_usable = max(max_usable, u_bp)
    if not saw_tier_ok:
        return (None, "TIER_MISMATCH")
    if budget_bp > max_usable:
        return (None, "INSUFFICIENT_QUOTA")
    b_pref = str(task.get("branch_prefix") or "team/")
    branch = _check_branch_name(f"{b_pref}{tid}-e{next_epoch}")
    claim_obj = {
        "schema": TEAM_SCHEMA,
        "task_id": tid,
        "claim_id": claim_id,
        "epoch": next_epoch,
        "member_id": mid,
        "member_epoch": int(member.get("epoch", 1)),
        "state": "active",
        "claimed_at": _fmt_iso(now),
        "expires_at": _fmt_iso(now + lease_sec),
        "branch": branch,
        "reserved_bp": budget_bp,
    }
    return (claim_obj, "renewed" if is_renewal else "claimed")


def cmd_claim(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir = _resolve_git_dir(_resolve_repo_arg(args.team_repo))
    pol = _load_policy(git_dir)
    mid = _check_id(args.member or pol.get("member_id"), "member_id")
    ref = str(pol.get("ref") or DEFAULT_REF)
    if _withdrawn_flag(git_dir).is_file() and mid == pol.get("member_id"):
        raise TeamError("WITHDRAWN", "local kill switch active; run advertise --opt-in first", 3)
    now = _now_ts(args.now)
    lease_sec = max(60, min(MAX_LEASE_SEC, int(args.lease_sec)))
    trusted = set(pol.get("trusted_submitters") or [])
    if args.next:
        target_tid: Optional[str] = None
    else:
        target_tid = _check_id(args.task_id, "task_id")

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        team = state.get("team") or {}
        skew_sec = int(team.get("clock_skew_sec", DEFAULT_CLOCK_SKEW_SEC))
        if target_tid is not None:
            rec = _read_receipt(git_dir, target_tid)
            claim_obj, status = _evaluate_claim_candidate(
                state, target_tid, mid, now, skew_sec, lease_sec, rec, trusted, allow_renewal=True
            )
            if claim_obj is None:
                raise TeamError(status, f"cannot claim {target_tid}: {status}", 3)
            return ({f"claims/{target_tid}.json": _encode_json(claim_obj)}, {"status": status, "claim": claim_obj})
        cands = sorted(
            state["tasks"].values(),
            key=lambda t: (-int(t.get("priority", 50)), str(t.get("task_id"))),
        )
        last_reason = "NO_ELIGIBLE_TASK"
        for t in cands:
            tid = str(t["task_id"])
            rec = _read_receipt(git_dir, tid)
            claim_obj, status = _evaluate_claim_candidate(
                state, tid, mid, now, skew_sec, lease_sec, rec, trusted, allow_renewal=False
            )
            if claim_obj is not None:
                return ({f"claims/{tid}.json": _encode_json(claim_obj)}, {"status": status, "claim": claim_obj})
            last_reason = status
        raise TeamError("NO_ELIGIBLE_TASK", f"no claimable task ({last_reason})", 3)

    def _save_committed_receipt(meta: Dict[str, Any]) -> None:
        c = meta["claim"]
        _write_receipt(git_dir, str(c["task_id"]), c)

    tip, meta = _transact(
        git_dir, ref, _mutate, f"swarm-team: claim {target_tid or 'next'}", on_commit=_save_committed_receipt
    )
    return {"ok": True, "tip": tip, **meta}


def cmd_release(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir = _resolve_git_dir(_resolve_repo_arg(args.team_repo))
    pol = _load_policy(git_dir)
    mid = _check_id(args.member or pol.get("member_id"), "member_id")
    tid = _check_id(args.task_id, "task_id")
    ref = str(pol.get("ref") or DEFAULT_REF)
    now_iso = _fmt_iso(_now_ts(args.now))
    rec = _read_receipt(git_dir, tid)
    claim_id = args.claim_id or (rec or {}).get("claim_id")

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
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
        return ({f"claims/{tid}.json": _encode_json(new_c)}, {"released": tid, "epoch": new_c["epoch"]})

    tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: release {tid}")
    return {"ok": True, "tip": tip, **meta}


def _strip_repo_scopes(task: Dict[str, Any]) -> List[str]:
    repo_id, scopes = _task_repo_and_scopes(task)
    out: List[str] = []
    for s_repo, s_path in scopes:
        if s_repo == repo_id:
            out.append(s_path if s_path else ".")
    return out


def _run_verify_scope_scrubbed(
    wt_path: str, allowed_scopes: Sequence[str], *, base_ref: str, max_diff_lines: Optional[int]
) -> Dict[str, Any]:
    saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("GIT_")}
    try:
        return _ops.run_verify_scope(wt_path, allowed_scopes, base_ref=base_ref, max_diff_lines=max_diff_lines)
    finally:
        os.environ.update(saved)


def _verify_commit_in_repo(
    repo_dir: pathlib.Path, task: Dict[str, Any], commit_oid: str, *, allow_gitlinks: bool = False
) -> Tuple[str, bool, List[str], str]:
    """Verify ancestor, symlink/gitlink ban, run_verify_scope, and output_contract."""
    if not _HEX_RE.match(commit_oid):
        return ("BLOCK", False, [], "invalid_commit_oid")
    try:
        base_ref = _check_oid_or_ref(str(task.get("base_ref") or "HEAD"), "base_ref")
    except TeamError:
        return ("BLOCK", False, [], "invalid_base_ref")
    base_proc = _git(None, ["rev-parse", "--verify", f"{base_ref}^{{commit}}"], work_tree=repo_dir, check=False)
    if base_proc.returncode != 0:
        return ("BLOCK", False, [], "base_ref_not_found")
    base_oid = base_proc.stdout.decode("ascii").strip()
    anc_proc = _git(None, ["merge-base", "--is-ancestor", base_oid, commit_oid], work_tree=repo_dir, check=False)
    if anc_proc.returncode != 0:
        return ("BLOCK", False, [], "commit_not_descendant_of_base")
    raw_diff = _git(
        None,
        ["diff", "--raw", "-z", "--no-renames", base_oid, commit_oid, "--"],
        work_tree=repo_dir,
        check=False,
    )
    if raw_diff.returncode != 0:
        return ("BLOCK", False, [], "git_diff_failed")
    parts = [p for p in raw_diff.stdout.split(b"\x00") if p]
    changed: List[str] = []
    idx = 0
    while idx + 1 < len(parts):
        meta = parts[idx].decode("ascii", errors="replace").split()
        rel = parts[idx + 1].decode("utf-8", errors="replace")
        idx += 2
        if len(meta) >= 5:
            new_mode = meta[1]
            if new_mode == "120000":
                return ("BLOCK", False, [rel], "symlink_rejected")
            if new_mode == "160000" and not allow_gitlinks:
                return ("BLOCK", False, [rel], "gitlink_rejected")
        if any(_io.is_sensitive_filename(seg) for seg in rel.replace("\\", "/").split("/") if seg):
            return ("BLOCK", False, [rel], "sensitive_path_rejected")
        changed.append(rel)
    with tempfile.TemporaryDirectory(prefix="swarm-team-wt-") as wt_tmp:
        wt_path = pathlib.Path(wt_tmp) / "wt"
        try:
            add_p = _git(
                None,
                ["worktree", "add", "--detach", "--", str(wt_path), commit_oid],
                work_tree=repo_dir,
                check=False,
            )
            if add_p.returncode != 0:
                return ("BLOCK", False, sorted(changed), "worktree_add_failed")
            stripped = _strip_repo_scopes(task)
            eff_scopes = list(changed) if stripped == ["."] else stripped
            vs = _run_verify_scope_scrubbed(
                str(wt_path),
                eff_scopes,
                base_ref=base_oid,
                max_diff_lines=task.get("max_diff_lines"),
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
            return (verdict, contract_ok, sorted(changed), reason)
        finally:
            _git(None, ["worktree", "remove", "--force", "--", str(wt_path)], work_tree=repo_dir, check=False)
            _git(None, ["worktree", "prune"], work_tree=repo_dir, check=False)


def cmd_complete(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir = _resolve_git_dir(_resolve_repo_arg(args.team_repo))
    pol = _load_policy(git_dir)
    mid = _check_id(args.member or pol.get("member_id"), "member_id")
    tid = _check_id(args.task_id, "task_id")
    ref = str(pol.get("ref") or DEFAULT_REF)
    now_iso = _fmt_iso(_now_ts(args.now))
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
    used_bp = _to_bp(args.used_pct, "used_pct")
    summary = _check_clean_str(args.summary or f"Completed {tid}", "summary", max_len=240)
    status = args.status

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        claim = state["claims"].get(tid)
        task = state["tasks"].get(tid)
        if not task or not claim:
            raise TeamError("TASK_OR_CLAIM_MISSING", f"missing task or claim for {tid}", 3)
        prev_res = state["results"].get(tid)
        if (
            prev_res
            and prev_res.get("claim_id") == claim_id
            and int(prev_res.get("epoch", -1)) == int(epoch)
            and prev_res.get("commit_oid") == commit_oid
            and prev_res.get("member_id") == mid
            and claim.get("claim_id") == claim_id
        ):
            return ({}, {"result": prev_res, "idempotent": True})
        if (
            claim.get("state") != "active"
            or claim.get("member_id") != mid
            or claim.get("claim_id") != claim_id
            or int(claim.get("epoch", -1)) != int(epoch)
        ):
            raise TeamError("LEASE_LOST", f"fencing mismatch for {tid} (epoch/claim_id/state)", 3)
        scope_verdict = "UNVERIFIED"
        contract_ok = False
        changed_files: List[str] = []
        if args.repo_dir:
            s_v, c_ok, ch_files, reason = _verify_commit_in_repo(
                pathlib.Path(args.repo_dir).expanduser().resolve(),
                task,
                commit_oid,
                allow_gitlinks=bool(task.get("allow_gitlinks", False)),
            )
            scope_verdict = s_v
            contract_ok = c_ok
            changed_files = [_io.cjk_boundary_redact(p)[:200] for p in ch_files]
            if status == "completed" and s_v == "BLOCK":
                raise TeamError("VERIFY_BLOCKED", f"local completion check blocked: {reason}", 3)
        if status == "completed":
            new_claim = dict(claim, state="done", completed_at=now_iso, used_pct=used_bp / 100.0)
        else:
            # Release claim on failed/blocked so the task can be retried and stops locking scope.
            new_claim = dict(claim, state="released", released_at=now_iso, used_pct=used_bp / 100.0)
        res_obj = {
            "schema": TEAM_SCHEMA,
            "task_id": tid,
            "claim_id": claim_id,
            "epoch": int(epoch),
            "member_id": mid,
            "branch": str(claim["branch"]),
            "commit_oid": commit_oid,
            "status": status,
            "completed_at": now_iso,
            "used_pct": used_bp / 100.0,
            "scope_verdict": scope_verdict,
            "contract_ok": contract_ok,
            "changed_files": changed_files,
            "summary": summary,
        }
        updates: Dict[str, Optional[bytes]] = {
            f"claims/{tid}.json": _encode_json(new_claim),
            f"results/{tid}.json": _encode_json(res_obj),
        }
        member = state["members"].get(mid)
        if member and used_bp > 0 and member.get("quotas"):
            new_m = dict(member)
            new_qs = [dict(q) for q in member["quotas"] if isinstance(q, dict)]
            if new_qs:
                cur_bp = _to_bp(new_qs[0].get("contributed_pct", 0.0), "contributed_pct")
                rem_bp = _to_bp(new_qs[0].get("remaining_pct", 0.0), "remaining_pct")
                new_qs[0]["contributed_pct"] = min(10000, cur_bp + used_bp) / 100.0
                new_qs[0]["remaining_pct"] = max(0, rem_bp - used_bp) / 100.0
                new_m["quotas"] = new_qs
                updates[f"members/{mid}.json"] = _encode_json(new_m)
        return (updates, {"result": res_obj})

    tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: complete {tid}")
    return {"ok": True, "tip": tip, **meta}


def cmd_verify(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir = _resolve_git_dir(_resolve_repo_arg(args.team_repo))
    pol = _load_policy(git_dir)
    verifier = _check_id(args.verifier or pol.get("member_id"), "verifier")
    tid = _check_id(args.task_id, "task_id")
    ref = str(pol.get("ref") or DEFAULT_REF)
    repo_dir = pathlib.Path(args.repo_dir).expanduser().resolve()
    now_iso = _fmt_iso(_now_ts(args.now))

    def _mutate(state: Dict[str, Any]) -> Tuple[Dict[str, Optional[bytes]], Dict[str, Any]]:
        task = state["tasks"].get(tid)
        res = state["results"].get(tid)
        claim = state["claims"].get(tid)
        if not task or not res or not claim:
            raise TeamError("MISSING_RESULT", f"missing task, claim, or result for {tid}", 3)
        if (
            res.get("claim_id") != claim.get("claim_id")
            or int(res.get("epoch", -1)) != int(claim.get("epoch", -2))
        ):
            raise TeamError("FENCED", "result does not match current claim epoch", 3)
        if res.get("status") != "completed":
            verdict, contract_ok, changed_files, reason = ("BLOCK", False, [], "result_not_completed")
        else:
            verdict, contract_ok, changed_files, reason = _verify_commit_in_repo(
                repo_dir,
                task,
                str(res.get("commit_oid") or ""),
                allow_gitlinks=bool(task.get("allow_gitlinks", False)),
            )
        safe_reason = _io.cjk_boundary_redact(str(reason))[:160]
        safe_changed = [_io.cjk_boundary_redact(str(p))[:200] for p in changed_files]
        ver_obj = {
            "schema": TEAM_SCHEMA,
            "task_id": tid,
            "claim_id": str(res["claim_id"]),
            "epoch": int(res["epoch"]),
            "commit_oid": str(res["commit_oid"]),
            "verifier": verifier,
            "verdict": verdict,
            "contract_ok": contract_ok,
            "changed_files": safe_changed,
            "verified_at": now_iso,
            "reason": safe_reason,
        }
        return ({f"verdicts/{tid}.json": _encode_json(ver_obj)}, {"verdict": ver_obj})

    tip, meta = _transact(git_dir, ref, _mutate, f"swarm-team: verify {tid}")
    return {"ok": meta["verdict"]["verdict"] == "PASS", "tip": tip, **meta}


def cmd_status(args: argparse.Namespace) -> Dict[str, Any]:
    git_dir = _resolve_git_dir(_resolve_repo_arg(args.team_repo))
    pol = _load_policy(git_dir)
    ref = str(pol.get("ref") or DEFAULT_REF)
    tip = _fetch_tip(git_dir, ref) if args.sync else _local_tip(git_dir, ref)
    state = _load_state(git_dir, tip)
    qstat = _build_quota_status(
        str(args.team_repo or os.environ.get(TEAM_REPO_ENV, "")),
        sync=False,
        now_iso=args.now,
        preloaded_state=state,
    )
    return {
        "ok": True,
        "schema_version": "swarm-it.team-status.v1",
        "tip": tip,
        "team": state["team"],
        "local_withdrawn": _withdrawn_flag(git_dir).is_file(),
        "members": qstat["machines"],
        "tasks": sorted(state["tasks"].values(), key=lambda t: str(t.get("task_id"))),
        "claims": sorted(state["claims"].values(), key=lambda c: str(c.get("task_id"))),
        "results": sorted(state["results"].values(), key=lambda r: str(r.get("task_id"))),
        "verdicts": sorted(state["verdicts"].values(), key=lambda v: str(v.get("task_id"))),
        "ignored_entries": state["ignored"],
    }


def _render_status_md(data: Dict[str, Any]) -> str:
    lines = [
        "# Swarm-It Team Status",
        "",
        f"- Tip: `{data.get('tip') or 'empty'}` | Local withdrawn: **`{data['local_withdrawn']}`**",
        "",
        "## Members",
        "| Member | Online | Blocked | Reason | Shared Rem | Repos |",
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
        vt = v["verdict"] if v else "-"
        lines.append(f"- `{tid}` [{t['repo']}] tier=`{t['tier']}` state=`{st}` verdict=`{vt}`")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="swarm_it_team.py", description="Git-based opt-in team federation for swarm-it.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize or join a Git team coordination repo.")
    p_init.add_argument("--team-repo", required=True)
    p_init.add_argument("--member", required=True)
    p_init.add_argument("--team-id", default="default-team")
    p_init.add_argument("--ref", default="main")
    p_init.add_argument("--remote", default=None)
    p_init.add_argument("--repo-map", action="append", default=[])
    p_init.add_argument("--trusted-submitter", action="append", default=[])

    p_adv = sub.add_parser("advertise", help="Opt in and publish expiring shared quota offer.")
    p_adv.add_argument("--team-repo", default=None)
    p_adv.add_argument("--member", default=None)
    p_adv.add_argument("--opt-in", action="store_true")
    p_adv.add_argument("--authorized-paid", action="store_true")
    p_adv.add_argument("--provider", default="codex")
    p_adv.add_argument("--model-tier", default="flagship", choices=sorted(_MODEL_TIERS))
    p_adv.add_argument("--remaining-pct", type=float, required=True)
    p_adv.add_argument("--reserve-pct", type=float, default=RESERVE_FLOOR_PCT)
    p_adv.add_argument("--max-contribution-pct", type=float, required=True)
    p_adv.add_argument("--contributed-pct", type=float, default=None)
    p_adv.add_argument("--max-tasks", type=int, default=DEFAULT_MAX_TASKS)
    p_adv.add_argument("--max-concurrent", type=int, default=DEFAULT_MAX_CONCURRENT)
    p_adv.add_argument("--allowed-repo", action="append", required=True)
    p_adv.add_argument("--allowed-branch-prefix", action="append", required=True)
    p_adv.add_argument("--reset-at", default=None)
    p_adv.add_argument("--ttl-min", type=int, default=360)
    p_adv.add_argument("--now", default=None)

    p_wd = sub.add_parser("withdraw", help="Immediately revoke shared availability.")
    p_wd.add_argument("--team-repo", default=None)
    p_wd.add_argument("--member", default=None)
    p_wd.add_argument("--in-flight", choices=("keep", "release"), default="keep")
    p_wd.add_argument("--now", default=None)

    p_q = sub.add_parser("quota", help="SWARM_IT_REMOTE_CLI quota adapter.")
    p_q.add_argument("action", choices=("status",))
    p_q.add_argument("--team-repo", default=None)
    p_q.add_argument("--sync", action="store_true")
    p_q.add_argument("--now", default=None)

    p_sub = sub.add_parser("submit", help="Submit immutable task(s) with DAG and scope checks.")
    p_sub.add_argument("--team-repo", default=None)
    p_sub.add_argument("--submitter", default=None)
    p_sub.add_argument("--tasks", default=None)
    p_sub.add_argument("--task-id", default=None)
    p_sub.add_argument("--repo", default=None)
    p_sub.add_argument("--base-ref", default="HEAD")
    p_sub.add_argument("--branch-prefix", default="team/")
    p_sub.add_argument("--write-scope", action="append", default=[])
    p_sub.add_argument("--depends-on", action="append", default=[])
    p_sub.add_argument("--tier", default="T3")
    p_sub.add_argument("--priority", type=int, default=50)
    p_sub.add_argument("--size", default="M", choices=("S", "M", "L"))
    p_sub.add_argument("--budget-pct", type=float, default=None)
    p_sub.add_argument("--prefer", default=None)
    p_sub.add_argument("--brief-path", default=None)
    p_sub.add_argument("--max-diff-lines", type=int, default=None)
    p_sub.add_argument("--summary", default=None)
    p_sub.add_argument("--now", default=None)

    p_cl = sub.add_parser("claim", help="CAS-claim a task or renew an existing lease.")
    p_cl.add_argument("--team-repo", default=None)
    p_cl.add_argument("--member", default=None)
    grp = p_cl.add_mutually_exclusive_group(required=True)
    grp.add_argument("--task-id", default=None)
    grp.add_argument("--next", action="store_true")
    p_cl.add_argument("--lease-sec", type=int, default=DEFAULT_LEASE_SEC)
    p_cl.add_argument("--now", default=None)

    p_rel = sub.add_parser("release", help="Release an active claim owned by this member.")
    p_rel.add_argument("--team-repo", default=None)
    p_rel.add_argument("--member", default=None)
    p_rel.add_argument("--task-id", required=True)
    p_rel.add_argument("--claim-id", default=None)
    p_rel.add_argument("--now", default=None)

    p_cmp = sub.add_parser("complete", help="Submit fenced completion result and settle quota.")
    p_cmp.add_argument("--team-repo", default=None)
    p_cmp.add_argument("--member", default=None)
    p_cmp.add_argument("--task-id", required=True)
    p_cmp.add_argument("--claim-id", default=None)
    p_cmp.add_argument("--epoch", type=int, default=None)
    p_cmp.add_argument("--commit", required=True)
    p_cmp.add_argument("--used-pct", type=float, default=0.0)
    p_cmp.add_argument("--status", choices=("completed", "failed", "blocked"), default="completed")
    p_cmp.add_argument("--repo-dir", default=None)
    p_cmp.add_argument("--summary", default=None)
    p_cmp.add_argument("--now", default=None)

    p_ver = sub.add_parser("verify", help="Independently verify result commit in detached worktree.")
    p_ver.add_argument("--team-repo", default=None)
    p_ver.add_argument("--verifier", default=None)
    p_ver.add_argument("--task-id", required=True)
    p_ver.add_argument("--repo-dir", required=True)
    p_ver.add_argument("--now", default=None)

    p_st = sub.add_parser("status", help="Show team coordination state.")
    p_st.add_argument("--team-repo", default=None)
    p_st.add_argument("--sync", action="store_true")
    p_st.add_argument("--format", dest="fmt", choices=("json", "md"), default="json")
    p_st.add_argument("--now", default=None)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "quota":
            out = _build_quota_status(args.team_repo, sync=args.sync, now_iso=args.now)
            print(json.dumps(out, indent=2))
            return 0
        handlers = {
            "init": cmd_init,
            "advertise": cmd_advertise,
            "withdraw": cmd_withdraw,
            "submit": cmd_submit,
            "claim": cmd_claim,
            "release": cmd_release,
            "complete": cmd_complete,
            "verify": cmd_verify,
            "status": cmd_status,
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
        msg = _io.cjk_boundary_redact(str(exc)[:240])
        print(json.dumps({"ok": False, "error": "RUNTIME_ERROR", "message": msg}), file=sys.stderr)
        return 4 if isinstance(exc, (TimeoutError, OSError)) else 2


if __name__ == "__main__":
    raise SystemExit(main())
