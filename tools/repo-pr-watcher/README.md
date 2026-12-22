# repo-pr-watcher

Runs `/personal:repo-pr-approve` on a schedule (macOS launchd), only when
the org has new review activity (see Pre-check), **fully unattended**: it posts real GitHub approvals and comments, and Slack DMs to
PR authors, with no human confirmation. That's the point of it — install it
only if that's what you want. It is not part of the plugin and does nothing
until you run `install.sh`.

Each run reviews PRs in an isolated `git worktree` per repo, never in your
own checkouts, and shares the skill's concurrency lock
(`~/.claude/repo-pr-approve.lock.d`): a manual `/personal:repo-pr-approve`
in progress blocks the next scheduled tick, and vice versa.

## Configure

Run `/personal:init-personal-skills` and say yes to the PR watcher step, or
edit the `## repo-* skills` section of `~/.claude/CLAUDE.md` yourself:

| Key | Default | Meaning |
|---|---|---|
| `GitHub org` | — | Org whose notifications the pre-check looks at; empty = no pre-check |
| `Local workspace` | — (required) | Folder the run starts in; repos are cloned under it |
| `Slack channel ID` | empty | Company-specific channel for the run summary; empty = no summary |
| `GitHub-only repos` | empty | Comma-separated repo names whose PR authors get no Slack DM; the GitHub post is the only notice. The run summary still lists them |
| `PR watcher window` | empty = any time | Active hours, e.g. `15:00-02:00` (may wrap past midnight) |
| `PR watcher timezone` | system local | IANA name for the window, e.g. `Europe/Berlin` |
| `PR watcher interval` | `30m` | How often launchd fires: `10m`, `30m`, `1h`, `600s` |
| `PR watcher precheck` | `on` | `off` = start a full review run on every tick |
| `PR watcher max skip` | `6h` | Longest gap between full runs, whatever the pre-check says |

Environment variables override the file: `REPO_WATCHER_ORG`,
`REPO_WATCHER_WORKSPACE`, `REPO_WATCHER_SLACK_CHANNEL`, `REPO_WATCHER_WINDOW`,
`REPO_WATCHER_TZ`, `REPO_WATCHER_INTERVAL`, `REPO_WATCHER_PRECHECK`,
`REPO_WATCHER_MAX_SKIP`, `REPO_WATCHER_GITHUB_ONLY`.

Which PRs a run reviews comes from the skill's own keys: an empty
`Promotion repos` means no sweep of open PRs into the main branch — only
review requests and PRs you already commented on.

Window, timezone, workspace, Slack channel and GitHub-only repos are read fresh on every run.
The interval is baked into the launchd job: rerun `install.sh` after
changing it.

## Pre-check: skip ticks with nothing new

Before starting Claude, each tick asks GitHub (read-only, no Claude, a
second or two) whether anything happened in `GitHub org` since the last
successful full run:

```
gh api notifications --paginate -X GET -f all=true -f since=<last full run>
  keep: repo owner == <GitHub org>, reason in review_requested, mention,
        team_mention, assign, comment
```

`author` (activity on your own PRs) is left out on purpose: `repo-pr-approve`
always skips your own PRs, so it could only start runs that never act.

- Something found → full `/personal:repo-pr-approve` run, as before.
- Nothing found → the tick is skipped and logged (`no new <org> activity since …`).
- `all=true` counts notifications you already read on github.com, so
  reading one never makes the watcher skip a review. Nothing is marked read.
- A full run still happens when the last one is older than
  `PR watcher max skip` — some PRs the skill must review (e.g. release →
  main promotions) don't always notify you.
- It fails open: no org configured, no previous run, or any `gh`/API error
  means a full run.
- The last full run's start time is saved in
  `~/.claude/repo-pr-watcher.last-run`, only when the run exits 0 — a
  failed or timed-out run is retried on the next tick. Delete the file to
  force a full run.

The `gh-notifications` skill shows the same notifications as a digest
when you want to look yourself.

## Authentication

A scheduled run is headless, and a normal `claude auth login` session
expires after a while and can't be renewed without you. When it does, every
run fails with `Failed to authenticate`. Use a long-lived (1-year) token:

```bash
claude setup-token                                                        # prints the token once
security add-generic-password -U -a "$USER" -s claude-pr-watcher-token -w  # paste it (twice)
```

Each run passes `CLAUDE_CODE_OAUTH_TOKEN` to `claude`: from the environment
if set, otherwise from that Keychain item. The token never goes into the
plist or the logs. `--dry-run` shows which source it found (`claude token:`).

