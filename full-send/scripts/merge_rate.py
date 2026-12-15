#!/usr/bin/env python3
"""Unattended-merge rate for full-send pull requests.

A run counts when the body contains both a `Workflow: full-send` line and
`Proved by:`. `Workflow: full-stop` is reported separately and is not in the
rate. The search query is the quoted phrase `"full-send"` in the body.
`gh search` splits `Proved by:` into separate words, and an unquoted
`full-send` is easy to misread as negation, so the script calls the search
API and then checks the two lines locally. The search index can lag a new
pull request, so each hit is classified from the live pull request body.
`--limit` is a count of full-send runs, oldest first (`sort=created`,
`order=asc`), not a count of search hits and not the most recent runs.
`--scope` is any GitHub search qualifier (default `author:@me`), for
example `org:acme` or `repo:acme/api`.

Human touch is a stand-in for "a person stepped in after the trigger". The
trigger time is not on the pull request. Counted as human touch:

- an issue comment, review comment, or review whose GitHub login is not the
  pull-request author and not a bot
- a commit with a GitHub login other than the author and not a bot
- a review request whose actor is a non-author, non-bot user

Commits with no GitHub login (a local agent identity) are not human touch.
Author activity is the agent babysitting and is not human touch. Bot reviews,
including review bots such as Ditto Review, are not human touch. Reverts and follow-up fix pull
requests are not detected. A failed fetch is `incomplete`. Callers that know
they did not read the whole history pass `truncated=True`, which classifies
the same way. Actor lists use `gh api --paginate --slurp` and are flattened,
so a list of page arrays and a single concatenated page both count.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter

BOT_LOGINS = frozenset({"dependabot", "github-actions", "renovate"})


def is_bot(login: str | None, user_type: str | None = None) -> bool:
    if user_type == "Bot":
        return True
    if not login:
        return False
    if login.endswith("[bot]"):
        return True
    return login.lower() in BOT_LOGINS


def workflow_mode(body: str | None) -> str | None:
    """Return the last workflow marker that is outside a markdown fence.

    A fenced example of the other mode is documentation, not the run.     Both backtick and tilde fences count. A fence records its character and
    its opening length, and it closes only on a same-character run at least
    that long with nothing else on the line. A shorter fence inside a longer
    one does not end it. When more than one plain marker remains, the last
    one is the run's marker, so
    a quoted full-stop example does not hide a later full-send line, and a
    quoted full-send example does not turn a full-stop run into a full-send.
    """
    found: list[str] = []
    for text in unfenced_lines(body):
        if not text.lower().startswith("workflow:"):
            continue
        found.append(text.split(":", 1)[1].strip().lower())
    if not found:
        return None
    return found[-1]


def unfenced_lines(body: str | None) -> list[str]:
    """Stripped lines of `body` that sit outside markdown code fences."""
    fence: tuple[str, int] | None = None
    lines: list[str] = []
    for line in (body or "").splitlines():
        text = line.strip()
        fence_char = text[0] if text else ""
        fence_length = (
            len(text) - len(text.lstrip(fence_char))
            if fence_char in {"`", "~"}
            else 0
        )
        if fence is None and fence_length >= 3:
            fence = (fence_char, fence_length)
            continue
        if fence is not None:
            if (
                fence_char == fence[0]
                and fence_length >= fence[1]
                and not text[fence_length:].strip()
            ):
                fence = None
            continue
        lines.append(text)
    return lines


def classify(
    *,
    body: str | None,
    state: str | None,
    author: str | None,
    actors: list[dict],
    truncated: bool = False,
) -> str:
    """Classify one pull request.

    `actors` entries use keys `login` and optional `type`. `state` is the
    pull-request state: MERGED, OPEN, or CLOSED.
    """
    text = body or ""
    if not any("Proved by:" in line for line in unfenced_lines(text)):
        return "not_marked"
    mode = workflow_mode(text)
    if mode == "full-stop":
        return "full_stop"
    if mode != "full-send":
        return "unmarked"
    if truncated:
        return "incomplete"
    touched = False
    for actor in actors:
        login = actor.get("login")
        if not login or login == author or is_bot(login, actor.get("type")):
            continue
        touched = True
        break
    if state == "MERGED" and not touched:
        return "merged_unattended"
    if state == "MERGED":
        return "merged_with_human_touch"
    if state == "OPEN":
        return "open"
    if state == "CLOSED":
        return "closed_unmerged"
    return "unknown"


def summarize(labels: list[str]) -> dict[str, int]:
    counts = Counter(labels)
    keys = (
        "merged_unattended",
        "merged_with_human_touch",
        "open",
        "closed_unmerged",
        "full_stop",
        "unmarked",
        "not_marked",
        "incomplete",
        "unknown",
    )
    return {key: counts.get(key, 0) for key in keys}


def rate(summary: dict[str, int]) -> str:
    numbered = (
        summary["merged_unattended"]
        + summary["merged_with_human_touch"]
        + summary["open"]
        + summary["closed_unmerged"]
        + summary["incomplete"]
        + summary["unknown"]
    )
    if numbered == 0:
        return "undefined"
    return f"{summary['merged_unattended']}/{numbered}"


def _gh_json(args: list[str]) -> object:
    proc = subprocess.run(
        ["gh", *args],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh exited {proc.returncode}")
    return json.loads(proc.stdout)


def _login(user: dict | None) -> dict:
    if not user:
        return {"login": None, "type": None}
    return {"login": user.get("login"), "type": user.get("type")}


def flatten_pages(data: object) -> list:
    """Accept one concatenated page or a slurped list of page arrays."""
    if not isinstance(data, list):
        return []
    if data and all(isinstance(page, list) for page in data):
        return [row for page in data for row in page]
    return data


def _actors_for(repo: str, number: int) -> tuple[list[dict], bool]:
    actors: list[dict] = []
    truncated = False

    def pages(path: str) -> list:
        data = _gh_json(["api", "--paginate", "--slurp", path])
        return flatten_pages(data)

    for row in pages(f"repos/{repo}/issues/{number}/comments?per_page=100"):
        actors.append(_login(row.get("user")))
    for row in pages(f"repos/{repo}/pulls/{number}/comments?per_page=100"):
        actors.append(_login(row.get("user")))
    for row in pages(f"repos/{repo}/pulls/{number}/reviews?per_page=100"):
        actors.append(_login(row.get("user")))
    for row in pages(f"repos/{repo}/pulls/{number}/commits?per_page=100"):
        actors.append(_login(row.get("author")))
    for row in pages(f"repos/{repo}/issues/{number}/timeline?per_page=100"):
        if row.get("event") != "review_requested":
            continue
        actors.append(_login(row.get("actor")))
    return actors, truncated


# Labels that are not full-send runs. `--limit` does not count them, but they
# stay in the summary. `incomplete` counts: a fetch we could not read is part
# of the cohort, not a reason to keep scanning forever.
EXCLUDED_FROM_LIMIT = frozenset({"not_marked", "unmarked", "full_stop"})
SEARCH_PAGE_SIZE = 100
SEARCH_PAGE_CAP = 10
DEFAULT_SCOPE = "author:@me"


def _search_page(page: int, scope: str = DEFAULT_SCOPE) -> list[dict]:
    """One page of pull requests, oldest first.

    `order=asc` keeps a fixed first-N baseline. Most-recent order would
    drop the earliest runs once more than `--limit` exist.
    """
    data = _gh_json(
        [
            "api",
            "-X",
            "GET",
            "search/issues",
            "-f",
            f'q={scope} is:pr "full-send" in:body',
            "-f",
            "sort=created",
            "-f",
            "order=asc",
            "-f",
            f"per_page={SEARCH_PAGE_SIZE}",
            "-f",
            f"page={page}",
        ]
    )
    if not isinstance(data, dict):
        raise RuntimeError("search did not return an object")
    batch = data.get("items") or []
    if not isinstance(batch, list):
        raise RuntimeError("search items were not a list")
    return [item for item in batch if isinstance(item, dict)]


def _repo_and_number(item: dict) -> tuple[str, int | None]:
    repository_url = item.get("repository_url") or ""
    marker = "/repos/"
    repo = repository_url.rsplit(marker, 1)[-1] if marker in repository_url else ""
    number = item.get("number")
    try:
        parsed = int(number) if number is not None else None
    except (TypeError, ValueError):
        parsed = None
    return repo, parsed


def _classify_item(item: dict) -> tuple[str, str]:
    """Classify from the live pull request, not the search-index body."""
    repo, number = _repo_and_number(item)
    url = item.get("html_url") or (f"{repo}#{number}" if repo else "unknown")
    if not repo or number is None:
        return url, "incomplete"
    try:
        pr = _gh_json(
            [
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "state,body,author",
            ]
        )
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError):
        return url, "incomplete"
    if not isinstance(pr, dict):
        return url, "incomplete"
    author = (pr.get("author") or {}).get("login")
    body = pr.get("body") or ""
    state = pr.get("state")
    preliminary = classify(body=body, state=state, author=author, actors=[])
    if preliminary in EXCLUDED_FROM_LIMIT:
        return url, preliminary
    try:
        actors, truncated = _actors_for(repo, number)
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError):
        return url, "incomplete"
    label = classify(
        body=body,
        state=state,
        author=author,
        actors=actors,
        truncated=truncated,
    )
    return url, label


def collect(limit: int, scope: str = DEFAULT_SCOPE) -> list[tuple[str, str]]:
    """Collect until `limit` full-send runs, keeping excluded hits in the rows."""
    rows: list[tuple[str, str]] = []
    countable = 0
    page = 0
    batch: list[dict] = []
    for page in range(1, SEARCH_PAGE_CAP + 1):
        if countable >= limit:
            break
        batch = _search_page(page, scope)
        for item in batch:
            url, label = _classify_item(item)
            rows.append((url, label))
            if label not in EXCLUDED_FROM_LIMIT:
                countable += 1
                if countable >= limit:
                    break
        if countable >= limit or len(batch) < SEARCH_PAGE_SIZE:
            break
    if (
        page == SEARCH_PAGE_CAP
        and countable < limit
        and len(batch) == SEARCH_PAGE_SIZE
    ):
        print(
            f"WARNING: search page cap ({SEARCH_PAGE_CAP}) reached with "
            f"{countable}/{limit} runs; cohort may be truncated",
            file=sys.stderr,
        )
    return rows


def render(rows: list[tuple[str, str]]) -> str:
    labels = [label for _, label in rows]
    summary = summarize(labels)
    full_send = (
        summary["merged_unattended"]
        + summary["merged_with_human_touch"]
        + summary["open"]
        + summary["closed_unmerged"]
        + summary["incomplete"]
        + summary["unknown"]
    )
    lines = [
        (
            f"inspected={len(rows)} full_send={full_send} "
            f"merged_unattended={summary['merged_unattended']} "
            f"merged_with_human_touch={summary['merged_with_human_touch']} "
            f"open={summary['open']} closed_unmerged={summary['closed_unmerged']} "
            f"full_stop={summary['full_stop']} unmarked={summary['unmarked']} "
            f"not_marked={summary['not_marked']} incomplete={summary['incomplete']} "
            f"unknown={summary['unknown']}"
        ),
        f"unattended_rate={rate(summary)}",
    ]
    for url, label in rows:
        if label in {"not_marked", "full_stop", "unmarked"}:
            continue
        lines.append(f"{label} {url}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument(
        "--scope",
        default=DEFAULT_SCOPE,
        help="GitHub search qualifier, e.g. org:acme or repo:acme/api (default: author:@me)",
    )
    args = parser.parse_args(argv)
    if args.limit < 1:
        print("limit must be >= 1", file=sys.stderr)
        return 2
    try:
        rows = collect(args.limit, args.scope)
    except (RuntimeError, json.JSONDecodeError, OSError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(render(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
