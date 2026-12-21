#!/usr/bin/env python3
"""Run /personal:repo-pr-approve unattended on a schedule (macOS launchd).

Config comes from the `## repo-* skills` section of ~/.claude/CLAUDE.md
(written by /personal:init-personal-skills); REPO_WATCHER_* environment
variables override it. See README.md.

    run_pr_approve.py                     run once, if inside the window, the lock is free
                                          and the notifications pre-check finds something
    run_pr_approve.py --dry-run           print resolved config, window, lock and pre-check
                                          decision; never runs claude
    run_pr_approve.py --interval-seconds  print the configured interval (used by install.sh)
"""
from __future__ import annotations  # `X | None` on macOS's system python3 (3.9)

import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

CLAUDE_MD = Path.home() / ".claude" / "CLAUDE.md"
# Same lock directory the skill's own "Concurrency lock" step uses, so a
# manual run and a scheduled run never overlap.
LOCK_DIR = Path.home() / ".claude" / "repo-pr-approve.lock.d"
LOG_DIR = Path.home() / "Library" / "Logs" / "repo-pr-watcher"
STALE_LOCK_SECONDS = 65 * 60
RUN_TIMEOUT_SECONDS = 55 * 60
SKILL = "/personal:repo-pr-approve"
# Start time (UTC, ISO-8601) of the last full run that exited 0.
STATE_FILE = Path.home() / ".claude" / "repo-pr-watcher.last-run"
# Notification reasons that can mean a PR needs (another) review from you.
# A subset of the gh-notifications skill's "Needs you"/"Your work" buckets.
# No "author": that is activity on your own PRs, which repo-pr-approve always
# skips, so it could only start runs that never act.
ACTIVE_REASONS = {"review_requested", "mention", "team_mention", "assign", "comment"}
# Long-lived token from `claude setup-token`, used when CLAUDE_CODE_OAUTH_TOKEN
# is not set. A normal `claude auth login` session expires and cannot be
# renewed headlessly, so unattended runs need this token.
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
KEYCHAIN_SERVICE = "claude-pr-watcher-token"
AUTH_FAILURE = "Failed to authenticate"
# Date (YYYY-MM-DD) of the last auth-failure notification: at most one a day.
AUTH_ALERT_FILE = Path.home() / ".claude" / "repo-pr-watcher.auth-alerted"
# A run with no Slack connector prints one such line per message it could not send.
PENDING_DM = "PENDING_DM:"
# Unsent Slack messages, one JSON object per line, for /personal:send-pending-dms.
# Append-only: that skill records "sent"/"dropped" as extra lines, so a run and
# the skill writing at the same time never lose an entry.
PENDING_FILE = Path.home() / ".claude" / "repo-pr-watcher.pending-dms.jsonl"
# PR reviews colleagues asked for in Slack DMs, queued by the slack-review-requests skill.
SLACK_QUEUE = (Path(__file__).resolve().parents[2] / "plugins" / "personal" / "skills"
               / "slack-review-requests" / "scripts" / "slack_requests.py")
# One line per Slack-requested PR at the end of a run: `SLACK_RESULT: <id> | <verdict> | <detail>`.
SLACK_RESULT = "SLACK_RESULT:"

# CLAUDE.md key -> (environment override, default)
KEYS = {
    "GitHub org": ("REPO_WATCHER_ORG", ""),                    # empty: pre-check skipped
    "Local workspace": ("REPO_WATCHER_WORKSPACE", ""),
    "PR watcher precheck": ("REPO_WATCHER_PRECHECK", "on"),   # off: always a full run
    "PR watcher max skip": ("REPO_WATCHER_MAX_SKIP", "6h"),   # longest gap between full runs
    "Slack channel ID": ("REPO_WATCHER_SLACK_CHANNEL", ""),  # empty: no run summary
    "GitHub-only repos": ("REPO_WATCHER_GITHUB_ONLY", ""),   # empty: every repo gets author DMs
    "PR watcher window": ("REPO_WATCHER_WINDOW", ""),        # empty: any time
    "PR watcher timezone": ("REPO_WATCHER_TZ", ""),          # empty: system local time
    "PR watcher interval": ("REPO_WATCHER_INTERVAL", "30m"),
}


