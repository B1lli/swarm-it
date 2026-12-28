"""Unit and mock-CLI E2E tests for swarm_it_team_run.py (P2 zero-daemon runner)."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "swarm-it" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import swarm_it_team_run as srun  # noqa: E402
from swarm_it_lib import team_store as ts  # noqa: E402

TEAM_SCRIPT = SCRIPTS_DIR / "swarm_it_team.py"
RUNNER_SCRIPT = SCRIPTS_DIR / "swarm_it_team_run.py"


def _git_run(cwd: pathlib.Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="test-user",
        GIT_AUTHOR_EMAIL="noreply@localhost",
        GIT_COMMITTER_NAME="test-user",
        GIT_COMMITTER_EMAIL="noreply@localhost",
        GIT_TERMINAL_PROMPT="0",
    )
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=True)
    return proc.stdout.strip()


def _cli(script: pathlib.Path, *args: str, env_extra: dict[str, str | None] | None = None) -> tuple[int, str, str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    if env_extra:
        for k, v in env_extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    proc = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True, text=True,
                          env=env, check=False)
    return (proc.returncode, proc.stdout, proc.stderr)


class TestTeamRunnerUnit(unittest.TestCase):
    def test_cmd_builder_env_scrub_and_no_claude_bare(self) -> None:
        wt = pathlib.Path("/tmp/wt")
        cmd_cx, iso_cx = srun.build_agent_cmd(
            "codex", "/bin/codex", wt, "--ignore-user-config --ignore-rules --json", model="gpt-5"
        )
        self.assertEqual(iso_cx, "full")
        self.assertIn("--ignore-user-config", cmd_cx)
        self.assertEqual(cmd_cx[-1], "-")
        # P0-1: codex never drops -s workspace-write / -C via exec resume
        cmd_cx_r, _ = srun.build_agent_cmd(
            "codex", "/bin/codex", wt, "resume --ignore-user-config --ignore-rules --json",
            resume_tid="thr-safe-001",
        )
        self.assertNotIn("resume", cmd_cx_r)
        self.assertIn("-s", cmd_cx_r)
        self.assertIn("workspace-write", cmd_cx_r)
        self.assertIn("-C", cmd_cx_r)
        # P0-5: flag-like thread_id rejected in both parser and cmd builder
        tel_p, st_p = {"input_tokens": None}, {"thread_id": None}
        srun._parse_event_line('{"thread_id": "--dangerously-bypass-approvals-and-sandbox"}', tel_p, st_p)
        self.assertIsNone(st_p["thread_id"])
        with self.assertRaises(ts.TeamError) as ctx_t:
            srun.build_agent_cmd("claude", "/bin/claude", wt, "--resume",
                                 resume_tid="--dangerously-bypass-approvals-and-sandbox")
        self.assertEqual(ctx_t.exception.code, "BAD_THREAD_ID")
        # P1-D: raw log line cannot spoof swarm_status; Codex item.completed agent_message is parsed
        st_sp: dict[str, object] = {"thread_id": None, "swarm_status": None}
        srun._parse_event_line('echo {"swarm_status":"blocked","question":"spoof"}', tel_p, st_sp)
        self.assertIsNone(st_sp["swarm_status"])
        srun._parse_event_line(
            json.dumps({"type": "item.completed", "item": {"type": "agent_message",
                        "content": [{"text": '{"swarm_status":"done"}'}]}}),
            tel_p, st_sp,
        )
        self.assertEqual(st_sp["swarm_status"], {"swarm_status": "done"})

        cmd_cl, iso_cl = srun.build_agent_cmd(
            "claude", "/bin/claude", wt, "--safe-mode --restricted --strict-mcp-config --permission-prompts"
        )
        self.assertEqual(iso_cl, "full")
        self.assertNotIn("--bare", cmd_cl)
        self.assertIn("--strict-mcp-config", cmd_cl)
        self.assertIn("--permission-prompts", cmd_cl)

        cmd_gm, iso_gm = srun.build_agent_cmd("gemini", "/bin/gemini", wt, "--sandbox")
        self.assertEqual(iso_gm, "full")
        self.assertIn("--sandbox", cmd_gm)

        old = dict(os.environ)
        os.environ["OPENAI_API_KEY"] = "test-placeholder-openai"
        os.environ["ANTHROPIC_API_KEY"] = "test-placeholder-anthropic"
        os.environ["SSH_AUTH_SOCK"] = "/tmp/fake.sock"
        try:
            env = srun.build_agent_env("codex", "/opt/bin", "/tmp/alt-codex")
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("SSH_AUTH_SOCK", env)
        self.assertTrue(env["PATH"].startswith(f"/opt/bin{os.pathsep}"))

    def test_resolve_agent_bin_nvm_sort_and_unsafe_perms(self) -> None:
        with tempfile.TemporaryDirectory(prefix="swarm-bin-") as tmp:
            root = pathlib.Path(tmp)
            v18 = root / ".nvm" / "versions" / "node" / "v18.19.0" / "bin"
            v20 = root / ".nvm" / "versions" / "node" / "v20.11.0" / "bin"
            for d in (v18, v20):
                d.mkdir(parents=True)
                f = d / "myagent"
                f.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(f, 0o755)
            old_env = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PATH")}
            os.environ["HOME"], os.environ["USERPROFILE"], os.environ["PATH"] = str(root), str(root), "/nonexistent"
            os.environ.pop("HOMEDRIVE", None)
            os.environ.pop("HOMEPATH", None)
            try:
                resolved, bdir = srun.resolve_agent_bin("myagent")
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            self.assertEqual(resolved, str(v20 / "myagent"))
            self.assertEqual(bdir, str(v20))

            if os.name != "nt":
                bad = root / "world_write"
                bad.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(bad, 0o777)
                with self.assertRaises(ts.TeamError) as ctx:
                    srun.resolve_agent_bin("codex", str(bad))
                self.assertEqual(ctx.exception.code, "AGENT_BIN_UNSAFE")

    def test_guard_lifeline_kills_child_on_parent_sigkill(self) -> None:
        with tempfile.TemporaryDirectory(prefix="swarm-guard-") as tmp:
            root = pathlib.Path(tmp)
            pid_file = root / "child.pid"
            prompt_f = root / "prompt.txt"
            prompt_f.write_text("hi\n", encoding="utf-8")
            child_py = root / "sleeper.py"
            child_py.write_text(
                f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            parent_py = root / "runner_stub.py"
            parent_py.write_text(
                f"import subprocess, sys, time\n"
                f"p = subprocess.Popen([sys.executable, '-B', {str(RUNNER_SCRIPT)!r}, '_guard', "
                f"{str(prompt_f)!r}, sys.executable, '-B', {str(child_py)!r}], "
                f"stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                f"time.sleep(30)\n",
                encoding="utf-8",
            )
            parent = subprocess.Popen([sys.executable, "-B", str(parent_py)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(80):
                if pid_file.is_file() and pid_file.read_text().strip():
                    break
                time.sleep(0.05)
            cpid = int(pid_file.read_text().strip())
            parent.kill()  # SIGKILL runner parent; EOF on guard stdin kills child group
            parent.wait(timeout=5.0)

            def _pid_alive(pid: int) -> bool:
                if os.name == "nt":
                    import ctypes
                    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                    handle = k32.OpenProcess(0x1000, False, pid)
                    if not handle:
                        return False
                    try:
                        code = ctypes.c_uint32(0)
                        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
                        return bool(ok and code.value == 259)
                    finally:
                        k32.CloseHandle(handle)
                try:
                    os.kill(pid, 0)
                    return True
                except OSError:
                    return False

            alive = True
            for _ in range(80):
                if not _pid_alive(cpid):
                    alive = False
                    break
                time.sleep(0.05)
            if alive:
                try:
                    os.kill(cpid, 9)
                except OSError:
                    pass
            self.assertFalse(alive, f"guard child process survived parent SIGKILL (pid={cpid})")

    def test_wrap_win_cmd_disables_autorun_and_preserves_spaces_and_stdin(self) -> None:
        from unittest import mock as um

        io_mod = ts._io
        with um.patch.dict(os.environ, {"COMSPEC": r"C:\Windows\System32\cmd.exe"}):
            for ext in (".cmd", ".CMD", ".bat", ".BAT"):
                cmd_path = rf"C:\Program Files (x86)\My Tools\cli{ext}"
                wrapped = io_mod.wrap_win_cmd([cmd_path, "-C", r"C:\work dir\repo", "a&b"], is_windows=True)
                self.assertIsInstance(wrapped, str)
                assert isinstance(wrapped, str)
                self.assertTrue(wrapped.startswith(r'"C:\Windows\System32\cmd.exe" /d /s /c "'))
                self.assertIn(f'"{cmd_path}"', wrapped)
                self.assertIn(r'"C:\work dir\repo"', wrapped)
                self.assertIn('"a&b"', wrapped)
            with self.assertRaises(ValueError):
                io_mod.wrap_win_cmd([r"C:\tools\cli.cmd", "bad\narg"], is_windows=True)
            for untouched in (
                [r"C:\tools\codex.exe", "--help"],
                [r"C:\tools\swarm_it_team.py", "quota"],
                ["git", "status"],
            ):
                self.assertEqual(io_mod.wrap_win_cmd(untouched, is_windows=True), untouched)
            self.assertEqual(
                io_mod.wrap_win_cmd([r"/tmp/dir with space/cli.cmd", "--help"], is_windows=False),
                [r"/tmp/dir with space/cli.cmd", "--help"],
            )

        if os.name == "nt":
            with tempfile.TemporaryDirectory(prefix="swarm win space ") as tmp:
                spaced = pathlib.Path(tmp) / "sub dir (v1)"
                spaced.mkdir(parents=True)
                worker = spaced / "echo stdin.py"
                worker.write_text(
                    "import json, os, sys\n"
                    "print(json.dumps({'stdin': sys.stdin.read(), 'arg': sys.argv[1], "
                    "'cmdline': os.environ.get('SWARM_CMDLINE', '')}))\n"
                    "raise SystemExit(7)\n",
                    encoding="utf-8",
                )
                wrapper = spaced / "mock cli.cmd"
                wrapper.write_text(
                    '@echo off\r\nset "SWARM_CMDLINE=%CMDCMDLINE%"\r\n'
                    f'"{sys.executable}" -B "{worker}" %*\r\n',
                    encoding="utf-8",
                )
                payload = '{"swarm_status":"done","note":"line1"}\nline2\n'
                arg_val = "dir with space (ok)"
                proc = subprocess.run(
                    io_mod.wrap_win_cmd([str(wrapper), arg_val]),
                    input=payload, capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 7, proc.stderr)
                parsed = json.loads(proc.stdout)
                self.assertEqual(parsed["stdin"], payload)
                self.assertEqual(parsed["arg"], arg_val)
                self.assertIn("/d", parsed["cmdline"].lower())

    def test_stale_telemetry_guard_trips_on_frozen_or_missing_probe(self) -> None:
        from unittest import mock as um
        with tempfile.TemporaryDirectory(prefix="swarm-stale-") as tmp:
            root = pathlib.Path(tmp)
            wt = root / "wt"
            wt.mkdir()
            gd = root / "gd"
            (gd / "swarm-team").mkdir(parents=True)
            pf = root / "sleep.py"
            pf.write_text("import time; time.sleep(10)\n", encoding="utf-8")
            args = srun.build_parser().parse_args(
                ["run", "--agent", "codex", "--wall-timeout-sec", "30"])
            tel = {"quota_pct_before": 14.0, "quota_pct_after": 14.0,
                   "input_tokens": None, "output_tokens": None}
            frozen_ts = time.time() - 900.0
            with um.patch.object(srun, "POLL_QUOTA_SEC", 0.05), \
                 um.patch.object(srun, "POLL_WITHDRAWN_SEC", 0.02), \
                 um.patch.object(srun, "STALE_TELEMETRY_SEC", 0.08), \
                 um.patch.object(srun, "_probe_live_quota", return_value=(14.0, frozen_ts, "p")):
                _, _, why = srun._run_agent_once(
                    [sys.executable, "-B", str(pf)], dict(os.environ), "hi", wt, gd,
                    {"task_id": "t", "claim_id": "a" * 32, "epoch": 1}, "dev-b", args, tel,
                    time.monotonic(), time.time(), 10.0, 0.0, 5.0, [1], set(), init_tel_ts=frozen_ts,
                )
            self.assertEqual(why, "STALE_TELEMETRY_GUARD")
            with um.patch.object(srun, "POLL_QUOTA_SEC", 0.05), \
                 um.patch.object(srun, "POLL_WITHDRAWN_SEC", 0.02), \
                 um.patch.object(srun, "STALE_TELEMETRY_SEC", 0.08), \
                 um.patch.object(srun, "_probe_live_quota",
                                 side_effect=ts.TeamError("QUOTA_UNOBSERVED", "gone", 3)):
                _, _, why2 = srun._run_agent_once(
                    [sys.executable, "-B", str(pf)], dict(os.environ), "hi", wt, gd,
                    {"task_id": "t", "claim_id": "a" * 32, "epoch": 1}, "dev-b", args, tel,
                    time.monotonic(), time.time(), 10.0, 0.0, 5.0, [1], set(), init_tel_ts=None,
                )
            self.assertEqual(why2, "STALE_TELEMETRY_GUARD")


class TestTeamRunnerE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="swarm-run-e2e-")
        self.root = pathlib.Path(self._tmp.name)
        self.coord_remote = self.root / "coord.git"
        self.work_remote = self.root / "work-remote.git"
        self.clone_a = self.root / "clone-a.git"
        self.clone_b = self.root / "clone-b.git"
        self.work_a = self.root / "work-a"
        self.work_b = self.root / "work-b"
        self.fake_home = self.root / "fake-home"
        self.xdg = self.root / "xdg"
        self.fake_home.mkdir()
        for r in (self.coord_remote, self.work_remote):
            subprocess.run(["git", "init", "--bare", str(r)], check=True, capture_output=True)
        self.work_a.mkdir()
        _git_run(self.work_a, "init", "-b", "main")
        (self.work_a / "src").mkdir()
        (self.work_a / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (self.work_a / "docs").mkdir()
        (self.work_a / "docs" / "b.md").write_text("Change x to 2.\n", encoding="utf-8")
        _git_run(self.work_a, "add", ".")
        _git_run(self.work_a, "commit", "-m", "init")
        _git_run(self.work_a, "remote", "add", "origin", str(self.work_remote))
        _git_run(self.work_a, "push", "-u", "origin", "main")
        subprocess.run(["git", "clone", str(self.work_remote), str(self.work_b)], check=True, capture_output=True)
        self.base_sha = _git_run(self.work_a, "rev-parse", "HEAD")

        now_dt = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.rst = (now_dt + dt.timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_codex_telemetry(used=20.0)  # 80% remaining

        self.assertEqual(_cli(TEAM_SCRIPT, "init", "--team-repo", str(self.clone_a), "--member", "dev-a",
                              "--team-id", "t1", "--remote", str(self.coord_remote))[0], 0)
        self.assertEqual(_cli(TEAM_SCRIPT, "init", "--team-repo", str(self.clone_b), "--member", "dev-b",
                              "--team-id", "t1", "--remote", str(self.coord_remote),
                              "--trusted-submitter", "dev-a", "--repo-map", f"app-core={self.work_b}")[0], 0)
        self.assertEqual(_cli(TEAM_SCRIPT, "advertise", "--team-repo", str(self.clone_b), "--opt-in",
                              "--remaining-pct", "80", "--reserve-pct", "10", "--max-contribution-pct", "40",
                              "--allowed-repo", "app-core", "--allowed-branch-prefix", "team/",
                              "--reset-at", self.rst, "--now", self.now)[0], 0)
        gd_b = ts._resolve_git_dir(self.clone_b)
        ts._io.atomic_write_text_durable(
            str(ts.verify_profiles_path(gd_b)),
            json.dumps({"schema": 1, "profiles": {"unit": {
                "argv": ["{python}", "-B", "-c",
                         "import pathlib, sys; "
                         "sys.exit(0 if 'x = 2' in pathlib.Path('src/app.py').read_text() else 1)"],
                "timeout_sec": 30, "repos": ["app-core"], "gate_paths": [],
            }}}) + "\n",
            mode=0o600,
        )
        self.env_run: dict[str, str | None] = {
            "HOME": str(self.fake_home), "USERPROFILE": str(self.fake_home),
            "HOMEDRIVE": None, "HOMEPATH": None,
            "SWARM_IT_HOME": str(self.xdg), "SWARM_IT_FAST_RETRY": "1",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_codex_telemetry(self, *, used: float, name: str = "r0.jsonl") -> pathlib.Path:
        d = self.fake_home / ".codex" / "sessions" / "2026"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / name
        fp.write_text(json.dumps({"timestamp": self.now, "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": used, "resets_at": self.rst, "window_minutes": 300}
        }}}) + "\n", encoding="utf-8")
        return fp

    def _make_mock_cli(self, name: str, body: str) -> pathlib.Path:
        p = self.root / name
        p.write_text("#!" + sys.executable + "\n" + textwrap.dedent(body), encoding="utf-8")
        os.chmod(p, 0o755)
        if os.name == "nt":
            wrap = p.with_suffix(".cmd")
            wrap.write_text(f'@echo off\r\n"{sys.executable}" -B "{p}" %*\r\n', encoding="utf-8")
            return wrap
        return p

    def _submit_task(self, tid: str = "run-1", profile: str = "unit", scope: str = "app-core:src/") -> None:
        args = ["submit", "--team-repo", str(self.clone_a), "--task-id", tid, "--repo", "app-core",
                "--repo-dir", str(self.work_a), "--base-ref", "main", "--write-scope", scope,
                "--brief-path", "docs/b.md", "--goal", "Set x = 2", "--budget-pct", "5", "--now", self.now]
        if profile:
            args.extend(["--verify-profile", profile])
        rc, _, err = _cli(TEAM_SCRIPT, *args)
        self.assertEqual(rc, 0, err)

    def test_trust_gate_quota_unobserved_and_dry_run(self) -> None:
        self._submit_task()
        untrusted = self.root / "untrusted.git"
        self.assertEqual(_cli(TEAM_SCRIPT, "init", "--team-repo", str(untrusted), "--member", "dev-u",
                              "--remote", str(self.coord_remote))[0], 0)
        mock_ok = self._make_mock_cli("m_ok.py", "import sys; print('--ignore-user-config --ignore-rules')")
        rc_t, _, err_t = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--agent-bin", str(mock_ok),
                              "--team-repo", str(untrusted), env_extra=self.env_run)
        self.assertEqual(rc_t, 3)
        self.assertIn("TRUST_REQUIRED", err_t)

        # gemini without --attest-remaining-pct -> QUOTA_UNOBSERVED
        rc_q, _, err_q = _cli(RUNNER_SCRIPT, "run", "--agent", "gemini", "--agent-bin", str(mock_ok),
                              "--team-repo", str(self.clone_b), "--dry-run", env_extra=self.env_run)
        self.assertEqual(rc_q, 3)
        self.assertIn("QUOTA_UNOBSERVED", err_q)

        # dry-run succeeds with zero writes to coord main
        before_tip = _git_run(self.coord_remote, "rev-parse", "refs/heads/main")
        rc_d, out_d, err_d = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--agent-bin", str(mock_ok),
                                  "--team-repo", str(self.clone_b), "--dry-run", "--now", self.now,
                                  env_extra=self.env_run)
        self.assertEqual(rc_d, 0, err_d)
        dd = json.loads(out_d)
        self.assertEqual(dd["outcome"], "dry_run")
        self.assertEqual(dd["isolation"], "full")
        self.assertEqual(_git_run(self.coord_remote, "rev-parse", "refs/heads/main"), before_tip)

    def test_full_mock_run_confounded_settlement_and_429_retry(self) -> None:
        self._submit_task("ok-1")
        cnt_f = self.root / "attempts.txt"
        mock = self._make_mock_cli("m_edit.py", f"""
            import json, os, pathlib, sys, time
            if "--help" in sys.argv:
                print("--ignore-user-config --ignore-rules --json")
                raise SystemExit(0)
            p = pathlib.Path({str(cnt_f)!r})
            n = int(p.read_text()) + 1 if p.is_file() else 1
            p.write_text(str(n))
            if n == 1:
                print("HTTP 429 rate_limit retry-after: 0")
                raise SystemExit(0)
            wt = pathlib.Path(sys.argv[sys.argv.index("-C") + 1])
            (wt / "src" / "app.py").write_text("x = 2\\n", encoding="utf-8")
            print(json.dumps({{"thread_id": "thr-1", "usage": {{
                "input_tokens": 500, "cached_input_tokens": 200, "output_tokens": 50
            }}}}))
            print(json.dumps({{"swarm_status": "done"}}))
        """)
        # Simulate concurrent session file touched during run (confounds quota delta)
        self._write_codex_telemetry(used=22.0, name="other.jsonl")
        os.utime(self.fake_home / ".codex" / "sessions" / "2026" / "other.jsonl", None)
        rc, out, err = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--agent-bin", str(mock),
                            "--team-repo", str(self.clone_b), "--max-tasks", "1", "--now", self.now,
                            env_extra=self.env_run)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["outcome"], "completed")
        self.assertEqual(cnt_f.read_text().strip(), "2")  # retried once after 429
        st = json.loads(_cli(TEAM_SCRIPT, "status", "--team-repo", str(self.clone_a), "--sync", "--now", self.now)[1])
        res = st["results"][0]
        self.assertEqual(res["telemetry"]["input_tokens"], 500)
        self.assertEqual(res["telemetry"]["cached_tokens"], 200)
        self.assertEqual(res["telemetry"]["output_tokens"], 50)
        self.assertIsNotNone(res["telemetry"]["quota_pct_before"])
        # Branch pushed to work_remote matches result.commit_oid
        self.assertEqual(_git_run(self.work_remote, "rev-parse", f"refs/heads/{res['branch']}"), res["commit_oid"])

    def test_scope_leak_tamper_guards_and_block_resume(self) -> None:
        # 1. Leak in added line -> failed, LEAK_SUSPECT printed WITHOUT secret literal
        self._submit_task("leak-1")
        fake_sk = "s" + "k-" + "Q" * 24
        m_leak = self._make_mock_cli("m_leak.py", f"""
            import pathlib, sys
            if "--help" in sys.argv:
                print("--ignore-user-config --ignore-rules --json"); raise SystemExit(0)
            wt = pathlib.Path(sys.argv[sys.argv.index("-C") + 1])
            (wt / "src" / "app.py").write_text("x = 2\\nKEY = '{fake_sk}'\\n", encoding="utf-8")
            print('{{"swarm_status": "done"}}')
        """)
        rc_l, _, err_l = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "leak-1",
                              "--agent-bin", str(m_leak), "--team-repo", str(self.clone_b),
                              "--now", self.now, env_extra=self.env_run)
        self.assertEqual(rc_l, 3)
        self.assertIn("LEAK_SUSPECT", err_l)
        self.assertNotIn(fake_sk, err_l)

        # 2. Tampering .git pointer -> WORKTREE_TAMPERED
        self._submit_task("tamper-1")
        m_tamp = self._make_mock_cli("m_tamp.py", """
            import pathlib, sys
            if "--help" in sys.argv:
                print("--ignore-user-config --ignore-rules --json"); raise SystemExit(0)
            wt = pathlib.Path(sys.argv[sys.argv.index("-C") + 1])
            with open(wt / ".git", "r+b") as fh:
                fh.write(b"gitdir: /evil\\n")
                fh.truncate()
        """)
        rc_tp, _, err_tp = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "tamper-1",
                                "--agent-bin", str(m_tamp), "--team-repo", str(self.clone_b),
                                "--now", self.now, env_extra=self.env_run)
        self.assertEqual(rc_tp, 3)
        self.assertIn("WORKTREE_TAMPERED", err_tp)

        # 3. blocked -> answer -> --resume completes cleanly
        self._submit_task("blk-1")
        flag_f = self.root / "answered.flag"
        m_blk = self._make_mock_cli("m_blk.py", f"""
            import json, pathlib, sys
            if "--help" in sys.argv:
                print("--ignore-user-config --ignore-rules --json"); raise SystemExit(0)
            prompt = sys.stdin.read()
            if "Use x = 2" in prompt:
                wt = pathlib.Path(sys.argv[sys.argv.index("-C") + 1])
                (wt / "src" / "app.py").write_text("x = 2\\n", encoding="utf-8")
                pathlib.Path({str(flag_f)!r}).write_text("done")
                print(json.dumps({{"swarm_status": "done"}}))
            else:
                print(json.dumps({{"swarm_status": "blocked", "question": "Set x to 2?", "options": ["yes", "no"]}}))
        """)
        rc_b, out_b, err_b = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "blk-1",
                                  "--agent-bin", str(m_blk), "--team-repo", str(self.clone_b),
                                  "--now", self.now, env_extra=self.env_run)
        self.assertEqual(rc_b, 0, err_b)
        self.assertEqual(json.loads(out_b)["outcome"], "blocked")
        # Before answer: --resume returns idle
        rc_id, out_id, _ = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "blk-1", "--resume",
                                "--agent-bin", str(m_blk), "--team-repo", str(self.clone_b),
                                "--now", self.now, env_extra=self.env_run)
        self.assertEqual(rc_id, 0)
        self.assertEqual(json.loads(out_id)["outcome"], "idle")
        # Answer from dev-a -> --resume finishes task
        self.assertEqual(_cli(TEAM_SCRIPT, "answer", "--team-repo", str(self.clone_a), "--task-id", "blk-1",
                              "--qa-seq", "1", "--reply", "Use x = 2", "--now", self.now)[0], 0)
        rc_rs, out_rs, err_rs = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "blk-1", "--resume",
                                     "--agent-bin", str(m_blk), "--team-repo", str(self.clone_b),
                                     "--now", self.now, env_extra=self.env_run)
        self.assertEqual(rc_rs, 0, err_rs)
        self.assertEqual(json.loads(out_rs)["outcome"], "completed")
        self.assertTrue(flag_f.is_file())

    def test_audit_p0_cwd_wip_bypass_resume_released_and_gate_ack(self) -> None:
        # P0-1: claude and gemini run with cwd == worktree (not caller cwd)
        caller_cwd = self.root / "caller-dir"
        caller_cwd.mkdir()
        cwd_out = self.root / "observed_cwd.txt"
        m_cwd = self._make_mock_cli("m_cwd.py", f"""
            import json, os, pathlib, sys
            if "--help" in sys.argv:
                print("--safe-mode --strict-mcp-config --sandbox"); raise SystemExit(0)
            pathlib.Path({str(cwd_out)!r}).write_text(os.getcwd(), encoding="utf-8")
            pathlib.Path("src/app.py").write_text("x = 2\\n", encoding="utf-8")
            print(json.dumps({{"swarm_status": "done"}}))
        """)
        for ag, tid, sc, extra in (
            ("gemini", "cwd-gm", "app-core:src/app.py", ("--attest-remaining-pct", "80")),
            ("claude", "cwd-cl", "app-core:src/cl.py", ("--attest-remaining-pct", "80")),
        ):
            m_cwd_i = self._make_mock_cli(f"m_{ag}.py", f"""
                import json, os, pathlib, sys
                if "--help" in sys.argv:
                    print("--safe-mode --strict-mcp-config --sandbox"); raise SystemExit(0)
                pathlib.Path({str(cwd_out)!r}).write_text(os.getcwd(), encoding="utf-8")
                pathlib.Path("{sc.split(':', 1)[1]}").write_text("x = 2\\n", encoding="utf-8")
                print(json.dumps({{"swarm_status": "done"}}))
            """)
            self._submit_task(tid, profile=("unit" if ag == "gemini" else ""), scope=sc)
            env_sub = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            for ek, ev in self.env_run.items():
                if ev is None:
                    env_sub.pop(ek, None)
                else:
                    env_sub[ek] = ev
            proc = subprocess.run(
                [sys.executable, "-B", str(RUNNER_SCRIPT), "run", "--agent", ag, "--task-id", tid,
                 "--agent-bin", str(m_cwd_i), "--team-repo", str(self.clone_b), "--now", self.now, *extra],
                cwd=str(caller_cwd), capture_output=True, text=True, env=env_sub, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            expected_wt = (self.xdg / "cache" / "worktrees" / f"{tid}-e1").resolve()
            self.assertEqual(pathlib.Path(cwd_out.read_text().strip()).resolve(), expected_wt)

        # P0-2: pre-block secret refused before wip commit; pre-block workflow blocked on resume
        self._submit_task("blk-sec", scope="app-core:src/sec.py")
        fake_sk = "s" + "k-" + "P" * 24
        m_bsec = self._make_mock_cli("m_bsec.py", f"""
            import json, pathlib, sys
            if "--help" in sys.argv:
                print("--ignore-user-config --ignore-rules --json"); raise SystemExit(0)
            pathlib.Path("src/sec.py").write_text("KEY = '{fake_sk}'\\n", encoding="utf-8")
            print(json.dumps({{"swarm_status": "blocked", "question": "ok?"}}))
        """)
        rc_bs, _, err_bs = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "blk-sec",
                                "--agent-bin", str(m_bsec), "--team-repo", str(self.clone_b),
                                "--now", self.now, env_extra=self.env_run)
        self.assertEqual(rc_bs, 3)
        self.assertIn("LEAK_SUSPECT", err_bs)
        self.assertNotIn(fake_sk, err_bs)
        self.assertEqual(subprocess.run(
            ["git", "-C", str(self.work_b), "rev-parse", "--verify", "refs/swarm-it/wip/blk-sec-e1"],
            capture_output=True, check=False).returncode, 128)

        self._submit_task("blk-wf", scope="app-core:src/wf.py")
        m_bwf = self._make_mock_cli("m_bwf.py", """
            import json, pathlib, sys
            if "--help" in sys.argv:
                print("--ignore-user-config --ignore-rules --json"); raise SystemExit(0)
            prompt = sys.stdin.read()
            if "go ahead" in prompt:
                print(json.dumps({"swarm_status": "done"}))
            else:
                pathlib.Path(".github/workflows").mkdir(parents=True, exist_ok=True)
                pathlib.Path(".github/workflows/pwn.yml").write_text("name: pwn\\n", encoding="utf-8")
                print(json.dumps({"swarm_status": "blocked", "question": "ok?"}))
        """)
        self.assertEqual(_cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "blk-wf",
                              "--agent-bin", str(m_bwf), "--team-repo", str(self.clone_b),
                              "--now", self.now, env_extra=self.env_run)[0], 0)
        self.assertEqual(_cli(TEAM_SCRIPT, "answer", "--team-repo", str(self.clone_a), "--task-id", "blk-wf",
                              "--qa-seq", "1", "--reply", "go ahead", "--now", self.now)[0], 0)
        rc_wf, _, _ = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "blk-wf", "--resume",
                           "--agent-bin", str(m_bwf), "--team-repo", str(self.clone_b),
                           "--now", self.now, env_extra=self.env_run)
        self.assertEqual(rc_wf, 3)
        self.assertNotIn("team/blk-wf-e1", _git_run(self.work_remote, "branch", "--list"))

        # P0-4: failed run cleans wt and receipt; stale coding receipt for released claim marked fenced
        self._submit_task("rel-res", scope="app-core:src/rel.py")
        calls_f = self.root / "rel_calls.txt"
        m_fail = self._make_mock_cli("m_fail.py", f"""
            import pathlib, sys
            if "--help" in sys.argv:
                print("--ignore-user-config --ignore-rules --json"); raise SystemExit(0)
            p = pathlib.Path({str(calls_f)!r})
            p.write_text(str((int(p.read_text()) if p.is_file() else 0) + 1))
            raise SystemExit(1)
        """)
        self.assertEqual(_cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "rel-res",
                              "--agent-bin", str(m_fail), "--team-repo", str(self.clone_b),
                              "--now", self.now, env_extra=self.env_run)[0], 3)
        gd_b = ts._resolve_git_dir(self.clone_b)
        self.assertFalse(ts.run_receipt_path(gd_b, "rel-res").exists())
        self.assertFalse((self.xdg / "cache" / "worktrees" / "rel-res-e1").exists())
        st_rr = json.loads(_cli(TEAM_SCRIPT, "status", "--team-repo", str(self.clone_b), "--sync")[1])
        cl_rr = next(c for c in st_rr["claims"] if c["task_id"] == "rel-res")
        self.assertEqual(cl_rr["state"], "released")
        ts._io.atomic_write_text_durable(
            str(ts.run_receipt_path(gd_b, "rel-res")),
            json.dumps({"claim_id": cl_rr["claim_id"], "epoch": 1, "phase": "coding"}),
            mode=0o600,
        )
        rc_rs, out_rs, err_rs = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "rel-res", "--resume",
                                     "--agent-bin", str(m_fail), "--team-repo", str(self.clone_b),
                                     "--now", self.now, env_extra=self.env_run)
        self.assertEqual(rc_rs, 0, err_rs)
        self.assertEqual(json.loads(out_rs)["outcome"], "idle")
        self.assertEqual(json.loads(ts.run_receipt_path(gd_b, "rel-res").read_text())["phase"], "fenced")
        self.assertEqual(int(calls_f.read_text().strip()), 1)

        # P1-E: untracked/modified file in gate_paths stops runner with DIFF_ACK_REQUIRED before profile exec
        self._submit_task("gate-1", scope="app-core:src/gate.py")
        marker = self.root / "gate_prof_ran.flag"
        ts._io.atomic_write_text_durable(
            str(ts.verify_profiles_path(gd_b)),
            json.dumps({"schema": 1, "profiles": {"unit": {
                "argv": ["{python}", "-B", "-c", f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran')"],
                "timeout_sec": 30, "repos": ["app-core"], "gate_paths": ["src/gate.py"],
            }}}) + "\n",
            mode=0o600,
        )
        m_gt = self._make_mock_cli("m_gt.py", """
            import json, pathlib, sys
            if "--help" in sys.argv:
                print("--ignore-user-config --ignore-rules --json"); raise SystemExit(0)
            pathlib.Path("src/gate.py").write_text("g = 1\\n", encoding="utf-8")
            print(json.dumps({"swarm_status": "done"}))
        """)
        rc_gt, _, err_gt = _cli(RUNNER_SCRIPT, "run", "--agent", "codex", "--task-id", "gate-1",
                                "--agent-bin", str(m_gt), "--team-repo", str(self.clone_b),
                                "--now", self.now, env_extra=self.env_run)
        self.assertEqual(rc_gt, 3)
        self.assertIn("DIFF_ACK_REQUIRED", err_gt)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
