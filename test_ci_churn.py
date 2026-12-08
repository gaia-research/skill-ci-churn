"""Offline GitHub pagination regressions; no gh credentials required."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import subprocess
import unittest
from unittest.mock import patch

import ci_churn


class GitHubPaginationTests(unittest.TestCase):
    def mock_pages(self, pages):
        return patch(
            "ci_churn.subprocess.run",
            return_value=subprocess.CompletedProcess(
                [], 0, stdout=json.dumps(pages), stderr=""
            ),
        )

    def test_array_pages_preserve_nested_values_and_brackets(self):
        pages = [
            [{"sha": "a", "commit": {"message": "fix: [nested]", "parents": []}}],
            [{"sha": "b", "commit": {"message": "feat: second page"}}],
        ]
        with self.mock_pages(pages) as run:
            rows = ci_churn._gh("repos/example/repo/pulls/1/commits")
        self.assertEqual(rows, pages[0] + pages[1])
        self.assertEqual(
            run.call_args.args[0],
            ["gh", "api", "--paginate", "--slurp",
             "repos/example/repo/pulls/1/commits"],
        )

    def test_single_object_is_not_flattened(self):
        detail = {"head": {"ref": "feature/test", "repo": {"full_name": "a/b"}}}
        with self.mock_pages([detail]):
            self.assertEqual(ci_churn._gh("repos/a/b/pulls/1"), detail)

    def test_single_array_and_empty_collection(self):
        for pages, expected in [([[{"id": 1}]], [{"id": 1}]), ([[]], []), ([], [])]:
            with self.subTest(pages=pages), self.mock_pages(pages):
                self.assertEqual(ci_churn._gh("repos/a/b/events"), expected)

    def test_pr_commits_include_later_pages(self):
        pages = [
            [{"sha": "a" * 40, "commit": {"message": "feat: first\nbody"}}],
            [{"sha": "b" * 40, "commit": {"message": "fix: second"}}],
        ]
        with self.mock_pages(pages):
            rows = ci_churn.get_pr_commits(1, "a", "b")
        self.assertEqual([row["sha"] for row in rows], ["a" * 40, "b" * 40])
        self.assertEqual(rows[0]["message"], "feat: first")
        self.assertFalse(rows[1]["replaced"])

    def test_workflow_pages_contribute_to_churn_totals(self):
        def workflow(run_id, duration):
            return {
                "id": run_id,
                "name": "CI",
                "conclusion": "success",
                "created_at": "2026-07-01T00:00:00Z",
                "run_started_at": "2026-07-01T00:00:00Z",
                "updated_at": f"2026-07-01T00:00:{duration:02d}Z",
            }

        pages = [
            {"total_count": 2, "workflow_runs": [workflow(1, 10)]},
            {"total_count": 2, "workflow_runs": [workflow(2, 20)]},
        ]
        with self.mock_pages(pages):
            runs = ci_churn.get_runs_for_sha("abc", "a", "b")
        self.assertEqual([run["run_id"] for run in runs], [1, 2])
        metrics = ci_churn.calculate_churn(
            [{"sha": "abc", "short": "abc", "message": "fix ci"}],
            {"abc": runs}, [],
        )
        self.assertEqual(metrics["avoidable_ci_s"], 30)
        self.assertEqual(metrics["avoidable_wall_s"], 20)

    def test_empty_workflow_collection(self):
        with self.mock_pages([{"total_count": 0, "workflow_runs": []}]):
            self.assertEqual(ci_churn.get_runs_for_sha("abc", "a", "b"), [])

    def test_invalid_page_shapes_raise_instead_of_dropping_data(self):
        for pages in [None, {}, [[], {}], [{}, {}]]:
            with self.subTest(pages=pages), self.mock_pages(pages):
                with self.assertRaises(RuntimeError):
                    ci_churn._gh("repos/a/b/events")
        for pages in [[{}], [{"workflow_runs": None}], [{"workflow_runs": []}, {}]]:
            with self.subTest(pages=pages), self.mock_pages(pages):
                with self.assertRaises(RuntimeError):
                    ci_churn.get_runs_for_sha("abc", "a", "b")

    def test_malformed_json_raises_api_error(self):
        with patch("ci_churn.subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, stdout="not json", stderr=""
        )):
            with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
                ci_churn._gh("repos/a/b/events")

    def test_nonzero_gh_exit_retains_error(self):
        with patch("ci_churn.subprocess.run", return_value=subprocess.CompletedProcess(
            [], 1, stdout="", stderr="rate limit exceeded"
        )):
            with self.assertRaisesRegex(RuntimeError, "rate limit exceeded"):
                ci_churn._gh("repos/a/b/events")


class CommandFailureTests(unittest.TestCase):
    def test_missing_gh_exits_one_without_traceback_or_report(self):
        out, err = StringIO(), StringIO()
        with patch("sys.argv", ["ci_churn.py", "1", "--owner", "a", "--repo", "b"]), \
             patch("ci_churn.subprocess.run", side_effect=FileNotFoundError), \
             redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as exited:
                ci_churn.main()
        self.assertEqual(exited.exception.code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("gh CLI is not installed or not authenticated", err.getvalue())

    def test_workflow_fetch_error_does_not_report_zero_usage(self):
        out, err = StringIO(), StringIO()
        commit = {"sha": "abc", "short": "abc", "message": "fix ci"}
        with patch("sys.argv", ["ci_churn.py", "1", "--owner", "a", "--repo", "b", "--json"]), \
             patch("ci_churn.subprocess.run", return_value=subprocess.CompletedProcess([], 0)), \
             patch("ci_churn.get_pr_commits", return_value=[commit]), \
             patch("ci_churn.get_force_pushed_shas", return_value=[]), \
             patch("ci_churn.get_runs_for_sha", side_effect=RuntimeError("rate limit")), \
             redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as exited:
                ci_churn.main()
        self.assertEqual(exited.exception.code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("could not fetch workflow runs for abc", err.getvalue())
        self.assertIn("rate limit", err.getvalue())


ZERO = "0" * 40


def run(created, duration=10, name="CI", conclusion="success"):
    return {"name": name, "conclusion": conclusion, "duration_s": duration,
            "created_at": created}


class ClusterRunsByRoundTests(unittest.TestCase):
    def test_groups_within_window_and_splits_beyond_it(self):
        runs = [run("2026-07-01T00:00:00Z"), run("2026-07-01T00:00:20Z"),
                run("2026-07-01T00:00:31Z"), run("2026-07-01T00:05:00Z")]
        rounds = ci_churn.cluster_runs_by_round(runs)
        # window is anchored on the first run of a round: 31s > 30s starts a new one
        self.assertEqual([len(r) for r in rounds], [2, 1, 1])

    def test_window_is_configurable_and_input_order_irrelevant(self):
        runs = [run("2026-07-01T00:00:50Z"), run("2026-07-01T00:00:00Z")]
        self.assertEqual(len(ci_churn.cluster_runs_by_round(runs, window_s=60)), 1)
        self.assertEqual(len(ci_churn.cluster_runs_by_round(runs, window_s=30)), 2)

    def test_none_timestamp_gets_its_own_round(self):
        runs = [run("2026-07-01T00:00:00Z"), run(""), run("2026-07-01T00:00:05Z")]
        rounds = ci_churn.cluster_runs_by_round(runs)
        self.assertEqual([len(r) for r in rounds], [2, 1])
        self.assertEqual(rounds[1][0]["created_at"], "")

    def test_empty(self):
        self.assertEqual(ci_churn.cluster_runs_by_round([]), [])


def fake_gh(pr_info, events, commits=None):
    """Stand-in for ci_churn._gh keyed on the API path; exceptions are raised."""
    commits = commits or {}

    def _gh(path, **kwargs):
        if path.endswith("/pulls/5"):
            result = pr_info
        elif "/events" in path:
            result = events
        elif "/git/commits/" in path:
            result = commits.get(path.rsplit("/", 1)[1], RuntimeError("404"))
        else:
            raise AssertionError(path)
        if isinstance(result, Exception):
            raise result
        return result
    return _gh


def push(before, ref="refs/heads/feat"):
    return {"type": "PushEvent", "payload": {"ref": ref, "before": before}}


PR_INFO = {"head": {"ref": "feat", "repo": {"full_name": "fork/repo"}}}


class ForcePushedShasTests(unittest.TestCase):
    def call(self, events, current=frozenset(), commits=None, pr_info=PR_INFO):
        with patch("ci_churn._gh", fake_gh(pr_info, events, commits)):
            return ci_churn.get_force_pushed_shas(5, "a", "b", set(current))

    def test_recovers_replaced_sha_and_skips_noise(self):
        old, kept, dup = "1" * 40, "2" * 40, "3" * 40
        events = [
            push(old), push(old),                       # duplicate before collapses
            push(ZERO),                                 # branch creation
            push(kept),                                 # still on the branch
            push(dup, ref="refs/heads/other"),          # different branch
            {"type": "WatchEvent", "payload": {}},
            push("4" * 40),                             # message lookup fails
        ]
        got = self.call(events, current={kept},
                        commits={old: {"message": "wip: bad push\n\nbody"}})
        self.assertEqual([c["sha"] for c in got], [old, "4" * 40])
        self.assertEqual(got[0]["message"], "wip: bad push")
        self.assertEqual(got[0]["short"], old[:9])
        self.assertTrue(all(c["replaced"] for c in got))
        self.assertIn("unavailable", got[1]["message"])

    def test_inaccessible_fork_raises_unavailable(self):
        for msg in ["gh api failed (1): gh: Not Found (HTTP 404)",
                    "gh api failed (1): gh: Resource not accessible (HTTP 403)"]:
            with self.subTest(msg=msg):
                with self.assertRaises(ci_churn.ForcePushHistoryUnavailable):
                    self.call(RuntimeError(msg))

    def test_deleted_fork_raises_unavailable(self):
        with self.assertRaises(ci_churn.ForcePushHistoryUnavailable):
            self.call([], pr_info={"head": {"ref": "feat", "repo": None}})

    def test_rate_limit_and_unexpected_errors_are_fatal_not_unavailable(self):
        for msg in ["gh api failed (1): API rate limit exceeded (HTTP 403)",
                    "gh api failed (1): secondary rate limit (HTTP 403)",
                    "gh api failed (1): HTTP 502 Bad Gateway"]:
            with self.subTest(msg=msg):
                with self.assertRaises(RuntimeError) as ctx:
                    self.call(RuntimeError(msg))
                self.assertNotIsInstance(
                    ctx.exception, ci_churn.ForcePushHistoryUnavailable)

    def test_unexpected_shapes_raise(self):
        with self.assertRaises(RuntimeError):
            self.call({"not": "a list"})
        with self.assertRaises(RuntimeError):
            self.call([], pr_info=[])


class ReplacedCommitChurnTests(unittest.TestCase):
    def test_replaced_commit_is_fully_avoidable_regardless_of_message(self):
        commits = [
            {"sha": "a", "short": "a", "message": "feat: nice", "replaced": False},
            {"sha": "b", "short": "b", "message": "feat: nice too", "replaced": True},
        ]
        runs = {"a": [run("2026-07-01T00:00:00Z", 10)],
                "b": [run("2026-07-01T00:10:00Z", 40, conclusion="failure")]}
        m = ci_churn.calculate_churn(commits, runs, [])
        self.assertEqual(m["replaced_count"], 1)
        self.assertEqual(m["avoidable_count"], 1)
        self.assertEqual(m["churn_pct"], 50.0)
        self.assertEqual(m["avoidable_ci_s"], 40)
        self.assertEqual(m["commits"][1]["label"], "replaced")
        self.assertEqual(m["commits"][0]["label"], "feature")

    def test_parallel_runs_use_clustered_wall_clock(self):
        commits = [{"sha": "a", "short": "a", "message": "fix ci"}]
        runs = {"a": [run("2026-07-01T00:00:00Z", 30), run("2026-07-01T00:00:05Z", 50)]}
        m = ci_churn.calculate_churn(commits, runs, [])
        self.assertEqual(m["avoidable_ci_s"], 80)
        self.assertEqual(m["avoidable_wall_s"], 50)


class PilotRegressions(unittest.TestCase):
    def test_explicit_labels_and_planned_work(self):
        for subject, label in [
            ("review-fix: use the existing parser", "review-fix"),
            ("REVIEW-FIX(parser)!: mention ci-fix and CodeQL", "review-fix"),
            ("ci-fix: address review findings", "ci-fix"),
            ("feat(workflows): add CodeQL coverage", "feature"),
            ("fix(parser): fix import of customer CSV rows", "feature"),
            ("docs: explain a wheel smoke test", "feature"),
            ("fix: clarify the title per review", "review-fix"),
            ("fix: repair CodeQL output", "ci-fix"),
            ("fix: tweak a label\n\nreview feedback", "feature"),
        ]:
            with self.subTest(subject=subject):
                self.assertEqual(ci_churn.classify_commit(subject), label)

    def test_failed_round_proxy_uses_only_avoidable_rounds(self):
        commits = [
            {"sha": "a", "short": "a", "message": "ci-fix: restore matrix"},
            {"sha": "b", "short": "b", "message": "review-fix: apply review"},
            {"sha": "c", "short": "c", "message": "feat: add a filter"},
        ]
        runs = {
            "a": [run("2026-07-01T00:00:00Z", 40, conclusion="failure"),
                  run("2026-07-01T00:00:03Z", 30, conclusion="timed_out")],
            "b": [run("2026-07-01T00:00:00Z", 20)],
            "c": [run("2026-07-01T00:00:00Z", 100, conclusion="failure")],
        }
        m = ci_churn.calculate_churn(commits, runs, [])
        self.assertEqual(m["failed_ci_s"], 170)
        self.assertEqual(m["avoidable_ci_s"], 90)
        self.assertEqual(m["avoidable_failed_wall_s"], 40)
        self.assertEqual(m["agent_wait_min_s"], 40)
        self.assertEqual(m["agent_wait_full_s"], 60)
        self.assertLessEqual(m["agent_wait_min_s"], m["agent_wait_full_s"])


class ForcePushMainTests(unittest.TestCase):
    def run_main(self, force_push, extra=()):
        out, err = StringIO(), StringIO()
        commit = {"sha": "abc", "short": "abc", "message": "feat: x", "replaced": False}
        with patch("sys.argv", ["ci_churn.py", "1", "--owner", "a", "--repo", "b", *extra]), \
             patch("ci_churn.subprocess.run", return_value=subprocess.CompletedProcess([], 0)), \
             patch("ci_churn.get_pr_commits", return_value=[commit]), \
             patch("ci_churn.get_force_pushed_shas", **force_push), \
             patch("ci_churn.get_runs_for_sha", return_value=[]), \
             redirect_stdout(out), redirect_stderr(err):
            code = None
            try:
                ci_churn.main()
            except SystemExit as exc:
                code = exc.code
        return code, out, err

    def test_unexpected_error_exits_two_with_no_report(self):
        code, out, err = self.run_main({"side_effect": RuntimeError("rate limit")})
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("could not fetch force-push history", err.getvalue())

    def test_inaccessible_fork_warns_and_flags_json(self):
        code, out, err = self.run_main(
            {"side_effect": ci_churn.ForcePushHistoryUnavailable("HTTP 404")},
            extra=["--json"])
        self.assertIsNone(code)
        self.assertIn("WARNING: force-push history unavailable", err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["force_push_history"], "unavailable")

    def test_inaccessible_fork_flagged_in_text_report(self):
        metrics = ci_churn.calculate_churn([], {}, [])
        metrics["force_push_history"] = "unavailable"
        self.assertIn("force_push_history: unavailable",
                      ci_churn.format_text(1, "a", "b", metrics))
        metrics["force_push_history"] = "available"
        self.assertNotIn("force_push_history",
                         ci_churn.format_text(1, "a", "b", metrics))

    def test_available_history_is_marked_available(self):
        code, out, _ = self.run_main({"return_value": []}, extra=["--json"])
        self.assertIsNone(code)
        self.assertEqual(json.loads(out.getvalue())["force_push_history"], "available")


# Redacted real API captures: gaia-research/skill-ci-churn (public), fetched
# 2026-12-06 via `gh api`. PR #10 commits (message trimmed to subject, author
# and committer personal data dropped), actions/runs for the main-branch push of
# 4f79925 (run 42298186570), and a PushEvent from /events (actor removed).
REAL_PR10_COMMITS = [
    {"sha": "5171152f9d8bfa7308bf1cb3f0c659f7edce6088",
     "commit": {"message": "feat: cluster parallel CI runs for true wall-clock churn (fixes #9)"}},
]
REAL_RUNS = {"total_count": 1, "workflow_runs": [{
    "id": 42298186570, "name": "Offline tests",
    "head_sha": "4f79925941d3d10f1b417cffc3ade93c46a1b719",
    "event": "push", "status": "completed", "conclusion": "success",
    "created_at": "2026-11-06T21:36:56Z", "run_started_at": "2026-11-06T21:36:56Z",
    "updated_at": "2026-11-06T21:37:42Z",
    "html_url": "https://github.com/gaia-research/skill-ci-churn/actions/runs/42298186570",
}]}
REAL_PUSH_EVENT = {"id": "26547126738", "type": "PushEvent", "payload": {
    "repository_id": 1293362624, "ref": "refs/heads/main",
    "head": "4f79925941d3d10f1b417cffc3ade93c46a1b719",
    "before": "3b56d05facb678f2d6a625223ac0972253c5b7b5"}}


class RealShapedFixtureTests(unittest.TestCase):
    def mock_pages(self, pages):
        return patch("ci_churn.subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, stdout=json.dumps(pages), stderr=""))

    def test_real_pr_commits_payload(self):
        with self.mock_pages([REAL_PR10_COMMITS]):
            rows = ci_churn.get_pr_commits(10, "gaia-research", "skill-ci-churn")
        self.assertEqual(rows[0]["short"], "5171152f9")
        self.assertIn("(fixes #9)", rows[0]["message"])

    def test_real_workflow_runs_payload(self):
        with self.mock_pages([REAL_RUNS]):
            runs = ci_churn.get_runs_for_sha("4f79925", "gaia-research", "skill-ci-churn")
        self.assertEqual(runs[0]["run_id"], 42298186570)
        self.assertEqual(runs[0]["duration_s"], 46)
        self.assertEqual(runs[0]["conclusion"], "success")

    def test_real_push_event_payload(self):
        pr_info = {"head": {"ref": "main", "repo": {"full_name": "gaia-research/skill-ci-churn"}}}
        with patch("ci_churn._gh", fake_gh(pr_info, [REAL_PUSH_EVENT])):
            got = ci_churn.get_force_pushed_shas(5, "a", "b", set())
        self.assertEqual(got[0]["sha"], "3b56d05facb678f2d6a625223ac0972253c5b7b5")


if __name__ == "__main__":
    unittest.main()
