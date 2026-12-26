#!/usr/bin/env python3
"""Nothing private or unsafe ships in this public repo. Run: python3 .shared/test_repo_safety.py"""

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_SKILL_BYTES = 10_000  # a SKILL.md is loaded into context on every use: keep it short

# shortcut: pattern list, not a full scanner; add gitleaks if outside contributors join.
PRIVATE = {
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY",
    "Salesforce token": r"\b00D[A-Za-z0-9]{12,15}![\w.]{20,}",
    "HubSpot token": r"\bpat-[a-z]{2}\d-[0-9a-f-]{30,}",
    "GitHub token": r"\b(?:gh[pousr]_|github_pat_)\w{20,}",
    "API key": r"\bsk-[\w-]{20,}|\bAKIA[0-9A-Z]{16}\b|\bAIza[\w-]{35}|\bxox[abeprs]-[\w-]{10,}",
    "JWT": r"\beyJ[\w-]{10,}\.eyJ[\w-]{10,}",
    "hardcoded secret": r"(?i)\b(?:password|passwd|client_secret|api_key|access_token)\b[\"']?\s*[:=]\s*[\"'][^\"'\s]{12,}[\"']",
    "home folder path": r"/(?:Users|home)/[A-Za-z]\w+/",
    "US SSN": r"\b\d{3}-\d{2}-\d{4}\b",
    "phone number": r"(?<![\w.-])(?:\+1[ .-]?)?\(?[2-9]\d{2}\)?[ .-](?!555)\d{3}[ .-]\d{4}\b",
    "email address": r"\b[\w.+-]+@(?!example\.|x\.com|users\.noreply\.github\.com|noreply\.|anthropic\.com)[A-Za-z0-9-]+\.[A-Za-z]{2,}",
}
UNSAFE = {
    "eval/exec": r"(?<![\w.])(?:eval|exec)\(",
    "shell": r"shell\s*=\s*True|os\.system\(|os\.popen\(",
    "TLS checks off": r"_create_unverified_context|CERT_NONE|check_hostname\s*=\s*False",
    "CRM write": r"[\"'](?:PATCH|PUT|DELETE)[\"']",
}


def files():
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [ROOT / f for f in out.split("\0") if f and (ROOT / f).is_file()]


def hits(patterns, paths):
    """file:line and kind only: never echo the matched value into a log."""
    return [f"{p.relative_to(ROOT)}:{n} {kind}" for p in paths
            for n, line in enumerate(p.read_text(errors="replace").splitlines(), 1)
            for kind, rx in patterns.items() if re.search(rx, line)]


class RepoSafety(unittest.TestCase):
    def test_no_secrets_or_pii(self):
        self.assertEqual(hits(PRIVATE, [f for f in files() if f.name != Path(__file__).name]), [])

    def test_scanner_catches_planted_values(self):
        planted = {"Salesforce token": "00D" + "A" * 12 + "!" + "b" * 24,
                   "HubSpot token": "pat-na1-" + "0a" * 16, "GitHub token": "ghp_" + "a" * 36,
                   "email address": "jane.doe@" + "gmail.com", "phone number": "415-" + "867-5309"}
        for kind, text in planted.items():
            self.assertRegex(text, PRIVATE[kind])

    def test_scripts_stay_read_only_and_safe(self):
        self.assertEqual(hits(UNSAFE, ROOT.glob("*/scripts/*.py")), [])

    def test_shared_helpers_are_identical(self):
        for name in ("sf_common.py", "hs_common.py", "phi_guard.py"):
            copies = list(ROOT.glob(f"*/scripts/{name}")) + list(ROOT.glob(f".shared/{name}"))
            self.assertTrue(copies)
            self.assertEqual(len({p.read_bytes() for p in copies}), 1, f"{name} copies differ")

    def test_skill_files(self):
        readme = (ROOT / "README.md").read_text()
        for p in ROOT.glob("*/SKILL.md"):
            with self.subTest(skill=p.parent.name):
                text = p.read_text()
                self.assertTrue(text.startswith(f"---\nname: {p.parent.name}\ndescription: "))
                self.assertIn(f"]({p.parent.name})", readme, "not listed in README")
                self.assertLessEqual(len(text.encode()), MAX_SKILL_BYTES)


if __name__ == "__main__":
    unittest.main()
