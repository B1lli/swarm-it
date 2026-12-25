"""Hard sanitization gate: fail on any personal path, internal codename, private word, or secret."""

from __future__ import annotations

import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _j(*parts: str) -> str:
    return "".join(parts)


# Patterns are assembled from fragments so this test file never embeds forbidden literals.
FORBIDDEN_PATTERNS = [
    ("personal_users_path", re.compile(_j("/", "Us", "ers", "/"))),
    ("personal_home_path", re.compile(_j("/", "ho", "me", "/"))),
    ("personal_user_token", re.compile(_j(r"\b", "bil", "ly_m6", r"\b"), re.IGNORECASE)),
    ("personal_host_arch", re.compile(_j(r"\b", "arch", "linux", r"\b"), re.IGNORECASE)),
    ("internal_model_fable", re.compile(_j(r"\b", "fab", "le", r"\b"), re.IGNORECASE)),
    ("internal_model_astra", re.compile(_j(r"\b", "ast", "ra", r"\b"), re.IGNORECASE)),
    ("internal_model_sol", re.compile(_j(r"\b", "s", "ol", r"\b"), re.IGNORECASE)),
    ("internal_model_helium", re.compile(_j(r"\b", "hel", "ium", r"\b"), re.IGNORECASE)),
    ("internal_model_neon", re.compile(_j(r"\b", "ne", "on", r"\b"), re.IGNORECASE)),
    ("internal_model_carbon", re.compile(_j(r"\b", "car", "bon", r"\b"), re.IGNORECASE)),
    ("internal_model_hydrogen", re.compile(_j(r"\b", "hydr", "ogen", r"\b"), re.IGNORECASE)),
    ("internal_model_gpt6", re.compile(_j(r"\b", "gpt", "-", "6", r"\b"), re.IGNORECASE)),
    ("internal_model_opus5", re.compile(_j(r"\b", "opus", "-", "5", r"\b"), re.IGNORECASE)),
    ("internal_model_sonnet5", re.compile(_j(r"\b", "sonnet", "-", "5", r"\b"), re.IGNORECASE)),
    ("private_repo_noumi", re.compile(_j(r"\b", "nou", "mi", r"\b"), re.IGNORECASE)),
    ("private_client_kerui", re.compile(_j(r"\b", "ker", "ui", r"\b"), re.IGNORECASE)),
    ("private_client_sieyuan", re.compile(_j(r"\b", "sie", "yuan", r"\b"), re.IGNORECASE)),
    ("private_client_malindi", re.compile(_j(r"\b", "mal", "indi", r"\b"), re.IGNORECASE)),
    ("private_client_toshiba", re.compile(_j(r"\b", "tosh", "iba", r"\b"), re.IGNORECASE)),
    ("private_tool_flp", re.compile(_j(r"\b", "f", "lp", r"\b"), re.IGNORECASE)),
    ("private_tool_ego", re.compile(_j("ego", "-", "browser"), re.IGNORECASE)),
    ("private_tool_ax", re.compile(_j("chatgpt", "-", "ax"), re.IGNORECASE)),
    ("private_tool_mb", re.compile(_j("machine", "-", "board"), re.IGNORECASE)),
    ("private_tool_mbmjs", re.compile(_j("mb", r"\.", "mjs"), re.IGNORECASE)),
    ("private_tool_nomad", re.compile(_j(r"\b", "nom", "ad", r"\b"), re.IGNORECASE)),
    ("private_tool_tacit", re.compile(_j("tacit", "-", "review"), re.IGNORECASE)),
    ("private_tool_langhub", re.compile(_j(r"\b", "lang", "hub", r"\b"), re.IGNORECASE)),
    ("private_code_spd1", re.compile(_j(r"\b", "sp", "d1", r"\b"), re.IGNORECASE)),
    ("private_code_spd2", re.compile(_j(r"\b", "sp", "d2", r"\b"), re.IGNORECASE)),
    ("private_code_tsb", re.compile(_j(r"\b", "t", "sb", r"\b"), re.IGNORECASE)),
    ("secret_gho", re.compile(_j("gh", "o_[A-Za-z0-9]{10,}"))),
    ("secret_ghp", re.compile(_j("gh", "p_[A-Za-z0-9]{10,}"))),
    ("secret_gh_pat", re.compile(_j("github", "_pat_[A-Za-z0-9_]{10,}"))),
    ("secret_sk", re.compile(_j(r"\b", "s", "k-[A-Za-z0-9_-]{16,}"))),
    ("secret_akia", re.compile(_j("AK", "IA[0-9A-Z]{16}"))),
    ("secret_aiza", re.compile(_j("AI", "za[0-9A-Za-z_-]{20,}"))),
    ("secret_slack", re.compile(_j("xox", "[bpars]-[A-Za-z0-9-]{10,}"))),
    ("secret_privkey", re.compile(_j("-" * 5, "BEG", "IN ", ".*PRI", "VATE ", "KEY", "-" * 5))),
    ("email_addr", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("uuid_v4", re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")),
]


class TestPublicSanitization(unittest.TestCase):
    def test_no_forbidden_content_in_repo(self) -> None:
        violations = []
        for path in sorted(REPO_ROOT.rglob("*")):
            if ".git" in path.parts or not path.is_file():
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for label, rx in FORBIDDEN_PATTERNS:
                m = rx.search(text)
                if m:
                    line_no = text.count("\n", 0, m.start()) + 1
                    violations.append(f"{rel}:{line_no} matched [{label}]")
        self.assertEqual(violations, [], "Sanitization violations found:\n" + "\n".join(violations))

    def test_no_pycache_or_pyc_in_repo(self) -> None:
        bad = [
            p.relative_to(REPO_ROOT).as_posix()
            for p in REPO_ROOT.rglob("*")
            if ".git" not in p.parts and (p.name == "__pycache__" or p.suffix in (".pyc", ".pyo"))
        ]
        self.assertEqual(bad, [], f"Bytecode artifacts found: {bad}")


if __name__ == "__main__":
    unittest.main()
