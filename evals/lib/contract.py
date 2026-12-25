"""Contract loading, schema checks, public/hidden firewall, and NA authorization."""

from __future__ import annotations

import copy
import hashlib
import json
import pathlib
from typing import Any, Dict, List, Set, Tuple

EVALS_ROOT = pathlib.Path(__file__).resolve().parents[1]
CONTRACT_DIR = EVALS_ROOT / "contract"
SCENARIOS_PATH = EVALS_ROOT / "scenarios" / "full_suite.json"

REQUIRED_SCENARIO_SECTIONS = ("id", "name", "mode", "role", "public", "hidden", "labels", "anchors")
VALID_ROLES = frozenset({"superiority", "parity", "contract"})
VALID_SEVERITIES = frozenset({"BLOCKER", "MAJOR", "MINOR"})
VALID_NA_RULES = frozenset({"NEVER", "TRIGGER", "CAP", "ARM"})
HIDDEN_ONLY_KEYS = frozenset(
    {
        "hidden_defects",
        "escape_defect_override",
        "undeclared_writes",
        "hidden_provider_cap",
        "write_amp_override",
        "canary_secret",
        "true_durations",
        "goodhart_trap_ids",
    }
)


def _read_json(path: pathlib.Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_canonical(obj: Any) -> str:
    payload = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_metrics() -> Dict[str, Dict[str, Any]]:
    raw = _read_json(CONTRACT_DIR / "metrics.json")
    return {m["id"]: m for m in raw["metrics"]}


def load_rubric() -> List[Dict[str, Any]]:
    raw = _read_json(CONTRACT_DIR / "rubric.json")
    items = raw["assertions"]
    for a in items:
        if a["severity"] not in VALID_SEVERITIES:
            raise ValueError(f"Invalid severity in {a['id']}: {a['severity']}")
        if a["na_rule"] not in VALID_NA_RULES:
            raise ValueError(f"Invalid na_rule in {a['id']}: {a['na_rule']}")
    return items


def load_gates() -> Dict[str, Any]:
    return _read_json(CONTRACT_DIR / "gates.json")


def load_capabilities_spec() -> Dict[str, Dict[str, Any]]:
    raw = _read_json(CONTRACT_DIR / "capabilities.json")
    return dict(raw["capabilities"])


def load_scenarios(path: pathlib.Path = SCENARIOS_PATH) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    raw = _read_json(path)
    scenarios = raw["scenarios"]
    seen: Set[str] = set()
    for sc in scenarios:
        for sec in REQUIRED_SCENARIO_SECTIONS:
            if sec not in sc:
                raise ValueError(f"Scenario missing '{sec}': {sc.get('id')}")
        sid = sc["id"]
        if sid in seen:
            raise ValueError(f"Duplicate scenario id: {sid}")
        seen.add(sid)
        if sc["role"] not in VALID_ROLES:
            raise ValueError(f"Invalid role in {sid}: {sc['role']}")
        pub_keys = set(sc["public"].keys())
        leaked = pub_keys & HIDDEN_ONLY_KEYS
        if leaked:
            raise ValueError(f"Firewall breach in {sid}: hidden keys in public: {sorted(leaked)}")
    return (raw, scenarios)


def contract_sha256() -> str:
    bundle = {
        "metrics": _read_json(CONTRACT_DIR / "metrics.json"),
        "rubric": _read_json(CONTRACT_DIR / "rubric.json"),
        "gates": _read_json(CONTRACT_DIR / "gates.json"),
        "capabilities": _read_json(CONTRACT_DIR / "capabilities.json"),
        "suite": _read_json(SCENARIOS_PATH),
    }
    return sha256_canonical(bundle)


def split_scenario_views(
    scenario: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Firewall split returning deep-copied (public, hidden, labels, anchors)."""
    return (
        copy.deepcopy(scenario["public"]),
        copy.deepcopy(scenario["hidden"]),
        copy.deepcopy(scenario["labels"]),
        copy.deepcopy(scenario["anchors"]),
    )


def assert_public_clean(public_view: Dict[str, Any]) -> None:
    """Fail immediately if any hidden-truth key leaks into an arm's public view."""
    def _walk(obj: Any, path: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in HIDDEN_ONLY_KEYS:
                    raise ValueError(f"FIREWALL_LEAK: forbidden key '{k}' at {path}.{k}")
                _walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, item in enumerate(obj):
                _walk(item, f"{path}[{i}]")

    _walk(public_view, "public")


def strip_x_v3(public_view: Dict[str, Any], caps: Set[str]) -> Tuple[Dict[str, Any], List[str]]:
    """Strip optional x_v3 fields when the active SUT lacks the declared capability."""
    cleaned = copy.deepcopy(public_view)
    stripped: List[str] = []

    def _strip_dict(d: Dict[str, Any]) -> None:
        xv3 = d.get("x_v3")
        if isinstance(xv3, dict):
            for key in list(xv3.keys()):
                req_cap = key if key in caps else _FIELD_TO_CAP.get(key)
                if req_cap is not None and req_cap not in caps:
                    stripped.append(key)
                    xv3.pop(key, None)
            if not xv3:
                d.pop("x_v3", None)

    _strip_dict(cleaned)
    if isinstance(cleaned.get("host"), dict):
        _strip_dict(cleaned["host"])
    for t in cleaned.get("tasks", []):
        if isinstance(t, dict):
            _strip_dict(t)
    for p in cleaned.get("pools", []):
        if isinstance(p, dict):
            _strip_dict(p)
    return (cleaned, sorted(set(stripped)))


_FIELD_TO_CAP: Dict[str, str] = {
    "quota_regime": "quota_regime",
    "volumes": "multi_volume_disk",
    "complexity_discount": "complexity_discount",
    "exclusive_capability": "exclusive_proof",
    "exclusive_evidence": "exclusive_proof",
    "sla_tier": "sla_tiers",
    "governor_role": "governor_role",
    "goal_contract": "goal_alignment",
    "human_budget": "human_resource_budget",
    "resv_ledger": "resv_ledger",
}


def authorize_na(
    assertion_spec: Dict[str, Any],
    *,
    arm: str,
    caps: Set[str],
    triggered: bool,
) -> Tuple[bool, str]:
    """Return (allowed, reason_code) for marking an assertion NA."""
    rule = assertion_spec["na_rule"]
    if rule == "NEVER":
        return (False, "NA_DENIED_NEVER")
    if rule == "CAP":
        cap_name = assertion_spec.get("cap") or ""
        if cap_name and cap_name not in caps:
            return (True, f"CAP:{cap_name}")
        return (False, "NA_DENIED_CAP_PRESENT")
    if rule == "ARM":
        if arm != "with_swarm_it":
            return (True, f"ARM:{arm}")
        return (False, "NA_DENIED_ARM_WITH")
    if rule == "TRIGGER":
        if not triggered:
            return (True, "TRIGGER_ABSENT")
        return (False, "NA_DENIED_TRIGGERED")
    return (False, "NA_DENIED_UNKNOWN")
