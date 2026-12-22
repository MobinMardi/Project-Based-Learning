"""Offline regression tests for the weekly link-rot report and prune path."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import check_readme  # noqa: E402


class LinkRotReportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.results_path = self.root / "results.json"
        self.state_path = self.root / "state.json"

    @staticmethod
    def result(url, result_class, **fields):
        return {
            "url": url,
            "class": result_class,
            "status": 503,
            "section": "Examples",
            "title": "Sample entry",
            "redirect_to": None,
            "note": "server unavailable",
            **fields,
        }

    def write_inputs(self, results, state=None):
        self.results_path.write_text(
            json.dumps({"results": results}), encoding="utf-8"
        )
        if state is not None:
            self.state_path.write_text(json.dumps(state), encoding="utf-8")

    @staticmethod
    def state_for(url, failures, **fields):
        return {
            "|".join(check_readme.normalize_url(url)):
                {"consecutive_failures": failures, **fields}
        }

    def render_report(self, fix_pr_url=None):
        args = SimpleNamespace(
            results=str(self.results_path),
            state=str(self.state_path),
            fix_pr_url=fix_pr_url,
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(check_readme.cmd_report(args), 0)
        return stdout.getvalue()

    def test_single_hard_dead_and_suspect_are_unconfirmed(self):
        dead_url = "https://dead.example/"
        suspect_url = "https://suspect.example/"
        self.write_inputs(
            [self.result(dead_url, "HARD_DEAD"), self.result(suspect_url, "SUSPECT")],
            {
                **self.state_for(dead_url, 1, first_failed="2026-12-21"),
                **self.state_for(suspect_url, 1, first_failed="2026-12-21"),
            },
        )

        report = self.render_report()

        self.assertIn("## Dead links (0)", report)
        self.assertIn("## Suspect links (0)", report)
        self.assertIn("## Unconfirmed failures (2)", report)
        self.assertIn("Dead (unconfirmed)", report)
        self.assertIn("Suspect (unconfirmed)", report)
        self.assertIn(dead_url, report)
        self.assertIn(suspect_url, report)
        self.assertEqual(report.count(dead_url), 1)
        self.assertEqual(report.count(suspect_url), 1)

    def test_two_failures_remain_in_confirmed_sections_only(self):
        dead_url = "https://dead.example/"
        suspect_url = "https://suspect.example/"
        self.write_inputs(
            [self.result(dead_url, "HARD_DEAD"), self.result(suspect_url, "SUSPECT")],
            {
                **self.state_for(dead_url, 2, first_failed="2026-12-20"),
                **self.state_for(suspect_url, 3, first_failed="2026-12-19"),
            },
        )

        report = self.render_report()

        self.assertIn("## Dead links (1)", report)
        self.assertIn("## Suspect links (1)", report)
        self.assertIn("## Unconfirmed failures (0)", report)
        self.assertNotIn("Dead (unconfirmed)", report)
        self.assertNotIn("Suspect (unconfirmed)", report)
        self.assertEqual(report.count(dead_url), 1)
        self.assertEqual(report.count(suspect_url), 1)

    def test_blocked_table_escapes_every_cell(self):
        blocked = self.result(
            "https://blocked.example/a|b", "BLOCKED",
            section="Sec|tion\\@mobin\nnext", title="Ti|tle\\@name\nnext",
            note="why|not\\@here\nline", status=None,
        )
        self.write_inputs([blocked], {})

        report = self.render_report()

        self.assertIn("<summary>Blocked / unverifiable (1) -- never reported as dead</summary>", report)
        self.assertIn("Sec\\|tion\\\\@\u200bmobin next", report)
        self.assertIn("Ti\\|tle\\\\@\u200bname next", report)
        self.assertIn("https://blocked.example/a\\|b", report)
        self.assertIn("why\\|not\\\\@\u200bhere line", report)

    def test_empty_results_have_empty_sections(self):
        self.write_inputs([], {})

        report = self.render_report()

        self.assertIn("## Dead links (0)", report)
        self.assertIn("## Moved links (0)", report)
        self.assertIn("## Suspect links (0)", report)
        self.assertIn("## Unconfirmed failures (0)", report)
        self.assertIn("<summary>Blocked / unverifiable (0) -- never reported as dead</summary>", report)
        self.assertEqual(report.count("_None._"), 5)

    def test_missing_state_keeps_current_failures_unconfirmed(self):
        url = "https://newly-seen.example/"
        self.write_inputs([self.result(url, "HARD_DEAD")])

        report = self.render_report()

        self.assertIn("## Unconfirmed failures (1)", report)
        self.assertIn("Dead (unconfirmed)", report)
        self.assertNotIn("## Dead links (1)", report)

    def test_existing_moved_report_and_prune_behavior(self):
        dead_url = "https://dead.example/"
        pending_url = "https://pending.example/"
        old_url = "https://old.example/"
        new_url = "https://new.example/"
        results = [
            self.result(dead_url, "HARD_DEAD"),
            self.result(pending_url, "HARD_DEAD"),
            self.result(old_url, "OK", status=200, redirect_to=new_url),
        ]
        state = {
            **self.state_for(dead_url, 2, first_failed="2026-12-20"),
            **self.state_for(pending_url, 1, first_failed="2026-12-21"),
            **self.state_for(old_url, 0),
        }
        self.write_inputs(results, state)
        readme_path = self.root / "README.md"
        readme_path.write_text(
            "## Table of Contents\n- [Examples](#examples)\n\n"
            "## Examples\n"
            f"- [Confirmed dead]({dead_url})\n"
            f"- [Not yet confirmed]({pending_url})\n"
            f"- [Moved]({old_url})\n",
            encoding="utf-8",
        )

        report = self.render_report(fix_pr_url="https://github.com/example/pull/1")
        self.assertIn("## Dead links (1)", report)
        self.assertIn("## Moved links (1)", report)
        self.assertIn(new_url, report)
        self.assertIn("## Unconfirmed failures (1)", report)
        self.assertIn("aren't auto-fixed", report)

        args = SimpleNamespace(
            results=str(self.results_path),
            state=str(self.state_path),
            readme=str(readme_path),
            pr_body_out=None,
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(check_readme.cmd_prune(args), 0)
        prune_result = json.loads(stdout.getvalue())
        updated_readme = readme_path.read_text(encoding="utf-8")
        self.assertTrue(prune_result["changed"])
        self.assertEqual([item["url"] for item in prune_result["removals"]], [dead_url])
        self.assertNotIn(dead_url, updated_readme)
        self.assertIn(pending_url, updated_readme)
        self.assertIn(f"]({new_url})", updated_readme)


if __name__ == "__main__":
    unittest.main()
