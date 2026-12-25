"""Versioned adapter invoking real swarm_it.py via main(argv) + capability probing."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import contract
from .shim import os_boundary_shim

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_SUT_PATH = REPO_ROOT / "skills" / "swarm-it" / "scripts" / "swarm_it.py"


class SUTAdapter:
    """Loads swarm_it.py once without bytecode, probes capabilities, and caches CLI outputs."""

    def __init__(self, sut_path: Optional[pathlib.Path] = None) -> None:
        self.sut_path = pathlib.Path(sut_path or DEFAULT_SUT_PATH).resolve()
        self.source_text = self.sut_path.read_text(encoding="utf-8")
        lib_dir = self.sut_path.parent / "swarm_it_lib"
        lib_texts = [p.read_text(encoding="utf-8") for p in sorted(lib_dir.glob("*.py"))] if lib_dir.is_dir() else []
        self.cap_source_text = "\n".join([self.source_text] + lib_texts)
        self.cli_sha256 = hashlib.sha256(self.cap_source_text.encode("utf-8")).hexdigest()
        self.module = self._load_module(self.sut_path)
        self.version = self._detect_version()
        self.capabilities: Set[str] = self._probe_capabilities()
        self._tmpdir = tempfile.TemporaryDirectory(prefix="swarm_eval_sut_")
        self._cache: Dict[str, Tuple[int, Optional[Dict[str, Any]], str, str]] = {}
        self.total_calls = 0
        self.cache_hits = 0
        self.decision_ms_samples: List[float] = []

    def close(self) -> None:
        self._tmpdir.cleanup()

    def __enter__(self) -> "SUTAdapter":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    @property
    def tmp_path(self) -> pathlib.Path:
        return pathlib.Path(self._tmpdir.name)

    def _load_module(self, path: pathlib.Path) -> Any:
        prev = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            mod_name = f"swarm_it_sut_{self.cli_sha256[:12]}"
            spec = importlib.util.spec_from_file_location(mod_name, str(path))
            if spec is None or spec.loader is None:
                raise RuntimeError(f"Cannot load SUT from {path}")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        finally:
            sys.dont_write_bytecode = prev

    def _detect_version(self) -> str:
        if len(self.sut_path.parents) > 3:
            readme = self.sut_path.parents[3] / "README.md"
            if readme.is_file():
                txt = readme.read_text(encoding="utf-8", errors="replace")
                if "v3.0.1" in txt.lower():
                    return "v3.0.1"
                if "v3" in txt.lower() and "v3.0" in txt.lower():
                    return "v3.0.0"
        if "resource_kernel" in self.source_text or "plain_human_mode" in self.source_text:
            return "v4.0.0-dev"
        if "goal_contract" in self.source_text or "quota_regime" in self.source_text:
            return "v3.0.0-dev"
        return "v1.0.0"

    def _help_text(self, subcommand: str) -> str:
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                self.module.main([subcommand, "--help"])
        except SystemExit:
            pass
        return buf.getvalue()

    def _probe_capabilities(self) -> Set[str]:
        spec = contract.load_capabilities_spec()
        found: Set[str] = set()
        parser = self.module.build_parser()
        buf = io.StringIO()
        try:
            parser.print_help(buf)
        except Exception:
            pass
        root_help = buf.getvalue()
        sub_help_cache: Dict[str, str] = {}

        for cap_name, info in spec.items():
            kind = info["kind"]
            if kind == "subcommands":
                if all(sub in root_help for sub in info["required"]):
                    found.add(cap_name)
            elif kind == "help_tokens":
                sc = info["subcommand"]
                if sc not in sub_help_cache:
                    sub_help_cache[sc] = self._help_text(sc)
                if all(tok in sub_help_cache[sc] for tok in info["tokens"]):
                    found.add(cap_name)
            elif kind == "source_tokens":
                if any(tok in self.cap_source_text for tok in info["tokens"]):
                    found.add(cap_name)
            elif kind == "source_or_help_tokens":
                sc = info.get("subcommand", "plan")
                if sc not in sub_help_cache:
                    sub_help_cache[sc] = self._help_text(sc)
                combined = sub_help_cache[sc] + "\n" + self.cap_source_text
                if any(tok in combined for tok in info["tokens"]):
                    found.add(cap_name)
        return found

    def write_temp_json(self, prefix: str, obj: Any) -> str:
        digest = contract.sha256_canonical(obj)[:16]
        p = self.tmp_path / f"{prefix}_{digest}.json"
        if not p.exists():
            p.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        return str(p)

    def write_temp_jsonl(self, prefix: str, rows: Sequence[Dict[str, Any]]) -> str:
        digest = contract.sha256_canonical(list(rows))[:16]
        p = self.tmp_path / f"{prefix}_{digest}.jsonl"
        if not p.exists():
            text = "\n".join(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in rows) + ("\n" if rows else "")
            p.write_text(text, encoding="utf-8")
        return str(p)

    def call_cli(
        self,
        argv: Sequence[str],
        *,
        virtual_host: Optional[Dict[str, Any]] = None,
        remote_stub: Any = None,
        bare_env: bool = False,
        use_cache: bool = True,
    ) -> Tuple[int, Optional[Dict[str, Any]], str, str, float, List[Tuple[str, str]]]:
        """Invoke swarm_it.main(argv) through the OS boundary shim."""
        cache_key = ""
        if use_cache and remote_stub is None and not bare_env:
            key_obj = {"argv": list(argv), "host": virtual_host}
            cache_key = contract.sha256_canonical(key_obj)
            if cache_key in self._cache:
                self.cache_hits += 1
                rc, parsed, out_s, err_s = self._cache[cache_key]
                return (rc, parsed, out_s, err_s, 0.0, [])

        self.total_calls += 1
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        t0 = time.perf_counter()
        rc = 0
        with os_boundary_shim(virtual_host=virtual_host, remote_stub=remote_stub, bare_env=bare_env) as audit_log:
            try:
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    ret = self.module.main(list(argv))
                    rc = int(ret) if isinstance(ret, int) else 0
            except SystemExit as exc:
                code = exc.code
                rc = int(code) if isinstance(code, int) else (0 if code is None else 1)
            except Exception as exc:
                rc = 1
                err_buf.write(f"{type(exc).__name__}: {exc}")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.decision_ms_samples.append(dt_ms)

        out_s = out_buf.getvalue()
        err_s = err_buf.getvalue()
        parsed: Optional[Dict[str, Any]] = None
        stripped = out_s.strip()
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict):
                    parsed = obj
            except json.JSONDecodeError:
                parsed = None

        if cache_key:
            self._cache[cache_key] = (rc, parsed, out_s, err_s)
        return (rc, parsed, out_s, err_s, dt_ms, audit_log)
