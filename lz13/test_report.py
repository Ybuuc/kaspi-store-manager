"""Meaningful regression checks: period boundaries and interrupted generation."""

import io
import json
import unittest
from unittest.mock import patch
import report


class ReportTests(unittest.TestCase):
    def test_boundary_belongs_only_to_second_sprint(self):
        periods = report.windows("sprints")
        boundary = report.moment("2026-11-01T10:07:30Z")
        self.assertEqual([s <= boundary < e for _, s, e in periods], [False, True])

    def test_incomplete_response_rejected(self):
        for payload in [{"done": False}, {"done": True, "done_reason": "length"}]:
            with (
                self.subTest(payload=payload),
                patch.object(
                    report,
                    "urlopen",
                    return_value=io.BytesIO(json.dumps(payload).encode()),
                ),
            ):
                with self.assertRaises(ValueError):
                    report.summary({"count": 0, "prs": []})

    def test_completed_response_accepted(self):
        payload = {"done": True, "response": '{"summary":"Нет слияний."}'}
        with patch.object(
            report, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())
        ):
            self.assertEqual(report.summary({"count": 0, "prs": []}), payload)


if __name__ == "__main__":
    unittest.main()
