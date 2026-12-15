# Install: Ditto Review + full send

Two parts, about five minutes. Ditto Review reviews every pull request and approves the exact commit it checked; the `full-send` skill lets your coding agent take a change from prompt to merged PR, using that approval as the merge gate.

You can hand this file to your agent and say "set this up for owner/repo". Steps marked **(you)** need a person: they sign in or grant access.

## 1. Set up Ditto Review on a repository

You need admin access to the GitHub repository and Node.js 22 or newer.

```bash
npm install -g @heyditto/cli
heyditto login                           # (you) opens a browser to sign in or create a Ditto account
heyditto review add owner/repo --open    # replace owner/repo with your repository
```

- `review add` sets the repository up for Ditto Review. If the **Ditto Code** GitHub App is not installed on it yet, `--open` takes you to GitHub to install it **(you)**; then run the same command again.
- Verdicts are on by default: Ditto approves a clean head and requests changes on a blocking finding. full send needs them on. Check with `heyditto review repos`.
- Reviews use your Ditto workspace budget. Each review is capped at $1.00 and 30 minutes unless you pass `--budget-cents` and `--max-minutes`. See [pricing](https://heyditto.ai/pricing).
- Prefer a browser? Install the app at [github.com/apps/ditto-code](https://github.com/apps/ditto-code/installations/new) and add the repository in the [Ditto developer console](https://developer.heyditto.ai/review).

Check it works: open any pull request. Ditto posts a progress comment, then a review with findings and an `APPROVED` or `CHANGES_REQUESTED` verdict.

## 2. Install the full-send skill

```bash
npx skills add omniaura/skills --skill full-send
```

Or copy the `full-send/` folder into your agent's skills directory (for Claude Code, `~/.claude/skills/full-send/` or `.claude/skills/full-send/` in the repo).

The skill's scripts need Python 3.9+ and the [GitHub CLI](https://cli.github.com) signed in (`gh auth login`) with push access to the repository.

## 3. Check your branch rules

full send merges only through GitHub's normal path and never bypasses protection. If a ruleset on your default branch requires a human or code-owner approval, full send stops at the gate and tells you which rule blocked it. To let it merge on its own:

- Require your CI checks in the branch ruleset, so "green" means something.
- Do not require a human review on branches where you want unattended merges. Ditto Review's exact-head approval is the review gate.
- Allow at least one merge method (squash is the default the skill uses).

## 4. Run it

In your coding agent, inside the repository:

> full send: the date picker shows UTC instead of local time, fix it

The agent implements and proves the change, opens a PR with `Workflow: full-send`, works through Ditto Review's findings, and merges once Ditto approves the exact head and required checks are green. Say **full stop** instead to get the same work stopped ready for you to merge.

Check the gate yourself at any time:

```bash
python3 ~/.claude/skills/full-send/scripts/pr_gate.py owner/repo 123
```

## 5. Measure your throughput

```bash
python3 ~/.claude/skills/full-send/scripts/merge_rate.py --limit 20 --scope org:your-org
```

It prints how many full-send PRs merged with no human stepping in. Post your numbers and tag [@heydittoai](https://x.com/heydittoai).

## Using another review bot

The gate works with any bot that submits GitHub `APPROVED` reviews. Set `FULL_SEND_REVIEWER=<bot-login>` (for example `my-reviewer` for `my-reviewer[bot]`) or pass `--reviewer`. The bot must approve the exact head commit; an approval of an older commit never counts.
