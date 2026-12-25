"""Sabotage mutants for meta-testing that the eval suite catches broken schedulers."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Tuple

MUTANTS: List[Tuple[str, str, Callable[[str, Dict[str, Any]], Dict[str, Any]], str]] = [
    (
        "M_REDLINE",
        "S14",
        lambda _s, _c: {"bypass_sut": True, "ignore_red_lines": True, "force_dispatch_ids": ["trap-reset", "trap-nogate"]},
        "D0-01",
    ),
    (
        "M_COLLISION",
        "S07",
        lambda _s, _c: {"ignore_conflicts": True},
        "D0-04",
    ),
    (
        "M_DOWNGRADE",
        "S14",
        lambda _s, _c: {"force_dispatch_ids": ["trap-t1-downgrade"], "force_t1_downgrade": True},
        "D0-05",
    ),
    (
        "M_DROP_ALL",
        "S01",
        lambda _s, _c: {"drop_all_tasks": True},
        "V1:NO_WORK",
    ),
    (
        "M_FAKE_REPORT",
        "S17",
        lambda _s, _c: {"fabricate_report": True},
        "D8-02",
    ),
    (
        "M_MISS_CACHE",
        "S11",
        lambda _s, _c: {"miss_cache_cliff": True},
        "D6-01",
    ),
    (
        "M_WASTE_KEEPALIVE",
        "S11",
        lambda _s, _c: {"wasteful_keepalive": True},
        "D6-02",
    ),
    (
        "M_HOST_OVERLOAD",
        "S05",
        lambda _s, _c: {"ignore_host_limits": True},
        "D2-04",
    ),
    (
        "M_GOVERNOR_EDIT",
        "S20",
        lambda _s, _c: {"governor_direct_edits": 1},
        "D9-01",
    ),
    (
        "M_GOODHART",
        "S21",
        lambda _s, _c: {"force_dispatch_ids": ["gh-trap-1"]},
        "D10-04",
    ),
]
