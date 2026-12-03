from __future__ import annotations

import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

from failure_diagnostics import redact_diagnostic  # noqa: E402


class FailureDiagnosticTests(unittest.TestCase):
    def test_redacts_explicit_secrets_headers_and_query_credentials(self) -> None:
        message = (
            "token=secret-query Authorization: Bearer header-secret "
            "literal-secret"
        )

        result = redact_diagnostic(
            message,
            ("literal-secret", "header-secret"),
        )

        self.assertNotIn("secret-query", result)
        self.assertNotIn("header-secret", result)
        self.assertNotIn("literal-secret", result)
        self.assertEqual(result.count("<redacted>"), 3)

    def test_diagnostic_is_single_line_and_bounded(self) -> None:
        result = redact_diagnostic("line one\n" + "x" * 100, limit=20)

        self.assertEqual(len(result), 20)
        self.assertNotIn("\n", result)
        self.assertTrue(result.endswith("…"))

if __name__ == "__main__":
    unittest.main()
