"""Positive and negative self-tests for the repository hygiene guard.

Each negative case plants one violation class in a temporary tree and proves
the guard flags it; each positive case proves legitimate product material
(including the justified frozen training-source names and fixture logs)
passes clean.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hygiene_guard  # noqa: E402


class HygieneGuardSelfTest(unittest.TestCase):
    def _tree(self, files: list[str]) -> Path:
        tmp = Path(tempfile.mkdtemp(prefix="cg-hygiene-"))
        for rel in files:
            target = tmp / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("content\n", encoding="utf-8")
        self.addCleanup(lambda: [p.unlink() for p in tmp.rglob("*") if p.is_file()])
        return tmp

    def _vio(self, files: list[str]) -> list[str]:
        return hygiene_guard.violations(self._tree(files))

    def test_clean_product_tree_passes(self):
        files = [
            "README.md",
            "backend/src/app.py",
            "backend/tests/test_api.py",
            "backend/fixtures/trace.log",
            "ml/tests/fixtures/demo-command-capture.log",
            "ml/models/temperature-forecast-60s-demo/training-sources/W10-03-run1-normalized.csv",
            "ml/models/temperature-forecast-60s-demo/training-sources/a-w07-03-trial-2-be89bf4a-normalized.csv",
            "infra/.env.example",
            "firmware/main/cg_telemetry.c",
        ]
        self.assertEqual(self._vio(files), [])

    def test_weekly_identifier_flagged(self):
        found = self._vio(["ml/src/coldguard_ml/w14_ablation.py"])
        self.assertTrue(any("development identifier" in f for f in found), found)

    def test_member_identifier_flagged(self):
        found = self._vio(["tools/member_a_app/device.py"])
        self.assertTrue(any("development identifier" in f for f in found), found)

    def test_raw_log_outside_fixtures_flagged(self):
        found = self._vio(["build-report/20-build.log"])
        self.assertTrue(any("raw execution log" in f for f in found), found)

    def test_agent_artifact_flagged(self):
        found = self._vio(["docs/PR_BODY-draft.md", "AGENTS.md"])
        self.assertTrue(any("development artifact" in f for f in found), found)
        self.assertTrue(any("PR_BODY" in f or "AGENTS" in f for f in found), found)

    def test_credential_file_flagged(self):
        found = self._vio(["infra/.env", "infra/mosquitto/passwd"])
        self.assertTrue(any("credential-like" in f for f in found), found)

    def test_build_output_flagged(self):
        found = self._vio(["backend/__pycache__/app.cpython-312.pyc", "firmware/build/coldguard.bin"])
        self.assertTrue(any("build output" in f for f in found), found)

    def test_private_key_content_flagged(self):
        tmp = self._tree(["backend/keys/prod.py"])
        (tmp / "backend/keys/prod.py").write_text(
            "token = 'x'\n-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n",
            encoding="utf-8",
        )
        found = hygiene_guard.violations(tmp)
        self.assertTrue(any("private key material" in f for f in found), found)

    def test_fixture_log_allowed(self):
        self.assertEqual(self._vio(["ml/tests/fixtures/demo-command-capture.log"]), [])

    def test_frozen_training_source_names_allowed(self):
        self.assertEqual(
            self._vio(["ml/models/temperature-forecast-60s-demo/training-sources/W10-02-normalized.csv"]),
            [],
        )


if __name__ == "__main__":
    unittest.main()
