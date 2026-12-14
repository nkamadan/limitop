import io
import unittest
from datetime import datetime, timezone
from unittest import mock

from limitop import app
from limitop.providers import (H5, WEEK, Bucket, QuotaError, parse_claude, parse_claude_reset, parse_codex,
                            parse_gemini, window_label)

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)  # 10:00 in Europe/London too

CLAUDE = """You are currently using your subscription to power your Claude Code usage

Current session: 12% used · 51m of 5h · resets Dec 14, 2:30pm (Europe/London)
Current week (all models): 2% used · day 2 of 7 · resets Dec 19, 2pm (Europe/London)
Current week (Opus only): 40% used · resets Dec 19, 2pm (Europe/London)

What's contributing to your usage?
Last 24h · 65 requests · 3 sessions
  18%  Start fresh when you switch tasks · run /clear
"""

CODEX = {"rateLimits": {"limitId": "codex", "planType": "plus",
                        "primary": {"usedPercent": 22, "windowDurationMins": 300, "resetsAt": 1797260938},
                        "secondary": {"usedPercent": 3, "windowDurationMins": 10080, "resetsAt": 1797847738}}}

GEMINI = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": "2026-12-14T12:27:46Z"},
        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1, "reset_time": "2026-12-14T15:21:47Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"id": "x-weekly", "window": "weekly", "remaining_fraction": 1}]}]}}}


class Claude(unittest.TestCase):
    def test_lines(self):
        r = parse_claude(CLAUDE, NOW)
        self.assertEqual([b.label for b in r.buckets], ["5-hour", "weekly", "weekly · Opus"])
        self.assertEqual([b.used for b in r.buckets], [12, 2, 40])
        self.assertEqual(r.buckets[0].window, H5)
        self.assertEqual(r.buckets[0].resets, datetime(2026, 12, 14, 14, 30, tzinfo=timezone.utc))
        self.assertEqual(r.buckets[1].resets, datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc))

    def test_reset_forms(self):
        self.assertEqual(parse_claude_reset("resets 3pm (UTC)", NOW), datetime(2026, 12, 14, 15, tzinfo=timezone.utc))
        self.assertEqual(parse_claude_reset("resets 9am (UTC)", NOW), datetime(2026, 12, 15, 9, tzinfo=timezone.utc))
        self.assertEqual(parse_claude_reset("resets Jan 2, 9am (UTC)", NOW).year, 2027)
        self.assertEqual(parse_claude_reset("resets in 2h 5m", NOW), datetime(2026, 12, 14, 12, 5, tzinfo=timezone.utc))
        self.assertIsNone(parse_claude_reset("no reset info", NOW))
        self.assertIsNotNone(parse_claude_reset("resets Dec 19, 2pm (Not/AZone)", NOW))

    def test_no_lines(self):
        with self.assertRaises(QuotaError):
            parse_claude("something else entirely")


class Codex(unittest.TestCase):
    def test_parse(self):
        r = parse_codex(CODEX)
        self.assertEqual(r.plan, "Plus")
        self.assertEqual([(b.label, b.used, b.window) for b in r.buckets], [("5-hour", 22, H5), ("weekly", 3, WEEK)])
        self.assertEqual(r.buckets[0].resets.timestamp(), 1797260938)

    def test_api_key_login(self):
        with self.assertRaises(QuotaError):
            parse_codex({"rateLimits": {"primary": None, "secondary": None}})


class Gemini(unittest.TestCase):
    def test_parse(self):
        r = parse_gemini(GEMINI)
        self.assertEqual([(b.label, round(b.used)) for b in r.buckets], [("5-hour", 0), ("weekly", 20)])

    def test_empty(self):
        with self.assertRaises(QuotaError):
            parse_gemini({"command": {"data": {"groups": []}}})


class Render(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(window_label(H5), "5-hour")
        self.assertEqual(window_label(WEEK), "weekly")
        self.assertEqual(window_label(86400), "1-day")

    def test_bar(self):
        b = Bucket("5-hour", 50, H5, datetime.now(timezone.utc))  # window fully elapsed
        t = app.bar(b, 10).plain
        self.assertEqual(len(t), 10)
        self.assertEqual(t, "█████░░░░│")

    def test_views_render(self):
        from rich.console import Console
        con = Console(width=60, record=True, file=io.StringIO())
        src = app.Source(app.PROVIDERS[1], "codex")
        src.reading, src.at = parse_codex(CODEX), 0
        bad = app.Source(app.PROVIDERS[0], "claude")
        bad.error = "boom"
        con.print(app.view([src, bad], con, 120, live=True))
        out = con.export_text()
        self.assertIn("ChatGPT", out)
        self.assertIn("boom", out)

    def test_status_line(self):
        ok = app.Source(app.PROVIDERS[1], "codex")
        ok.reading = parse_codex(CODEX)
        claude = app.Source(app.PROVIDERS[0], "claude")
        claude.reading = parse_claude(CLAUDE, NOW)
        bad = app.Source(app.PROVIDERS[2], "agy")
        bad.error = "x"
        self.assertEqual(app.status_line([claude, ok, bad]), "Claude 12/2% · ChatGPT 22/3% · Gemini ?")

    def test_nothing_installed(self):
        with mock.patch("shutil.which", return_value=None), self.assertRaises(SystemExit):
            app.pick_sources(None, mock.Mock())


if __name__ == "__main__":
    unittest.main()