If a run still fails to sign in, the log says so with an `ERROR` line and
macOS shows a notification, at most once a day
(`~/.claude/repo-pr-watcher.auth-alerted`). Revoke tokens at
https://claude.ai/settings/claude-code; after a new `setup-token`, rerun the
`security` line above (`-U` replaces the old item).

## Slack messages without a Slack connector

A `setup-token` token can't load claude.ai connectors, so a scheduled run
usually has no Slack. Slack's own MCP server (`mcp.slack.com`) needs a
pre-registered Slack app, so `claude mcp add` alone doesn't help either.

The run then sends no Slack message. It prints one line per message it
could not send. The watcher logs each as a `WARNING`:

```
Slack message not sent (no Slack connector): <GitHub login or channel ID> | <repo#number> | <message>
```

saves it to `~/.claude/repo-pr-watcher.pending-dms.jsonl`, and shows one
macOS notification. To send them, run `/personal:send-pending-dms` in a
Claude session that has Slack (e.g. the desktop app): it shows the drafts,
sends after your OK, and marks each one sent or dropped. Set Script Editor's
notification style to **Alerts** (System Settings → Notifications) so the
notification stays until you dismiss it.

## Review requests from Slack DMs

Colleagues often ask for a review in Slack instead of on GitHub: in a DM, or
by @-mentioning you with a PR link in a channel, group DM or thread. The
`slack-review-requests` skill, run as a Claude desktop-app scheduled task
(those runs have the Slack connector), reads new DMs and messages that
@-mention you in channels you're a member of (that search runs at most once
per `Slack mention interval`, default `1h`), and queues each
requested PR in `~/.claude/repo-pr-watcher.slack-requests.jsonl`. It queues
a PR only if the sender's email domain is in `Slack requester domains`
(`## repo-* skills` in `~/.claude/CLAUDE.md`; empty turns this off), and the PR is
open, not yours, not a release promotion PR, and in a repo cloned in the
workspace.

On each tick the watcher reads that queue. If any PRs are queued, it runs
without the pre-check and passes them to `repo-pr-approve` as explicit
targets, which are reviewed even with no GitHub review request. The run
ends with one `SLACK_RESULT: <id> | <verdict> | <detail>` line per target,
and the watcher records each result in the queue. The skill's next run
replies in the request's thread, in the requester's language. PRs in
`GitHub-only repos` are reviewed too, but get only the 👀, no Slack reply.

A request that doesn't get a result after 3 runs is reported as failed.

Set up the scheduled task in the desktop app: Scheduled → New task, prompt
`/personal:slack-review-requests`, every 15 minutes inside the watcher
window. Press "Run now" once and approve its tools, so later runs don't
stop to ask. For the skill's Bash commands, add these rules to `permissions.allow`
in `~/.claude/settings.json` (use your own home directory; the `*` also
covers later plugin versions):

```json
"Bash(python3 /Users/<you>/.claude/plugins/cache/vpplatonov-skills/personal/*)",
"Bash(date +%s)",
"Bash(gh api users/*)"
```

While a run waits for an answer, the later ones are skipped.

The task posts without asking: the 👀 reaction, the thread replies, and the
author DMs the watcher could not send.

## Install / uninstall

```bash
./install.sh      # validates config (dry run), renders the plist, loads it
./uninstall.sh    # unloads and removes it; logs are kept
```

Check it's loaded: `launchctl list | grep local.repo-pr-watcher`

## Try it safely

```bash
./run_pr_approve.py --dry-run
```

Prints the resolved config, whether now is inside the window, the lock
state, the pre-check decision (and why), and whether the workspace and
`claude` are found — without invoking
`claude`. Running the script with no arguments does a real run.

## Logs

`~/Library/Logs/repo-pr-watcher/`: one `YYYY-MM-DD.log` per day (window
checks, skips, full `claude` output) plus `launchd.out.log` /
`launchd.err.log`. They contain PR titles and review text from your org —
they live outside this repo on purpose; never commit them.

## What a run does

```
claude -p --dangerously-skip-permissions --append-system-prompt "<directive>" /personal:repo-pr-approve
```

started in `Local workspace`. The appended directive, for this run only:

1. Posts each verdict (comment or approval) without waiting for a go-ahead.
2. Uses an isolated worktree per PR; never touches your checkouts.
3. Sends each PR author their Slack DM when something posts, and — only if
   `Slack channel ID` is set and at least one PR got an action — one run
   summary to that channel.

On Linux, run the same script from cron instead of launchd.
