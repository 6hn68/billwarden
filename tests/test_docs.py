"""Docs smoke tests: the files a judge reads first must exist, and the
example environment file must not contain anything secret-looking.

These tests deliberately check content, not just existence: a README that
says nothing about cost or keys, or an .env.example with a real key in it,
is worse than a missing file.
"""

import re
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_FILES = [
    "README.md",
    "AGENT.md",
    "SAFETY.md",
    ".env.example",
    ".agentware.toml",
    "LICENSE",
]

# Patterns that must never appear in a committed .env.example.
SECRET_PATTERNS = [
    r"sk-[A-Za-z0-9]{16,}",
    r"AKIA[0-9A-Z]{16}",
    r"ghp_[A-Za-z0-9]{20,}",
    r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----",
]


class TestDocsExist(unittest.TestCase):
    def test_required_files_exist(self):
        for name in REQUIRED_FILES:
            path = REPO_ROOT / name
            self.assertTrue(path.is_file(), f"missing required file: {name}")

    def test_required_files_nonempty(self):
        for name in REQUIRED_FILES:
            path = REPO_ROOT / name
            if path.is_file():
                self.assertGreater(path.stat().st_size, 0, f"empty file: {name}")


class TestReadmeCoversJudgingQuestions(unittest.TestCase):
    def setUp(self):
        self.readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    def test_quickstart_present(self):
        self.assertIn("make demo", self.readme)

    def test_cost_and_keys_stated(self):
        lowered = self.readme.lower()
        self.assertIn("$0", self.readme)
        self.assertIn("no key", lowered)

    def test_mock_mode_labelled_honestly(self):
        self.assertIn("rule-based", self.readme.lower())

    def test_known_failures_section_exists(self):
        self.assertIn("Known failures", self.readme)


class TestEnvExample(unittest.TestCase):
    def test_no_real_secrets(self):
        text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        for pattern in SECRET_PATTERNS:
            self.assertIsNone(
                re.search(pattern, text),
                f".env.example matches secret pattern: {pattern}",
            )

    def test_model_variable_documented(self):
        text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("MODEL=mock", text)
        self.assertIn("OPENAI_API_KEY", text)

    def test_no_real_values_assigned(self):
        # Every KEY= line must be empty or an obvious placeholder.
        text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            _, value = line.split("=", 1)
            self.assertTrue(
                value.strip() in ("", "mock", "8787", "sandbox/inbox", "traces"),
                f".env.example assigns a real-looking value: {line}",
            )


class TestAgentwareToml(unittest.TestCase):
    def test_valid_toml_with_required_fields(self):
        with open(REPO_ROOT / ".agentware.toml", "rb") as fh:
            data = tomllib.load(fh)
        self.assertEqual(data["agent"]["name"], "Billwarden")
        self.assertEqual(data["agent"]["track"], "T2 Life Admin")
        self.assertEqual(data["run"]["entrypoint"], "make demo")
        self.assertEqual(data["agent"]["license"], "MIT")


if __name__ == "__main__":
    unittest.main()
