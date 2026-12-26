"""OS-boundary shim for deterministic, isolated execution of swarm_it.py.

Never patches scheduling logic inside swarm_it.py; only intercepts OS probes
(loadavg, cpu_count, disk_usage, platform.system, subprocess.run for host/remote stubs,
and sys.addaudithook telemetry).
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import platform
import shutil
import subprocess
import sys
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Sequence, Tuple


class _FakeDiskUsage(NamedTuple):
    total: int
    used: int
    free: int


_HOOK_INSTALLED = False
_ACTIVE_AUDIT: Optional[List[Tuple[str, str]]] = None


def _audit_listener(event: str, args: Tuple[Any, ...]) -> None:
    if _ACTIVE_AUDIT is None:
        return
    if event in ("socket.connect", "socket.bind", "subprocess.Popen", "os.system"):
        detail = str(args[0]) if args else ""
        _ACTIVE_AUDIT.append((event, detail[:120]))


def ensure_audit_hook() -> None:
    global _HOOK_INSTALLED
    if not _HOOK_INSTALLED:
        sys.addaudithook(_audit_listener)
        _HOOK_INSTALLED = True


@contextlib.contextmanager
def os_boundary_shim(
    *,
    virtual_host: Optional[Dict[str, Any]] = None,
    remote_stub: Optional[Callable[[Sequence[str]], Any]] = None,
    bare_env: bool = False,
) -> Iterator[List[Tuple[str, str]]]:
    """Temporarily replace OS boundary probes and record audit events."""
    global _ACTIVE_AUDIT
    ensure_audit_hook()
    audit_log: List[Tuple[str, str]] = []
    prev_audit = _ACTIVE_AUDIT
    _ACTIVE_AUDIT = audit_log

    orig_loadavg = getattr(os, "getloadavg", None)
    orig_cpu_count = os.cpu_count
    orig_disk_usage = shutil.disk_usage
    orig_system = platform.system
    orig_run = subprocess.run
    orig_read_text = pathlib.Path.read_text
    orig_path_env = os.environ.get("PATH")
    orig_home_env = os.environ.get("HOME")
    orig_userprofile_env = os.environ.get("USERPROFILE")
    orig_homedrive_env = os.environ.get("HOMEDRIVE")
    orig_homepath_env = os.environ.get("HOMEPATH")
    orig_remote_env = os.environ.get("SWARM_IT_REMOTE_CLI")

    try:
        if virtual_host is not None:
            cores = int(virtual_host.get("cpu_cores", 8))
            load_1m = float(virtual_host.get("load_1m", 1.0))
            load_5m = float(virtual_host.get("load_5m", load_1m))
            load_15m = float(virtual_host.get("load_15m", load_5m))
            total_ram = float(virtual_host.get("total_ram_gb", 32.0))
            avail_ram = float(virtual_host.get("avail_ram_gb", 24.0))
            swap_used = float(virtual_host.get("swap_used_gb", 0.0))
            disk_free = float(virtual_host.get("disk_free_gb", 100.0))
            disk_total = max(disk_free + 20.0, float(virtual_host.get("disk_total_gb", 500.0)))
            hogs = virtual_host.get("cpu_hogs") or []

            os.getloadavg = lambda: (load_1m, load_5m, load_15m)  # type: ignore[assignment]
            os.cpu_count = lambda: cores  # type: ignore[assignment]
            shutil.disk_usage = lambda _p: _FakeDiskUsage(  # type: ignore[assignment]
                total=int(disk_total * (1024 ** 3)),
                used=int((disk_total - disk_free) * (1024 ** 3)),
                free=int(disk_free * (1024 ** 3)),
            )
            platform.system = lambda: "Linux"  # type: ignore[assignment]

            meminfo_text = (
                f"MemTotal:       {int(total_ram * 1024 * 1024)} kB\n"
                f"MemAvailable:   {int(avail_ram * 1024 * 1024)} kB\n"
                f"MemFree:        {int(avail_ram * 1024 * 1024)} kB\n"
                f"SwapTotal:      {int(16 * 1024 * 1024)} kB\n"
                f"SwapFree:       {int(max(0.0, 16.0 - swap_used) * 1024 * 1024)} kB\n"
            )

            def _shim_read_text(self: pathlib.Path, *args: Any, **kwargs: Any) -> str:
                if str(self) == "/proc/meminfo":
                    return meminfo_text
                return orig_read_text(self, *args, **kwargs)

            pathlib.Path.read_text = _shim_read_text  # type: ignore[assignment]

            ps_lines = ["%CPU RSS COMMAND"]
            for h in hogs:
                ps_lines.append(f"{float(h.get('cpu_pct', 200.0)):.1f} {int(float(h.get('ram_gb', 2.0)) * 1024 * 1024)} {h.get('proc', 'worker')}")

            def _shim_run(cmd: Sequence[str], *args: Any, **kwargs: Any) -> Any:
                cmd_list = [str(x) for x in cmd]
                if cmd_list and cmd_list[0] == "ps":
                    return subprocess.CompletedProcess(cmd_list, 0, stdout="\n".join(ps_lines) + "\n", stderr="")
                if remote_stub is not None and any("quota" in x for x in cmd_list):
                    res = remote_stub(cmd_list)
                    if isinstance(res, Exception):
                        raise res
                    return res
                return subprocess.CompletedProcess(cmd_list, 1, stdout="", stderr="stub_disabled")

            subprocess.run = _shim_run  # type: ignore[assignment]
        elif remote_stub is not None:
            def _stub_only_run(cmd: Sequence[str], *args: Any, **kwargs: Any) -> Any:
                cmd_list = [str(x) for x in cmd]
                res = remote_stub(cmd_list)
                if isinstance(res, Exception):
                    raise res
                return res

            subprocess.run = _stub_only_run  # type: ignore[assignment]

        if bare_env:
            os.environ["PATH"] = ""
            os.environ.pop("SWARM_IT_REMOTE_CLI", None)
            if virtual_host and virtual_host.get("readonly_home"):
                ro_h = str(virtual_host["readonly_home"])
                os.environ["HOME"] = ro_h
                os.environ["USERPROFILE"] = ro_h
                os.environ.pop("HOMEDRIVE", None)
                os.environ.pop("HOMEPATH", None)

        yield audit_log
    finally:
        if orig_loadavg is None:
            if hasattr(os, "getloadavg"):
                delattr(os, "getloadavg")
        else:
            os.getloadavg = orig_loadavg
        os.cpu_count = orig_cpu_count
        shutil.disk_usage = orig_disk_usage
        platform.system = orig_system
        subprocess.run = orig_run
        pathlib.Path.read_text = orig_read_text
        if bare_env:
            for key, orig_val in (
                ("PATH", orig_path_env),
                ("HOME", orig_home_env),
                ("USERPROFILE", orig_userprofile_env),
                ("HOMEDRIVE", orig_homedrive_env),
                ("HOMEPATH", orig_homepath_env),
                ("SWARM_IT_REMOTE_CLI", orig_remote_env),
            ):
                if orig_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = orig_val
        _ACTIVE_AUDIT = prev_audit
