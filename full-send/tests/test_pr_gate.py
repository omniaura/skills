"""Offline unit tests for full-send/scripts/pr_gate.py."""

import sys
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import pr_gate  # noqa: E402

SHA = "a" * 40
OLD_SHA = "b" * 40


def base_kwargs(**overrides):
    data = dict(
        pr={
            "headRefOid": SHA,
            "baseRefName": "main",
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "autoMergeRequest": None,
        },
        repo_info={
            "allow_squash_merge": True,
            "allow_merge_commit": True,
            "allow_rebase_merge": False,
            "delete_branch_on_merge": True,
        },
        rules=[
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "validate"}]},
            },
            {
                "type": "pull_request",
                "parameters": {"allowed_merge_methods": ["squash"]},
            },
        ],
        protection=None,
        check_runs=[
            {"id": 10, "name": "validate", "status": "completed", "conclusion": "success"},
        ],
        legacy_statuses=[],
        reviews=[
            {
                "user": {"login": "ditto-code[bot]"},
                "state": "APPROVED",
                "commit_id": SHA,
                "body": f"LGTM\nditto-review-verdict:v1:APPROVE:{SHA}",
            }
        ],
        comments=[],
        threads=[{"id": "t1", "isResolved": True, "isOutdated": False, "path": "a.py", "line": 1}],
        reviewer_bot="ditto-code",
    )
    data.update(overrides)
    return data


