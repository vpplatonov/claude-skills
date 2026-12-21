---
name: send-pending-dms
description: Send the Slack messages the unattended repo-pr-watcher could not send (scheduled runs have no Slack connector) — lists them from ~/.claude/repo-pr-watcher.pending-dms.jsonl, finds each PR author's Slack account, shows the drafts, sends only after the user's OK, and marks each one sent or dropped so nothing goes out twice. Invoke when the user says "/send-pending-dms", "send the watcher's pending DMs", "send the DMs from the notification", or after a "Slack message(s) not sent" notification from repo-pr-watcher.
---

# Send the watcher's pending Slack messages

`tools/repo-pr-watcher` runs `repo-pr-approve` headless with a
`setup-token` token, which can't load claude.ai connectors, so the run
can't reach Slack. Each message it couldn't send is saved to
`~/.claude/repo-pr-watcher.pending-dms.jsonl`, and macOS shows a
notification. This skill sends them from a session that has Slack.

Helper: `scripts/pending_dms.py` in this skill's directory. Run it with
`python3`. Never edit the pending file by hand or with other tools; the
helper only appends.

## Steps

1. **List.** `python3 <skill-dir>/scripts/pending_dms.py list` prints a JSON
   array of `{id, created, recipient, pr, message}`. Empty → say "No
   pending watcher messages." and stop.
2. **Check Slack.** If no Slack tools (`slack_search_users`,
   `slack_send_message`) are available in this session, say so and stop;
   leave every entry pending.
3. **Resolve each recipient.**
   - Starts with `C`, `D` or `G` and looks like a Slack ID → channel; send to it as-is.
   - Otherwise it's a GitHub login. Get the display name with
     `gh api users/<login> --jq .name`, then `slack_search_users` with that
     name (GitHub logins and Slack names often differ; search by name).
     Exactly one plausible match → use it. None or several → list the
     candidates in step 4 and let the user pick; never guess.
   - Empty recipient (malformed line) → show the raw message, ask who it is for.
4. **Show the drafts, then wait.** One table: id, PR, Slack recipient (name
   + ID), message, age (`created`). Merge entries for the same recipient
   into one message only if the user asks. Ask: send all, send some, edit,
   or drop. Nothing is sent before an explicit OK in chat for these exact
   messages.
5. **Send** each approved message with `slack_send_message` (DM: the
   user's Slack ID as `channel_id`). After each success, run
   `pending_dms.py mark <id> sent` right away, before the next send, so a
   failure halfway never repeats one.
6. **Drop** what the user rejects: `pending_dms.py mark <id> dropped`.
   Entries the user neither approves nor rejects stay pending.
7. **Report**: each message sent with its Slack link, what was dropped, and
   what is still pending.

## Never

- Send without the user's OK on this run's drafts, even though the watcher
  itself posts to GitHub unattended.
- Send a message for a repo listed in `GitHub-only repos` in
  `~/.claude/CLAUDE.md`. The watcher shouldn't produce one; if it did,
  offer to drop it.
- Mark an entry `sent` when the send failed.