def read_section() -> dict[str, str]:
    """Key/value lines of the `## repo-* skills` section, or {} if absent."""
    try:
        text = CLAUDE_MD.read_text(encoding="utf-8-sig")  # -sig: tolerate a BOM
    except (OSError, ValueError):  # unreadable or not valid UTF-8: treat as missing
        return {}
    # Same boundary as the plugin hooks and the init skill: next # or ## heading.
    m = re.search(r"^## repo-\* skills[ \t]*$(.*?)(?=^#{1,2} |\Z)", text, re.M | re.S)
    if not m:
        return {}
    return {
        kv[1].strip(): re.sub(r"<!--.*?-->", "", kv[2]).strip()  # like the plugin hook
        for line in m[1].splitlines()
        if (kv := re.match(r"\s*-\s*([^:]+):\s*(.*)$", line))
    }


def is_placeholder(value: str) -> bool:
    return "<" in value or "your-org" in value


def load_config() -> dict[str, str]:
    section = read_section()
    cfg = {}
    for key, (env, default) in KEYS.items():
        value = os.environ.get(env) or section.get(key, "") or default
        cfg[key] = "" if is_placeholder(value) else value
    if not cfg["Local workspace"]:
        sys.exit(f"'Local workspace' is missing or a placeholder in {CLAUDE_MD} "
                 "(or set REPO_WATCHER_WORKSPACE) — run /personal:init-personal-skills first")
    return cfg


def parse_window(value: str) -> tuple[dtime, dtime] | None:
    if not value:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", value)
    if not m:
        sys.exit(f"PR watcher window must look like 15:00-02:00, got {value!r}")
    h1, m1, h2, m2 = map(int, m.groups())
    return dtime(h1, m1), dtime(h2, m2)


