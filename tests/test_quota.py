"""Tests for `agy usage --json` parsing, low-quota detection, and Markdown formatting."""

from __future__ import annotations

import json
import subprocess
import unittest

from coding_bot.quota import fetch_agy_usage, find_low_quota_buckets, format_quota_markdown


class QuotaTests(unittest.TestCase):
    def test_fetch_agy_usage_and_low_quota_detection(self) -> None:
        sample = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 0.5513,
                                    "reset_time": "2026-12-08T06:18:08Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 0.12,
                                    "reset_time": "2026-12-04T17:57:27Z",
                                },
                            ],
                        }
                    ]
                },
            },
        }

        def fake_run(cmd, **kwargs):
            self.assertEqual(cmd, ["agy", "usage", "--json"])
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(sample), stderr="")

        report = fetch_agy_usage("agy", run_cmd=fake_run)
        self.assertEqual(report.error, "")
        self.assertEqual(len(report.buckets), 2)
        self.assertEqual(report.buckets[0].remaining_pct, 55.1)
        self.assertEqual(report.buckets[1].remaining_pct, 12.0)

        low = find_low_quota_buckets(report, threshold_pct=15)
        self.assertEqual([b.bucket_id for b in low], ["gemini-5h"])

        md = format_quota_markdown(
            report,
            {"jobs": 5, "input_tokens": 10000, "output_tokens": 2000, "total_tokens": 12000},
            max_daily_jobs=50,
            warn_threshold_pct=15,
        )
        self.assertIn("`5` / `50`", md)
        self.assertIn("12,000", md)
        self.assertIn("12.0%** ⚠️", md)


if __name__ == "__main__":
    unittest.main()