class PrGateTests(unittest.TestCase):
    def test_github_changes_requested_blocks_even_with_bot_approval(self):
        kwargs = base_kwargs()
        kwargs["pr"]["reviewDecision"] = "CHANGES_REQUESTED"
        self.assertEqual(pr_gate.evaluate_gate(**kwargs)["status"], "BLOCKED")

    def test_github_merge_state_can_prevent_readiness(self):
        for state, expected in (("BLOCKED", "BLOCKED"), ("BEHIND", "BLOCKED"),
                                ("UNKNOWN", "WAITING"), ("UNSTABLE", "WAITING")):
            kwargs = base_kwargs()
            kwargs["pr"]["mergeStateStatus"] = state
            self.assertEqual(pr_gate.evaluate_gate(**kwargs)["status"], expected)

    def test_ready_when_all_gates_pass(self):
        res = pr_gate.evaluate_gate(**base_kwargs())
        self.assertEqual(res["status"], "READY")
        self.assertEqual(res["exitCode"], 0)
        self.assertEqual(res["mergeMethods"], ["squash"])
        self.assertTrue(res["review"]["exactHeadApproved"])
        compact = pr_gate.format_compact(res)
        self.assertIn("STATUS: READY", compact)
        self.assertLess(len(compact), 1000)

    def test_old_head_approval_is_not_ready(self):
        res = pr_gate.evaluate_gate(
            **base_kwargs(
                reviews=[
                    {
                        "user": {"login": "ditto-code[bot]"},
                        "state": "APPROVED",
                        "commit_id": OLD_SHA,
                        "body": f"ditto-review-verdict:v1:APPROVE:{OLD_SHA}",
                    }
                ]
            )
        )
        self.assertEqual(res["status"], "WAITING")
        self.assertEqual(res["exitCode"], 2)
        self.assertFalse(res["review"]["exactHeadApproved"])

    def test_commented_review_is_not_approval(self):
        res = pr_gate.evaluate_gate(
            **base_kwargs(
                reviews=[
                    {
                        "user": {"login": "ditto-code[bot]"},
                        "state": "COMMENTED",
                        "commit_id": SHA,
                        "body": f"ditto-review-verdict:v1:APPROVE:{SHA}",
                    }
                ]
            )
        )
        self.assertFalse(res["review"]["exactHeadApproved"])
        self.assertEqual(res["status"], "WAITING")

    def test_later_changes_requested_supersedes_earlier_approve(self):
        res = pr_gate.evaluate_gate(
            **base_kwargs(
                reviews=[
                    {
                        "user": {"login": "ditto-code[bot]"},
                        "state": "APPROVED",
                        "commit_id": SHA,
                        "body": f"ditto-review-verdict:v1:APPROVE:{SHA}",
                    },
                    {
                        "user": {"login": "ditto-code[bot]"},
                        "state": "CHANGES_REQUESTED",
                        "commit_id": SHA,
                        "body": "Found a bug",
                    },
                ]
            )
        )
        self.assertFalse(res["review"]["exactHeadApproved"])
        self.assertEqual(res["status"], "BLOCKED")
        self.assertEqual(res["exitCode"], 1)

    def test_missing_required_context_is_waiting_not_ready(self):
        res = pr_gate.evaluate_gate(**base_kwargs(check_runs=[]))
        self.assertEqual(res["status"], "WAITING")
        self.assertEqual(res["checks"]["requiredMissing"], ["validate"])

    def test_cancelled_required_check_is_waiting_not_failed(self):
        res = pr_gate.evaluate_gate(
            **base_kwargs(
                check_runs=[
                    {"id": 10, "name": "validate", "status": "completed", "conclusion": "cancelled"}
                ]
            )
        )
        self.assertEqual(res["status"], "WAITING")
        self.assertEqual(res["checks"]["requiredFailed"], [])
        self.assertEqual(res["checks"]["requiredPending"], ["validate(cancelled)"])

    def test_unresolved_thread_blocks_even_when_approved(self):
        res = pr_gate.evaluate_gate(
            **base_kwargs(
                threads=[
                    {
                        "id": "t2",
                        "isResolved": False,
                        "isOutdated": False,
                        "path": "pkg/foo.go",
                        "line": 42,
                        "comments": {"nodes": [{"author": {"login": "ditto-code"}}]},
                    }
                ]
            )
        )
        self.assertEqual(res["status"], "BLOCKED")
        self.assertEqual(res["threads"]["unresolvedCount"], 1)
        self.assertEqual(res["threads"]["unresolved"][0]["loc"], "pkg/foo.go:42")

    def test_in_progress_placeholder_comment_marks_waiting(self):
        res = pr_gate.evaluate_gate(
            **base_kwargs(
                reviews=[],
                comments=[
                    {
                        "user": {"login": "ditto-code[bot]"},
                        "body": f"### ⏳ Ditto is reviewing `{SHA[:7]}`",
                    }
                ],
            )
        )
        self.assertEqual(res["status"], "WAITING")
        self.assertTrue(res["review"]["inProgress"])

    def test_latest_progress_for_current_head_wins(self):
        bot = {"login": "ditto-code[bot]"}
        comments = [
            {"user": bot, "body": f"Ditto is reviewing {SHA[:7]}"},
            {"user": bot, "body": "Ditto reviewed deadbee"},
        ]
        def running():
            return pr_gate.evaluate_gate(**base_kwargs(reviews=[], comments=comments))["review"]["inProgress"]

        self.assertTrue(running())
        comments.append({"user": bot, "body": f"Ditto reviewed {SHA[:7]}"})
        self.assertFalse(running())

    def test_legacy_status_satisfies_required_context(self):
        res = pr_gate.evaluate_gate(
            **base_kwargs(
                check_runs=[],
                legacy_statuses=[{"id": 5, "context": "validate", "state": "success"}],
            )
        )
        self.assertEqual(res["status"], "READY")
        self.assertEqual(res["checks"]["requiredPassed"], ["validate"])

    def test_later_commented_review_does_not_hide_changes_requested(self):
        res = pr_gate.evaluate_gate(
            **base_kwargs(
                reviews=[
                    {
                        "user": {"login": "ditto-code[bot]"},
                        "state": "CHANGES_REQUESTED",
                        "commit_id": SHA,
                        "body": "Fix bug",
                    },
                    {
                        "user": {"login": "ditto-code[bot]"},
                        "state": "COMMENTED",
                        "commit_id": SHA,
                        "body": "Follow-up summary",
                    },
                ]
            )
        )
        self.assertEqual(res["status"], "BLOCKED")
        self.assertEqual(res["exitCode"], 1)

    def test_empty_merge_method_intersection_is_not_restored(self):
        res = pr_gate.evaluate_gate(
            **base_kwargs(
                repo_info={"allow_squash_merge": True, "allow_merge_commit": False, "allow_rebase_merge": False},
                rules=[{"type": "pull_request", "parameters": {"allowed_merge_methods": ["merge"]}}],
            )
        )
        self.assertEqual(res["mergeMethods"], [])

    def test_only_explicit_unprotected_branch_is_absent(self):
        from unittest import mock

        with mock.patch.object(pr_gate, "run_gh") as run:
            run.return_value = (404, "", "gh: Branch not protected (HTTP 404)")
            self.assertIsNone(pr_gate.gh_json(["api", "protection"], allow_404=True))
            run.return_value = (404, '{"message":"Not Found"}', "gh: Not Found (HTTP 404)")
            with self.assertRaises(RuntimeError):
                pr_gate.gh_json(["api", "protection"], allow_404=True)
            run.return_value = (404, '{"message":"Branch not protected"}', "gh: Branch not protected (HTTP 404)")
            self.assertIsNone(pr_gate.gh_json(["api", "protection"], allow_404=True))
            with self.assertRaises(RuntimeError):
                pr_gate.gh_json(["api", "rules"])

    def test_run_gh_allow_404_requires_http_404(self):
        from unittest import mock

        with mock.patch.object(
            pr_gate.subprocess,
            "run",
            return_value=mock.Mock(returncode=1, stdout="", stderr="gh: error 40404 rate limited"),
        ):
            code, _, _ = pr_gate.run_gh(["api", "repos/x/y"], allow_404=True)
        self.assertEqual(code, 1)

        with mock.patch.object(
            pr_gate.subprocess,
            "run",
            return_value=mock.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)"),
        ):
            code, _, _ = pr_gate.run_gh(["api", "repos/x/y"], allow_404=True)
        self.assertEqual(code, 404)

    def test_other_reviewer_needs_exact_head_commit_not_ditto_token(self):
        def review(commit):
            return [{"user": {"login": "acme-review[bot]"}, "state": "APPROVED", "commit_id": commit, "body": "LGTM"}]

        ready = pr_gate.evaluate_gate(**base_kwargs(reviews=review(SHA), reviewer_bot="acme-review"))
        self.assertEqual(ready["status"], "READY")
        self.assertEqual(ready["review"]["reviewer"], "acme-review")
        stale = pr_gate.evaluate_gate(**base_kwargs(reviews=review(OLD_SHA), reviewer_bot="acme-review"))
        self.assertFalse(stale["review"]["exactHeadApproved"])

    def test_ditto_approval_without_signed_verdict_is_not_ready(self):
        reviews = [{"user": {"login": "ditto-code[bot]"}, "state": "APPROVED", "commit_id": SHA, "body": "LGTM"}]
        res = pr_gate.evaluate_gate(**base_kwargs(reviews=reviews, reviewer_bot="ditto-code"))
        self.assertFalse(res["review"]["exactHeadApproved"])

    def test_another_bots_approval_does_not_count(self):
        res = pr_gate.evaluate_gate(**base_kwargs(reviewer_bot="acme-review"))
        self.assertFalse(res["review"]["exactHeadApproved"])

    def test_unrelated_check_with_reviewer_prefix_is_not_review_progress(self):
        runs = [
            {"id": 10, "name": "validate", "status": "completed", "conclusion": "success"},
            {"id": 11, "name": "ditto-build", "status": "in_progress", "conclusion": None},
        ]
        res = pr_gate.evaluate_gate(**base_kwargs(reviews=[], check_runs=runs))
        self.assertFalse(res["review"]["inProgress"])

    def test_running_ditto_review_check_is_review_progress(self):
        runs = [
            {"id": 10, "name": "validate", "status": "completed", "conclusion": "success"},
            {"id": 11, "name": "Ditto Review", "status": "in_progress", "conclusion": None},
        ]
        res = pr_gate.evaluate_gate(**base_kwargs(reviews=[], check_runs=runs))
        self.assertTrue(res["review"]["inProgress"])

    def test_usage_error_is_not_the_waiting_code(self):
        with mock.patch("sys.stderr"):
            self.assertEqual(pr_gate.main(["acme/api", "not-a-number"]), pr_gate.EXIT_USAGE)
            self.assertNotEqual(pr_gate.main([]), 2)

    def test_comment_pages_reads_only_the_newest_two(self):
        self.assertEqual(pr_gate.comment_pages(0), [1])
        self.assertEqual(pr_gate.comment_pages(100), [1])
        self.assertEqual(pr_gate.comment_pages(101), [1, 2])
        self.assertEqual(pr_gate.comment_pages(2500), [24, 25])


if __name__ == "__main__":
    unittest.main()
