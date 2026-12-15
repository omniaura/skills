#!/usr/bin/env python3
"""Compact, paginated PR merge-gate check for the full-send skill.

One deterministic call replaces 6-8 separate `gh pr view` / `gh pr checks` /
`gh api --paginate` / ruleset / GraphQL thread calls and prints a short
verdict, so an agent can babysit a pull request without flooding its context.

Usage:
    python3 pr_gate.py <owner/repo> <pr-number> [--json] [--reviewer ditto-code]

The reviewer is the review bot whose approval of the exact head SHA is the
merge gate. Default: $FULL_SEND_REVIEWER, else `ditto-code` (Ditto Review).
For Ditto Review the approval must also carry its signed verdict line
`ditto-review-verdict:v1:APPROVE:<head sha>`. Any other reviewer must submit
an APPROVED review whose commit_id is the head SHA.

Exit codes:
    0  READY   (exact-head reviewer APPROVED, required checks green, 0 unresolved threads, OPEN & MERGEABLE)
    2  WAITING (non-terminal checks, review still running or missing, or mergeable=UNKNOWN)
    1  BLOCKED (failed required check, unresolved threads, CHANGES_REQUESTED, draft, conflicting, closed/merged, or API error)
   64  usage error (bad arguments)

Requires the GitHub CLI (`gh`), signed in with read access to the repository.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
from typing import Any

GREEN_CONCLUSIONS = {"success", "skipped", "neutral"}
FAILURE_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure", "stale"}
EXIT_USAGE = 64
DITTO_REVIEWER = "ditto-code"
DEFAULT_REVIEWER = os.environ.get("FULL_SEND_REVIEWER") or DITTO_REVIEWER

THREADS_QUERY = """
query($owner: String!, $repo: String!, $pr: Int!, $endCursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      reviewThreads(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          isOutdated
          path
          line
          comments(first: 1) {
            nodes { author { login } }
          }
        }
      }
    }
  }
}
""".strip()


def run_gh(args: list[str], *, allow_404: bool = False) -> tuple[int, str, str]:
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=90)
    if proc.returncode != 0 and allow_404 and re.search(r"\bHTTP 404\b", proc.stderr):
        return 404, proc.stdout, proc.stderr
    return proc.returncode, proc.stdout, proc.stderr


def gh_json(args: list[str], *, allow_404: bool = False) -> Any:
    code, out, err = run_gh(args, allow_404=allow_404)
    if code == 404 and allow_404:
        # Only the explicit unprotected-branch response proves absence.
        # GitHub can hide inaccessible resources behind a generic 404.
        if not out.strip() and err.strip() == "gh: Branch not protected (HTTP 404)":
            return None
        if json.loads(out or "{}").get("message") == "Branch not protected":
            return None
    if code != 0:
        raise RuntimeError(f"gh {' '.join(args[:4])} failed ({code}): {err.strip()[:240]}")
    return json.loads(out)


def parse_slurp_pages(text: str) -> list[Any]:
    data = json.loads(text)
    return data if isinstance(data, list) else [data]


COMMENT_PAGE_SIZE = 100


def comment_pages(count: int, page_size: int = COMMENT_PAGE_SIZE) -> list[int]:
    """The last two page numbers (oldest first) holding the newest comments."""
    last = max(1, -(-count // page_size))
    return [page for page in (last - 1, last) if page >= 1]


def bot_matches(login: str, bot_prefix: str) -> bool:
    norm = (login or "").lower().removesuffix("[bot]")
    return norm == bot_prefix.lower().removesuffix("[bot]")


def evaluate_gate(
    *,
    pr: dict[str, Any],
    repo_info: dict[str, Any],
    rules: list[dict[str, Any]],
    protection: dict[str, Any] | None,
    check_runs: list[dict[str, Any]],
    legacy_statuses: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    threads: list[dict[str, Any]],
    reviewer_bot: str = DEFAULT_REVIEWER,
) -> dict[str, Any]:
    sha = pr.get("headRefOid") or ""
    base = pr.get("baseRefName") or ""
    state = pr.get("state") or "UNKNOWN"
    is_draft = bool(pr.get("isDraft"))
    mergeable = pr.get("mergeable") or "UNKNOWN"
    merge_state = pr.get("mergeStateStatus") or "UNKNOWN"
    auto_merge = pr.get("autoMergeRequest") is not None

    # Required contexts from live rulesets + classic protection
    req_contexts: set[str] = set()
    for rule in rules or []:
        if rule.get("type") == "required_status_checks":
            params = rule.get("parameters") or {}
            for item in params.get("required_status_checks") or []:
                ctx = item.get("context")
                if ctx:
                    req_contexts.add(ctx)
    if isinstance(protection, dict):
        rsc = protection.get("required_status_checks") or {}
        for ctx in rsc.get("contexts") or []:
            req_contexts.add(ctx)
        for item in rsc.get("checks") or []:
            if item.get("context"):
                req_contexts.add(item["context"])

    # Latest check run per name (GitHub returns newest/oldest across pages; pick highest id or latest completed_at)
    latest_runs: dict[str, dict[str, Any]] = {}
    for cr in check_runs or []:
        name = cr.get("name") or ""
        if not name:
            continue
        prev = latest_runs.get(name)
        if prev is None or (cr.get("id") or 0) > (prev.get("id") or 0):
            latest_runs[name] = cr

    # Latest legacy status per context
    latest_status: dict[str, dict[str, Any]] = {}
    for st in legacy_statuses or []:
        ctx = st.get("context") or ""
        if not ctx:
            continue
        if ctx not in latest_status or (st.get("id") or 0) > (latest_status[ctx].get("id") or 0):
            latest_status[ctx] = st

    req_passed: list[str] = []
    req_pending: list[str] = []
    req_failed: list[str] = []
    req_missing: list[str] = []

    for ctx in sorted(req_contexts):
        if ctx in latest_runs:
            cr = latest_runs[ctx]
            if cr.get("status") != "completed":
                req_pending.append(f"{ctx}({cr.get('status')})")
            elif cr.get("conclusion") in GREEN_CONCLUSIONS:
                req_passed.append(ctx)
            elif cr.get("conclusion") == "cancelled":
                req_pending.append(f"{ctx}(cancelled)")
            else:
                req_failed.append(f"{ctx}({cr.get('conclusion')})")
        elif ctx in latest_status:
            st = latest_status[ctx]
            sval = (st.get("state") or "").lower()
            if sval == "success":
                req_passed.append(ctx)
            elif sval == "pending":
                req_pending.append(f"{ctx}(pending)")
            else:
                req_failed.append(f"{ctx}({sval})")
        else:
            req_missing.append(ctx)

    # Non-required check summary (still useful for diagnosing failures/pending)
    non_terminal_runs = [
        name for name, cr in sorted(latest_runs.items()) if cr.get("status") != "completed"
    ]
    failed_runs = [
        f"{name}({cr.get('conclusion')})"
        for name, cr in sorted(latest_runs.items())
        if cr.get("status") == "completed" and cr.get("conclusion") in FAILURE_CONCLUSIONS
    ]
    cancelled_runs = [
        name
        for name, cr in sorted(latest_runs.items())
        if cr.get("status") == "completed" and cr.get("conclusion") == "cancelled"
    ]

    # Exact-head reviewer verdict: must be the latest non-commented verdict on this exact SHA.
    # Ditto Review also signs its approval with a verdict line naming the SHA.
    is_ditto = bot_matches(reviewer_bot, DITTO_REVIEWER)
    verdict_token = f"ditto-review-verdict:v1:APPROVE:{sha}" if (sha and is_ditto) else ""
    bot_reviews = [
        r for r in (reviews or []) if bot_matches((r.get("user") or {}).get("login") or "", reviewer_bot)
    ]
    bot_reviews_for_sha = [
        r for r in bot_reviews
        if (r.get("commit_id") == sha) or (verdict_token and verdict_token in (r.get("body") or ""))
    ]
    latest_sha_verdict = None
    for r in bot_reviews_for_sha:
        if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest_sha_verdict = r
    exact_head_approved = bool(
        sha
        and latest_sha_verdict
        and latest_sha_verdict.get("state") == "APPROVED"
        and (
            (verdict_token in (latest_sha_verdict.get("body") or ""))
            if is_ditto
            else latest_sha_verdict.get("commit_id") == sha
        )
    )
    latest_bot_review = bot_reviews[-1] if bot_reviews else None
    latest_bot_state = latest_bot_review.get("state") if latest_bot_review else None
    latest_bot_commit = latest_bot_review.get("commit_id") if latest_bot_review else None

    # Check whether the review is currently running (⏳ placeholder on this head or active check run)
    short_sha = sha[:7] if sha else ""
    review_in_progress = False
    reviewer_name = reviewer_bot.lower().removesuffix("[bot]")
    review_run_names = {reviewer_name, reviewer_name.replace("-", " ")}
    if is_ditto:
        review_run_names.add("ditto review")
    review_run_names.discard("")
    for cr in latest_runs.values():
        run_name = (cr.get("name") or "").strip().lower()
        if run_name in review_run_names and cr.get("status") != "completed":
            review_in_progress = True
    if not exact_head_approved and not (latest_sha_verdict and latest_sha_verdict.get("state") == "CHANGES_REQUESTED"):
        for cm in reversed(comments or []):
            if bot_matches((cm.get("user") or {}).get("login") or "", reviewer_bot):
                body = cm.get("body") or ""
                if short_sha and short_sha not in body:
                    continue
                if "⏳" in body or "is reviewing" in body.lower():
                    review_in_progress = True
                break

    # Unresolved threads
    unresolved = []
    for th in threads or []:
        if not th.get("isResolved"):
            author = ""
            c_nodes = ((th.get("comments") or {}).get("nodes") or [])
            if c_nodes:
                author = ((c_nodes[0].get("author") or {}).get("login") or "")
            loc = f"{th.get('path') or '?'}:{th.get('line') or '?'}"
            unresolved.append({"id": th.get("id"), "loc": loc, "author": author, "outdated": bool(th.get("isOutdated"))})

    # Allowed merge methods (intersect repo settings with branch ruleset allowed_merge_methods when set)
    merge_methods = []
    if repo_info.get("allow_squash_merge"):
        merge_methods.append("squash")
    if repo_info.get("allow_merge_commit"):
        merge_methods.append("merge")
    if repo_info.get("allow_rebase_merge"):
        merge_methods.append("rebase")
    for rule in rules or []:
        if rule.get("type") == "pull_request":
            allowed = (rule.get("parameters") or {}).get("allowed_merge_methods")
            if isinstance(allowed, list) and allowed:
                merge_methods = [m for m in merge_methods if m in allowed]

    blockers: list[str] = []
    waiting: list[str] = []

    if state != "OPEN":
        blockers.append(f"state={state}")
    else:
        if pr.get("reviewDecision") == "CHANGES_REQUESTED":
            blockers.append("GitHub reports CHANGES_REQUESTED")
        if is_draft:
            blockers.append("PR is draft")
        if merge_state in {"BLOCKED", "DIRTY", "BEHIND", "DRAFT"}:
            blockers.append(f"mergeStateStatus={merge_state}")
        elif merge_state not in {"CLEAN", "HAS_HOOKS"}:
            waiting.append(f"mergeStateStatus={merge_state}")
        if mergeable == "CONFLICTING":
            blockers.append("mergeable=CONFLICTING")
        elif mergeable == "UNKNOWN":
            waiting.append("mergeable=UNKNOWN")

    if req_failed:
        blockers.append("failed required checks: " + ", ".join(req_failed))
    if req_pending:
        waiting.append("pending required checks: " + ", ".join(req_pending))
    if req_missing:
        waiting.append("missing required checks: " + ", ".join(req_missing))

    if unresolved:
        blockers.append(f"{len(unresolved)} unresolved review thread(s)")

    if not exact_head_approved:
        if review_in_progress:
            waiting.append(f"{reviewer_bot} review in progress for {short_sha}")
        elif latest_sha_verdict and latest_sha_verdict.get("state") == "CHANGES_REQUESTED":
            blockers.append(f"{reviewer_bot} requested changes on {short_sha}")
        else:
            waiting.append(f"awaiting exact-head {reviewer_bot} APPROVED verdict for {short_sha}")

    if blockers:
        status = "BLOCKED"
        exit_code = 1
    elif waiting:
        status = "WAITING"
        exit_code = 2
    else:
        status = "READY"
        exit_code = 0

    return {
        "status": status,
        "exitCode": exit_code,
        "headSha": sha,
        "base": base,
        "state": state,
        "isDraft": is_draft,
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "autoMerge": auto_merge,
        "mergeMethods": merge_methods,
        "deleteBranchOnMerge": repo_info.get("delete_branch_on_merge"),
        "review": {
            "reviewer": reviewer_bot,
            "exactHeadApproved": exact_head_approved,
            "inProgress": review_in_progress,
            "latestState": latest_bot_state,
            "latestCommit": latest_bot_commit,
        },
        "checks": {
            "required": sorted(req_contexts),
            "requiredPassed": req_passed,
            "requiredPending": req_pending,
            "requiredFailed": req_failed,
            "requiredMissing": req_missing,
            "totalRuns": len(latest_runs),
            "nonTerminalRuns": non_terminal_runs,
            "failedRuns": failed_runs,
            "cancelledRuns": cancelled_runs,
            "legacyStatusCount": len(latest_status),
        },
        "threads": {
            "total": len(threads or []),
            "unresolvedCount": len(unresolved),
            "unresolved": unresolved[:20],
        },
        "blockers": blockers,
        "waiting": waiting,
    }


def fetch_and_evaluate(repo: str, pr_num: int, reviewer_bot: str = DEFAULT_REVIEWER) -> dict[str, Any]:
    if "/" not in repo:
        raise ValueError(f"repo must be owner/name, got {repo!r}")
    owner, name = repo.split("/", 1)

    pr = gh_json([
        "pr", "view", str(pr_num), "--repo", repo,
        "--json", "headRefOid,baseRefName,state,isDraft,mergeable,mergeStateStatus,reviewDecision,autoMergeRequest",
    ])
    sha = pr.get("headRefOid") or ""
    base = pr.get("baseRefName") or ""
    enc_base = urllib.parse.quote(base, safe="")

    repo_info = gh_json(["api", f"repos/{repo}"])
    rules = gh_json(["api", f"repos/{repo}/rules/branches/{enc_base}"])
    protection = gh_json(["api", f"repos/{repo}/branches/{enc_base}/protection"], allow_404=True)

    # Paginated check-runs
    code, out, err = run_gh(["api", "--paginate", "--slurp", f"repos/{repo}/commits/{sha}/check-runs?per_page=100"])
    if code != 0:
        raise RuntimeError(f"check-runs query failed: {err.strip()[:240]}")
    check_runs: list[dict[str, Any]] = []
    for page in parse_slurp_pages(out):
        if isinstance(page, dict):
            check_runs.extend(page.get("check_runs") or [])

    # Paginated legacy statuses
    code, out, err = run_gh(["api", "--paginate", "--slurp", f"repos/{repo}/commits/{sha}/status?per_page=100"])
    if code != 0:
        raise RuntimeError(f"commit status query failed: {err.strip()[:240]}")
    legacy_statuses: list[dict[str, Any]] = []
    for page in parse_slurp_pages(out):
        if isinstance(page, dict):
            legacy_statuses.extend(page.get("statuses") or [])

    # Paginated PR reviews
    code, out, err = run_gh(["api", "--paginate", "--slurp", f"repos/{repo}/pulls/{pr_num}/reviews?per_page=100"])
    if code != 0:
        raise RuntimeError(f"reviews query failed: {err.strip()[:240]}")
    reviews: list[dict[str, Any]] = []
    for page in parse_slurp_pages(out):
        if isinstance(page, list):
            reviews.extend(page)

    # Recent PR issue comments (to detect an in-progress review placeholder).
    # Only the newest ones matter, and this endpoint is oldest-first with no
    # sort option, so read the last two pages instead of the whole history.
    comment_count = gh_json(["api", f"repos/{repo}/issues/{pr_num}"]).get("comments") or 0
    comments: list[dict[str, Any]] = []
    for page_num in comment_pages(int(comment_count)):
        page = gh_json(["api", f"repos/{repo}/issues/{pr_num}/comments?per_page={COMMENT_PAGE_SIZE}&page={page_num}"])
        if isinstance(page, list):
            comments.extend(page)

    # Paginated GraphQL review threads
    code, out, err = run_gh([
        "api", "graphql", "--paginate", "--slurp",
        "-f", f"query={THREADS_QUERY}",
        "-f", f"owner={owner}",
        "-f", f"repo={name}",
        "-F", f"pr={pr_num}",
    ])
    if code != 0:
        raise RuntimeError(f"reviewThreads graphql failed: {err.strip()[:240]}")
    threads: list[dict[str, Any]] = []
    pages = parse_slurp_pages(out)
    if not pages:
        raise RuntimeError("reviewThreads graphql returned no pages")
    for page in pages:
        if not isinstance(page, dict) or page.get("errors"):
            raise RuntimeError(f"reviewThreads graphql returned errors: {str((page or {}).get('errors'))[:240]}")
        pr_node = ((page.get("data") or {}).get("repository") or {}).get("pullRequest")
        if not isinstance(pr_node, dict):
            raise RuntimeError("reviewThreads graphql response missing pullRequest")
        rt = pr_node.get("reviewThreads")
        if not isinstance(rt, dict) or not isinstance(rt.get("nodes"), list):
            raise RuntimeError("reviewThreads graphql response missing reviewThreads connection")
        threads.extend(rt["nodes"])

    return evaluate_gate(
        pr=pr,
        repo_info=repo_info,
        rules=rules if isinstance(rules, list) else [],
        protection=protection if isinstance(protection, dict) else None,
        check_runs=check_runs,
        legacy_statuses=legacy_statuses,
        reviews=reviews,
        comments=comments,
        threads=threads,
        reviewer_bot=reviewer_bot,
    )


def format_compact(res: dict[str, Any]) -> str:
    dr = res["review"]
    ch = res["checks"]
    th = res["threads"]
    lines = [
        f"STATUS: {res['status']}  head={res['headSha']}  base={res['base']}  state={res['state']} draft={res['isDraft']} mergeable={res['mergeable']} autoMerge={res['autoMerge']}",
        f"MERGE:  methods={','.join(res['mergeMethods']) or 'none'}  deleteBranchOnMerge={res['deleteBranchOnMerge']}",
        f"REVIEW: reviewer={dr['reviewer']}  exactHeadApproved={dr['exactHeadApproved']}  inProgress={dr['inProgress']}  latest={dr['latestState']}@{(dr['latestCommit'] or '')[:7]}",
        f"CHECKS: required={ch['required'] or 'none'}  passed={len(ch['requiredPassed'])}  pending={ch['requiredPending']}  failed={ch['requiredFailed']}  missing={ch['requiredMissing']}  (all_runs={ch['totalRuns']}, non_terminal={len(ch['nonTerminalRuns'])}, failed_any={ch['failedRuns']}, cancelled={ch['cancelledRuns']})",
        f"THREADS: unresolved={th['unresolvedCount']}/{th['total']}" + (
            " -> " + ", ".join(f"{u['loc']}({u['author']})" for u in th["unresolved"][:8]) if th["unresolved"] else ""
        ),
    ]
    if res["blockers"]:
        lines.append("BLOCKERS: " + "; ".join(res["blockers"]))
    if res["waiting"]:
        lines.append("WAITING: " + "; ".join(res["waiting"]))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("repo", help="GitHub repository in owner/name form")
    ap.add_argument("pr", type=int, help="Pull request number")
    ap.add_argument("--json", action="store_true", help="Print compact JSON instead of 5-line text summary")
    ap.add_argument(
        "--reviewer",
        "--reviewer-bot",
        dest="reviewer_bot",
        default=DEFAULT_REVIEWER,
        help="Review bot login whose exact-head approval gates the merge (default: $FULL_SEND_REVIEWER or ditto-code)",
    )
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:
        # argparse exits 2 on a usage error, which would read as WAITING.
        return EXIT_USAGE if exc.code == 2 else int(exc.code or 0)
    try:
        res = fetch_and_evaluate(args.repo, args.pr, reviewer_bot=args.reviewer_bot)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, separators=(",", ":")))
    else:
        print(format_compact(res))
    return int(res["exitCode"])


if __name__ == "__main__":
    sys.exit(main())
