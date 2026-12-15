"""Offline checks for the full-send unattended-merge counter."""

from pathlib import Path
import importlib.util
import io
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "merge_rate.py"


def load():
    spec = importlib.util.spec_from_file_location("merge_rate", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


merge_rate = load()


def outcome(body, state, author="agent", actors=None, truncated=False):
    return merge_rate.classify(
        body=body,
        state=state,
        author=author,
        actors=actors or [],
        truncated=truncated,
    )


class ClassifyTests(unittest.TestCase):
    def test_merged_with_no_other_human_is_unattended(self):
        body = "Workflow: full-send\nProved by: just verify-workspace\n"
        actors = [
            {"login": "agent", "type": "User"},
            {"login": "ditto-code[bot]", "type": "Bot"},
        ]
        self.assertEqual(outcome(body, "MERGED", actors=actors), "merged_unattended")

    def test_human_comment_is_touch(self):
        body = "Workflow: full-send\nProved by: saw the test pass\n"
        actors = [{"login": "octo-human", "type": "User"}]
        self.assertEqual(
            outcome(body, "MERGED", actors=actors),
            "merged_with_human_touch",
        )

    def test_commit_without_a_github_login_is_not_touch(self):
        body = "Workflow: full-send\nProved by: local check\n"
        self.assertEqual(
            outcome(body, "MERGED", actors=[{"login": None, "type": None}]),
            "merged_unattended",
        )

    def test_other_github_user_commit_is_touch(self):
        body = "Workflow: full-send\nProved by: local check\n"
        self.assertEqual(
            outcome(body, "MERGED", actors=[{"login": "someone", "type": "User"}]),
            "merged_with_human_touch",
        )

    def test_full_stop_is_excluded(self):
        body = "Workflow: full-stop\nProved by: local check\n"
        self.assertEqual(outcome(body, "OPEN"), "full_stop")

    def test_missing_workflow_line_is_unmarked(self):
        self.assertEqual(outcome("Proved by: x\n", "MERGED"), "unmarked")

    def test_missing_proof_line_is_not_marked(self):
        self.assertEqual(outcome("Workflow: full-send\n", "MERGED"), "not_marked")

    def test_open_and_closed(self):
        body = "Workflow: full-send\nProved by: x\n"
        self.assertEqual(outcome(body, "OPEN"), "open")
        self.assertEqual(outcome(body, "CLOSED"), "closed_unmerged")

    def test_truncated_history_is_not_called_unattended(self):
        body = "Workflow: full-send\nProved by: x\n"
        self.assertEqual(outcome(body, "MERGED", truncated=True), "incomplete")

    def test_bot_suffix_and_known_logins(self):
        self.assertTrue(merge_rate.is_bot("ditto-code[bot]", "Bot"))
        self.assertTrue(merge_rate.is_bot("dependabot"))
        self.assertFalse(merge_rate.is_bot("octo-human", "User"))

    def test_rate_uses_only_full_send_rows(self):
        summary = merge_rate.summarize(
            [
                "merged_unattended",
                "merged_with_human_touch",
                "full_stop",
                "not_marked",
                "open",
            ]
        )
        self.assertEqual(merge_rate.rate(summary), "1/3")
        self.assertEqual(summary["full_stop"], 1)

    def test_rate_is_undefined_when_none_match(self):
        self.assertEqual(merge_rate.rate(merge_rate.summarize(["full_stop"])), "undefined")

    def test_fenced_example_does_not_hide_the_real_marker(self):
        quoted_stop = "```\nWorkflow: full-stop\n```\nWorkflow: full-send\nProved by: x\n"
        self.assertEqual(merge_rate.workflow_mode(quoted_stop), "full-send")
        self.assertEqual(outcome(quoted_stop, "MERGED"), "merged_unattended")
        quoted_send = "```\nWorkflow: full-send\n```\nWorkflow: full-stop\nProved by: x\n"
        self.assertEqual(merge_rate.workflow_mode(quoted_send), "full-stop")
        self.assertEqual(outcome(quoted_send, "OPEN"), "full_stop")

    def test_shorter_inner_fence_does_not_close_a_longer_one(self):
        body = (
            "Workflow: full-stop\n"
            "````\n"
            "```\n"
            "Workflow: full-send\n"
            "```\n"
            "````\n"
            "Proved by: x\n"
        )
        self.assertEqual(merge_rate.workflow_mode(body), "full-stop")
        tilde = (
            "Workflow: full-stop\n"
            "~~~~\n"
            "~~~\n"
            "Workflow: full-send\n"
            "~~~\n"
            "~~~~\n"
            "Proved by: x\n"
        )
        self.assertEqual(merge_rate.workflow_mode(tilde), "full-stop")

    def test_tilde_fence_does_not_hide_the_real_marker(self):
        body = "Workflow: full-stop\n~~~\nWorkflow: full-send\n~~~\nProved by: x\n"
        self.assertEqual(merge_rate.workflow_mode(body), "full-stop")
        self.assertEqual(outcome(body, "OPEN"), "full_stop")

    def test_last_plain_marker_wins_when_both_are_present(self):
        body = "Workflow: full-stop\nWorkflow: full-send\nProved by: x\n"
        self.assertEqual(merge_rate.workflow_mode(body), "full-send")

    def test_repo_is_parsed_from_the_search_payload(self):
        repo, number = merge_rate._repo_and_number(
            {
                "repository_url": "https://api.github.com/repos/acme/api",
                "number": "12",
            }
        )
        self.assertEqual(repo, "acme/api")
        self.assertEqual(number, 12)
        self.assertEqual(merge_rate._repo_and_number({})[0], "")


class FetchTests(unittest.TestCase):
    def test_flatten_pages_accepts_both_shapes(self):
        self.assertEqual(
            merge_rate.flatten_pages([[{"n": 1}], [{"n": 2}]]),
            [{"n": 1}, {"n": 2}],
        )
        self.assertEqual(merge_rate.flatten_pages([{"n": 1}]), [{"n": 1}])
        self.assertEqual(merge_rate.flatten_pages([]), [])

    def test_actor_pages_are_slurped_and_flattened(self):
        calls = []

        def fake(args):
            calls.append(args)
            path = args[-1]
            if path.endswith("commits?per_page=100"):
                return [[{"author": {"login": "c", "type": "User"}}]]
            if path.endswith("timeline?per_page=100"):
                return [[
                    {"event": "review_requested", "actor": {"login": "d", "type": "User"}},
                ]]
            return [
                [{"user": {"login": "a", "type": "User"}}],
                [{"user": {"login": "b", "type": "User"}}],
            ]

        with mock.patch.object(merge_rate, "_gh_json", fake):
            actors, truncated = merge_rate._actors_for("o/r", 1)
        self.assertFalse(truncated)
        self.assertTrue(all("--slurp" in call for call in calls))
        self.assertEqual(
            [actor["login"] for actor in actors],
            ["a", "b", "a", "b", "a", "b", "c", "d"],
        )

    def test_limit_uses_the_live_body_and_oldest_first(self):
        original = merge_rate.SEARCH_PAGE_SIZE
        merge_rate.SEARCH_PAGE_SIZE = 2
        searches = []

        def item(number, body):
            return {
                "number": number,
                "body": body,
                "html_url": f"https://example.test/{number}",
                "repository_url": "https://api.github.com/repos/acme/api",
            }

        pages = {
            1: [
                item(1, "Workflow: full-send\n"),
                item(2, "Workflow: full-stop\nProved by: old\n"),
            ],
            2: [item(3, "nothing indexed")],
        }
        live = {
            1: ("MERGED", "Workflow: full-send\nProved by: live\n", "agent"),
            2: ("OPEN", "Workflow: full-stop\nProved by: live\n", "agent"),
            3: ("MERGED", "Workflow: full-send\nProved by: live\n", "agent"),
        }

        def fake(args):
            if args[:4] == ["api", "-X", "GET", "search/issues"]:
                self.assertIn("sort=created", args)
                self.assertIn("order=asc", args)
                self.assertNotIn("order=desc", args)
                page = int(args[args.index("page=1") if "page=1" in args else args.index("page=2")].split("=", 1)[1])
                searches.append(page)
                return {"items": pages[page]}
            if args[:2] == ["pr", "view"]:
                number = int(args[2])
                state, body, author = live[number]
                return {"state": state, "body": body, "author": {"login": author}}
            raise AssertionError(args)

        try:
            with mock.patch.object(merge_rate, "_gh_json", fake):
                with mock.patch.object(merge_rate, "_actors_for", return_value=([], False)):
                    rows = merge_rate.collect(2)
        finally:
            merge_rate.SEARCH_PAGE_SIZE = original
        self.assertEqual(searches, [1, 2])
        self.assertEqual(
            [label for _, label in rows],
            ["merged_unattended", "full_stop", "merged_unattended"],
        )

    def test_excluded_live_body_does_not_fetch_actors(self):
        def item(number):
            return {
                "number": number,
                "html_url": f"https://example.test/{number}",
                "repository_url": "https://api.github.com/repos/acme/api",
            }

        def fake(args):
            if args[:4] == ["api", "-X", "GET", "search/issues"]:
                return {"items": [item(2)]}
            if args[:2] == ["pr", "view"]:
                return {
                    "state": "OPEN",
                    "body": "Workflow: full-stop\nProved by: live\n",
                    "author": {"login": "agent"},
                }
            raise AssertionError(args)

        with mock.patch.object(merge_rate, "_gh_json", fake):
            with mock.patch.object(merge_rate, "_actors_for") as actors:
                rows = merge_rate.collect(1)
        actors.assert_not_called()
        self.assertEqual([label for _, label in rows], ["full_stop"])

    def test_page_cap_warns_only_when_the_last_page_is_full(self):
        original_size = merge_rate.SEARCH_PAGE_SIZE
        original_cap = merge_rate.SEARCH_PAGE_CAP
        merge_rate.SEARCH_PAGE_SIZE = 1
        merge_rate.SEARCH_PAGE_CAP = 1

        def item(number):
            return {
                "number": number,
                "html_url": f"https://example.test/{number}",
                "repository_url": "https://api.github.com/repos/acme/api",
            }

        def fake(args):
            if args[:4] == ["api", "-X", "GET", "search/issues"]:
                return {"items": [item(9)]}
            if args[:2] == ["pr", "view"]:
                return {
                    "state": "OPEN",
                    "body": "Workflow: full-stop\nProved by: live\n",
                    "author": {"login": "agent"},
                }
            raise AssertionError(args)

        err = io.StringIO()
        try:
            with mock.patch.object(merge_rate, "_gh_json", fake):
                with mock.patch.object(merge_rate, "_actors_for", return_value=([], False)):
                    with mock.patch("sys.stderr", err):
                        rows = merge_rate.collect(2)
        finally:
            merge_rate.SEARCH_PAGE_SIZE = original_size
            merge_rate.SEARCH_PAGE_CAP = original_cap
        self.assertEqual([label for _, label in rows], ["full_stop"])
        self.assertIn("WARNING: search page cap (1) reached with 0/2 runs", err.getvalue())

    def test_missing_gh_prints_fail_without_a_traceback(self):
        err = io.StringIO()
        with mock.patch.dict("os.environ", {"PATH": "/no/such/bin"}):
            with mock.patch("sys.stderr", err):
                code = merge_rate.main(["--limit", "1"])
        self.assertEqual(code, 1)
        text = err.getvalue()
        self.assertTrue(text.startswith("FAIL:"), text)
        self.assertNotIn("Traceback", text)

    def test_fenced_proof_marker_does_not_count(self):
        body = "Workflow: full-send\n```\nProved by: an example\n```\n"
        self.assertEqual(outcome(body, "MERGED"), "not_marked")


if __name__ == "__main__":
    unittest.main()