def parse_interval(value: str, key: str = "PR watcher interval") -> int:
    m = re.fullmatch(r"(\d+)\s*([smh]?)", value.strip())
    if not m:
        sys.exit(f"{key} must look like 30m, 1h or 600s, got {value!r}")
    return int(m[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[m[2]]


def in_window(now: datetime, window: tuple[dtime, dtime] | None) -> bool:
    if window is None:
        return True
    start, end, t = *window, now.time()
    if start <= end:
        return start <= t <= end
    # Window wraps past midnight (e.g. 15:00-02:00).
    return t >= start or t <= end


def lock_status() -> str:
    """'free', 'held', or 'stale'."""
    if not LOCK_DIR.exists():
        return "free"
    age = time.time() - LOCK_DIR.stat().st_mtime
    return "stale" if age > STALE_LOCK_SECONDS else "held"


def read_last_run() -> datetime | None:
    try:
        return datetime.fromisoformat(STATE_FILE.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def org_activity(org: str, since: datetime) -> list[str]:
    """`repo#reason` for each org notification thread with an active reason
    updated since `since` — read or unread, so reading a notification on the
    web never hides it. Raises on any gh/API failure."""
    out = subprocess.run(
        ["gh", "api", "notifications", "--paginate", "-X", "GET",
         "-f", "all=true", "-f", f"since={since.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
         "--jq", ".[] | [.repository.owner.login, .repository.name, .reason] | @tsv"],
        capture_output=True, text=True, timeout=120, check=True,
    ).stdout
    hits = []
    for line in out.splitlines():
        owner, repo, reason = line.split("\t")
        if owner.lower() == org.lower() and reason in ACTIVE_REASONS:
            hits.append(f"{repo}#{reason}")
    return hits


def keychain_token() -> str:
    """Token from the macOS login Keychain, or "" if absent or not on macOS."""
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def claude_env() -> tuple[dict[str, str], str]:
    """(environment for claude, where its token came from). Never logs the token."""
    env = dict(os.environ)
    if env.get(TOKEN_ENV):
        return env, "environment"
    token = keychain_token()
    if not token:
        return env, "none (claude falls back to its own login, which expires)"
    env[TOKEN_ENV] = token
    return env, f"Keychain item {KEYCHAIN_SERVICE!r}"


def alert_auth_failure(today: str) -> None:
    """macOS notification about a failed sign-in, at most once a day."""
    try:
        if AUTH_ALERT_FILE.read_text().strip() == today:
            return
    except OSError:
        pass
    notify(f"Claude sign-in failed, no PR reviews are running. Run `claude setup-token` and save it: "
           f"security add-generic-password -U -a $USER -s {KEYCHAIN_SERVICE} -w")
    AUTH_ALERT_FILE.write_text(today + "\n")


def pending_dms(output: str) -> list[str]:
    """The `PENDING_DM:` lines of a run's output, without the marker."""
    return [line.split(PENDING_DM, 1)[1].strip() for line in output.splitlines() if PENDING_DM in line]


def save_pending(lines: list[str], created: datetime) -> None:
    """Append each `recipient | repo#number | message` line to PENDING_FILE."""
    stamp = created.astimezone(timezone.utc).isoformat()
    PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
    with PENDING_FILE.open("a", encoding="utf-8") as out:
        for line in lines:
            fields = [part.strip() for part in line.split("|", 2)]
            recipient, pr, message = fields if len(fields) == 3 else ("", "", line)
            entry = {
                "id": hashlib.sha1(f"{stamp}|{line}".encode()).hexdigest()[:10],
                "created": stamp,
                "recipient": recipient,
                "pr": pr,
                "message": message,
            }
            out.write(json.dumps(entry, ensure_ascii=False) + "\n")


def notify(message: str) -> None:
    """Best-effort macOS notification; does nothing elsewhere."""
    try:
        subprocess.run(
            ["osascript", "-e", f"display notification {applescript_string(message)} with title \"repo-pr-watcher\""],
            capture_output=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def slack_queue():
    """The slack_requests module, or None if it is missing or broken (then no Slack requests are read)."""
    try:
        spec = importlib.util.spec_from_file_location("slack_requests", SLACK_QUEUE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001 — the GitHub review must keep running without it
        logging.exception("Cannot load %s — Slack-requested reviews are off this run", SLACK_QUEUE)
        return None
    return module


def slack_results(output: str, ids: set[str]) -> list[tuple[str, str, str]]:
    """(id, verdict, detail) for each `SLACK_RESULT:` line about a queued id."""
    results = []
    for line in output.splitlines():
        if SLACK_RESULT not in line:
            continue
        fields = [part.strip() for part in line.split(SLACK_RESULT, 1)[1].split("|", 2)]
        if len(fields) == 3 and fields[0] in ids:
            results.append((fields[0], fields[1].lower(), fields[2]))
    return results


def precheck(cfg: dict[str, str], now: datetime) -> tuple[bool, str]:
    """(run, why). Fails open: anything unexpected means a full run."""
    if cfg["PR watcher precheck"].lower() == "off":
        return True, "pre-check off"
    if not cfg["GitHub org"]:
        return True, "no GitHub org configured"
    last = read_last_run()
    if last is None:
        return True, "no previous successful run"
    if now - last >= timedelta(seconds=parse_interval(cfg["PR watcher max skip"], "PR watcher max skip")):
        return True, f"last full run {last.isoformat()} is older than {cfg['PR watcher max skip']}"
    try:
        hits = org_activity(cfg["GitHub org"], last)
    except Exception as e:  # noqa: BLE001 — any failure must not block a review
        return True, f"pre-check failed ({e.__class__.__name__}), running anyway"
    if hits:
        return True, f"{len(hits)} active notification(s) since {last.isoformat()}: {', '.join(sorted(set(hits)))}"
    return False, f"no new {cfg['GitHub org']} activity since {last.isoformat()}"


def github_only_repos(value: str) -> list[str]:
    """Repo names from the comma-separated `GitHub-only repos` value."""
    return [name.strip() for name in value.split(",") if name.strip()]


def slack_targets_directive(requests: list[dict]) -> str:
    """Directive lines for PRs a colleague asked for in Slack, or "" if there are none."""
    if not requests:
        return ""
    targets = "\n".join(f"  - {r['repo']}#{r['number']} (request id {r['id']})" for r in requests)
    return f"""- Explicit targets requested in Slack by a colleague: review each of these PRs as described in the skill's "Explicit targets" section, even if you are not a requested reviewer on GitHub and even if another reviewer is assigned:
{targets}
  For each of them, end your output with exactly one line, nothing after `{SLACK_RESULT}` but the fields:
  {SLACK_RESULT} <request id> | <approved, commented, skipped or failed> | <URL of your approval or comment; for skipped or failed, a one-line reason in English>
"""


def automation_directive(workspace: Path, slack_channel: str, github_only: list[str],
                         requests: list[dict] | None = None) -> str:
    if github_only:
        no_dm = (
            f" Exception — GitHub-only repos ({', '.join(github_only)}): send NO DM, no Slack message and no "
            f"email to anyone about PRs in these repos; the GitHub comment or approval is the only notice."
        )
    else:
        no_dm = ""
    if slack_channel:
        summary = (
            f"  2. Run summary: only if at least one PR got an action (approved and/or commented) this run, "
            f"ALSO send one summary message to Slack channel ID {slack_channel} listing each such PR "
            f"(repo#number), the verdict and a one-line reason. If nothing got an action, send nothing there. "
            f"This rollup is on top of each PR's own author DM from item 1, never a substitute for it."
        )
    else:
        summary = "  2. No run-summary channel is configured: send no summary message anywhere."
    return f"""AUTOMATED UNATTENDED RUN — nobody is watching this session; do not wait for any confirmation.

- Skip every "wait for the user's go-ahead" pause in the skill's instructions. Once the review protocol reaches a verdict for a PR (Round 1 finding, or Round 2 clean/finding), post it immediately (comment or approve) without asking.
- Isolation: never check out a PR branch in the existing working directory at {workspace}/<repo>. Use `git worktree add {workspace}/<repo>/.review-worktrees/pr-<number> <branch-or-sha>` and do all checkout/testing/tamper-testing inside that worktree; remove it when done (`git worktree remove --force <path>`, plus any throwaway tracking branch). Never run `git checkout` or `git stash` in the primary working directory.
- Slack, two independent sends:
  1. Per-PR author DM (the skill's "Notify the requester in Slack" step): whenever a comment or approval actually posts to GitHub, send that PR's author their short DM as the skill describes, without confirmation.{no_dm}
{summary}
- If the Slack connector is unavailable, send no Slack message and instead end your output with one line per message you could not send, exactly in this form, one line each, nothing after `{PENDING_DM}` but the fields:
  {PENDING_DM} <recipient: PR author's GitHub login, or the channel ID> | <repo#number> | <the message text, on one line>
{slack_targets_directive(requests or [])}
The skill's own "Concurrency lock" step (mkdir/rmdir on {LOCK_DIR}) is the real mutex against a manual run or another tick — follow it exactly, first thing, before step 1.
"""


def main(argv: list[str]) -> None:
    cfg = load_config()
    if "--interval-seconds" in argv:
        print(parse_interval(cfg["PR watcher interval"]))
        return

    workspace = Path(cfg["Local workspace"]).expanduser()
    window = parse_window(cfg["PR watcher window"])
    tz = ZoneInfo(cfg["PR watcher timezone"]) if cfg["PR watcher timezone"] else None
    now = datetime.now(tz).astimezone(tz)
    status = lock_status()

    if "--dry-run" in argv:
        for key, value in cfg.items():
            print(f"{key}: {value or '(empty)'}")
        print(f"now={now.isoformat()} in_window={in_window(now, window)} lock={status} "
              f"workspace_exists={workspace.is_dir()} claude={shutil.which('claude')}")
        queue = slack_queue()
        requests = queue.queued() if queue else []
        print(f"slack_requests_queued={len(requests)}")
        run, why = precheck(cfg, now)
        print(f"last_full_run={read_last_run()} precheck={'run' if run else 'skip'} ({why})")
        print(f"claude token: {claude_env()[1]}")
        print("(dry run — claude was NOT invoked)")
        return

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=LOG_DIR / f"{now:%Y-%m-%d}.log", level=logging.INFO,
                        format="%(asctime)s %(message)s")

    if not in_window(now, window):
        logging.info("Outside window %s (now=%s) — skipping", cfg["PR watcher window"], now.isoformat())
        return
    if not workspace.is_dir():
        logging.error("Workspace %s does not exist — skipping", workspace)
        return
    claude = shutil.which("claude")
    if not claude:
        logging.error("claude not found on PATH — skipping")
        return
    if status == "held":
        logging.info("Lock held (manual run or another tick in progress) — skipping")
        return
    if status == "stale":
        logging.warning("Lock is stale (>%ds old) — removing; a previous run likely crashed", STALE_LOCK_SECONDS)
        LOCK_DIR.rmdir()

    queue = slack_queue()
    requests = queue.queued() if queue else []
    if requests:
        logging.info("Slack: %d requested PR(s) queued: %s — running without the pre-check", len(requests),
                     ", ".join(f"{r['repo']}#{r['number']}" for r in requests))
    else:
        run, why = precheck(cfg, now)
        if not run:
            logging.info("Pre-check: %s — skipping", why)
            return
        logging.info("Pre-check: %s", why)

    env, token_source = claude_env()
    if requests:
        queue.record_attempts([r["id"] for r in requests])
    logging.info("Starting %s run at %s (token: %s)", SKILL, now.isoformat(), token_source)
    try:
        result = subprocess.run(
            [claude, "-p", "--dangerously-skip-permissions",
             "--append-system-prompt",
             automation_directive(workspace, cfg["Slack channel ID"], github_only_repos(cfg["GitHub-only repos"]),
                                  requests),
             SKILL],
            cwd=workspace, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        logging.error("Run timed out after %d minutes", RUN_TIMEOUT_SECONDS // 60)
        return
    logging.info("Exit code: %s", result.returncode)
    logging.info("STDOUT:\n%s", result.stdout)
    if result.stderr:
        logging.info("STDERR:\n%s", result.stderr)
    if AUTH_FAILURE in result.stdout + result.stderr:
        logging.error("Claude sign-in failed (token: %s) — see README 'Authentication'", token_source)
        alert_auth_failure(f"{now:%Y-%m-%d}")
    unsent = pending_dms(result.stdout)
    for line in unsent:
        logging.warning("Slack message not sent (no Slack connector): %s", line)
    if unsent:
        save_pending(unsent, now)
        notify(f"{len(unsent)} Slack message(s) not sent: no Slack connector. "
               f"In a Claude session with Slack, run /personal:send-pending-dms")
    for entry_id, verdict, detail in slack_results(result.stdout, {r["id"] for r in requests}):
        try:
            queue.record_result(entry_id, verdict, detail)
        except ValueError as e:
            logging.warning("Slack request %s: %s", entry_id, e)
            continue
        logging.info("Slack request %s: %s %s", entry_id, verdict, detail)
    # Only a clean run moves the pre-check's "since"; a failed one is retried.
    if result.returncode == 0:
        STATE_FILE.write_text(now.astimezone(timezone.utc).isoformat() + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
