#!/usr/bin/env python3
"""Queue of PR reviews requested by colleagues in Slack DMs.

The slack-review-requests skill (a desktop-app scheduled task with the Slack
connector) adds requests; tools/repo-pr-watcher reviews them and records the
results; the skill then replies in the requester's Slack thread.

QUEUE_FILE is append-only, one JSON object per line:
    {"type": "request", "id", "created", "requester", "channel", "ts", "thread_ts", "lang",
     "repo": "owner/name", "number", "url", "github_only"}
    ts is the requesting message (gets the 👀); thread_ts is where the reply goes: the
    thread parent when the request was itself a thread reply, else ts. github_only:
    the repo is in `GitHub-only repos`, so the request gets no Slack reply.
    {"type": "attempt", "id", "at"}                      a watcher run started on it
    {"type": "result", "id", "verdict", "detail", "at"}  approved|commented|skipped|failed
    {"type": "replied", "id", "at"}                      the Slack reply went out

    slack_requests.py last-check [--kind dm|mentions]           Unix ts of the newest message already
                                                                handled ("" if none)
    slack_requests.py set-last-check <ts> [--kind dm|mentions]
    slack_requests.py mentions-due      "yes" if the @-mention search is due (`Slack mention interval`,
                                        default 1h, since `mentions-ran`), else "no"
    slack_requests.py mentions-ran      record that the @-mention search ran now
    slack_requests.py add --requester U.. --email E --channel C|D|G.. --ts T [--thread-ts P] --lang L
                          --pr REF [--pr REF ...]
        REF: a PR URL, owner/repo#n, repo#n, or a range repo#n-m (at most MAX_RANGE PRs).
        Prints {"accepted": [...], "rejected": [{"ref", "reason"}]}.
    slack_requests.py queued                     requests the watcher still has to review
    slack_requests.py replies                    requests with a result and no Slack reply yet
                                                 (github_only ones too: mark them replied, send nothing)
    slack_requests.py mark-replied <id>
"""
from __future__ import annotations  # `X | None` on macOS's system python3 (3.9)

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

QUEUE_FILE = Path.home() / ".claude" / "repo-pr-watcher.slack-requests.jsonl"
LAST_CHECK_FILE = Path.home() / ".claude" / "repo-pr-watcher.slack-last-check"
MENTION_CHECK_FILE = Path.home() / ".claude" / "repo-pr-watcher.slack-mention-check"
MENTION_RAN_FILE = Path.home() / ".claude" / "repo-pr-watcher.slack-mention-ran"
MENTION_INTERVAL_KEY = "Slack mention interval"  # e.g. 30m, 1h; channel search runs at most this often
MENTION_INTERVAL_DEFAULT = "1h"
CLAUDE_MD = Path.home() / ".claude" / "CLAUDE.md"
DOMAINS_KEY = "Slack requester domains"  # comma-separated; empty = queue nothing
MAX_RANGE = 10        # PRs one range ("1369-1377") may expand to
DAILY_CAP = 20        # PRs one requester may queue per UTC day
MAX_ATTEMPTS = 3      # watcher runs on one request before it counts as failed
VERDICTS = ("approved", "commented", "skipped", "failed")
REF_PATTERNS = (
    re.compile(r"https?://github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/pull/(?P<first>\d+)\S*"),
    re.compile(r"(?:(?P<owner>[\w.-]+)/)?(?P<repo>[\w.-]+)#(?P<first>\d+)(?:\s*-\s*(?P<last>\d+))?"),
)


class Rejected(Exception):
    """A reference or request that must not be queued; the message is the reason."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_config() -> dict[str, str]:
    """Key/value lines of the `## repo-* skills` section of ~/.claude/CLAUDE.md."""
    try:
        text = CLAUDE_MD.read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return {}
    match = re.search(r"^## repo-\* skills[ \t]*$(.*?)(?=^#{1,2} |\Z)", text, re.M | re.S)
    if not match:
        return {}
    return {
        kv[1].strip(): re.sub(r"<!--.*?-->", "", kv[2]).strip()
        for line in match[1].splitlines()
        if (kv := re.match(r"\s*-\s*([^:]+):\s*(.*)$", line))
    }


def is_placeholder(value: str) -> bool:
    return "<" in value or "your-org" in value


def required(cfg: dict[str, str], key: str) -> str:
    value = cfg.get(key, "")
    if not value or is_placeholder(value):
        sys.exit(f"'{key}' is missing or a placeholder in {CLAUDE_MD} — run /personal:init-personal-skills")
    return value


def requester_domains(cfg: dict[str, str]) -> list[str]:
    """Email domains whose Slack users may request reviews; [] turns the bridge off."""
    value = cfg.get(DOMAINS_KEY, "")
    if is_placeholder(value):
        sys.exit(f"'{DOMAINS_KEY}' is a placeholder in {CLAUDE_MD} — run /personal:init-personal-skills")
    return [d.strip().lstrip("@").lower() for d in value.split(",") if d.strip()]


def parse_interval(value: str) -> int:
    match = re.fullmatch(r"(\d+)\s*([smh]?)", value.strip())
    if not match:
        sys.exit(f"'{MENTION_INTERVAL_KEY}' must look like 30m, 1h or 600s, got {value!r}")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]


def mentions_due(cfg: dict[str, str], now: float) -> bool:
    value = cfg.get(MENTION_INTERVAL_KEY, "")
    interval = parse_interval(value if value and not is_placeholder(value) else MENTION_INTERVAL_DEFAULT)
    try:
        last = float(MENTION_RAN_FILE.read_text().strip())
    except (OSError, ValueError):
        return True
    return now - last >= interval


def check_file(kind: str) -> Path:
    return MENTION_CHECK_FILE if kind == "mentions" else LAST_CHECK_FILE


def read_lines() -> list[dict]:
    try:
        text = QUEUE_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    lines = []
    for line in text.splitlines():
        try:
            lines.append(json.loads(line))
        except ValueError:
            continue  # a torn or hand-edited line; skip it, keep the rest
    return lines


def append(records: list[dict]) -> None:
    QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with QUEUE_FILE.open("a", encoding="utf-8") as out:
        for record in records:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")


def state() -> tuple[list[dict], dict[str, int], dict[str, dict], set[str]]:
    """(requests, attempts per id, latest result per id, replied ids)."""
    requests, attempts, results, replied = [], {}, {}, set()
    for line in read_lines():
        kind, entry_id = line.get("type"), line.get("id")
        if kind == "request":
            requests.append(line)
        elif kind == "attempt":
            attempts[entry_id] = attempts.get(entry_id, 0) + 1
        elif kind == "result":
            results[entry_id] = line
        elif kind == "replied":
            replied.add(entry_id)
    return requests, attempts, results, replied


def queued() -> list[dict]:
    """Requests with no result and fewer than MAX_ATTEMPTS watcher runs."""
    requests, attempts, results, _ = state()
    return [r for r in requests if r["id"] not in results and attempts.get(r["id"], 0) < MAX_ATTEMPTS]


def replies() -> list[dict]:
    """Requests that need a Slack reply: a result, or out of attempts. Each gets `verdict` and `detail`."""
    requests, attempts, results, replied = state()
    out = []
    for request in requests:
        if request["id"] in replied:
            continue
        if request["id"] in results:
            result = results[request["id"]]
            out.append({"thread_ts": request["ts"], "github_only": False, **request,
                        "verdict": result["verdict"], "detail": result["detail"]})
        elif attempts.get(request["id"], 0) >= MAX_ATTEMPTS:
            out.append({"thread_ts": request["ts"], "github_only": False, **request, "verdict": "failed",
                        "detail": f"the review did not finish after {MAX_ATTEMPTS} watcher runs"})
    return out


def record_attempts(ids: list[str]) -> None:
    append([{"type": "attempt", "id": entry_id, "at": now_iso()} for entry_id in ids])


def record_result(entry_id: str, verdict: str, detail: str) -> None:
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {', '.join(VERDICTS)}, got {verdict!r}")
    append([{"type": "result", "id": entry_id, "verdict": verdict, "detail": detail, "at": now_iso()}])


def mark_replied(entry_id: str) -> None:
    if entry_id not in {r["id"] for r in replies()}:
        sys.exit(f"no request waiting for a reply with id {entry_id!r}")
    append([{"type": "replied", "id": entry_id, "at": now_iso()}])


def parse_ref(ref: str, org: str) -> tuple[str, list[int]]:
    """('owner/repo', [numbers]) for one PR reference. Raises Rejected."""
    text = ref.strip()
    for pattern in REF_PATTERNS:
        match = pattern.fullmatch(text)
        if match:
            break
    else:
        raise Rejected("not a PR reference (use a PR URL, owner/repo#n, repo#n or repo#n-m)")
    owner = match["owner"] or org
    if owner.lower() != org.lower():
        raise Rejected(f"not a {org} repo")
    first = int(match["first"])
    last = int(match.groupdict().get("last") or first)
    if last < first:
        raise Rejected("range end is before its start")
    if last - first + 1 > MAX_RANGE:
        raise Rejected(f"range covers more than {MAX_RANGE} PRs")
    return f"{owner}/{match['repo']}", list(range(first, last + 1))


def gh_json(args: list[str]) -> dict:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        if "Could not resolve" in result.stderr:
            raise Rejected("no such PR")
        raise Rejected(f"gh failed: {result.stderr.strip()[:200] or 'no output'}")
    return json.loads(result.stdout)


def check_pr(repo: str, number: int, cfg: dict[str, str], me: str) -> str:
    """The PR URL if it may be queued. Raises Rejected."""
    workspace = Path(required(cfg, "Local workspace")).expanduser()
    if not (workspace / repo.split("/", 1)[1] / ".git").exists():
        raise Rejected(f"repo is not cloned in {workspace}")
    pr = gh_json(["pr", "view", str(number), "--repo", repo,
                  "--json", "state,author,baseRefName,headRefName,url"])
    if pr["state"] != "OPEN":
        raise Rejected(f"PR is {pr['state'].lower()}")
    if pr["author"]["login"].lower() == me.lower():
        raise Rejected("PR is mine")
    if pr["baseRefName"] == cfg.get("Main branch") and pr["headRefName"] == cfg.get("Release branch"):
        raise Rejected("release promotion PR, reviewed by hand")
    return pr["url"]


def request_id(channel: str, ts: str, repo: str, number: int) -> str:
    return hashlib.sha1(f"{channel}|{ts}|{repo}|{number}".encode()).hexdigest()[:10]


def github_only_repos(cfg: dict[str, str]) -> set[str]:
    value = cfg.get("GitHub-only repos", "")
    if is_placeholder(value):
        return set()
    return {name.strip().lower() for name in value.split(",") if name.strip()}


def add(requester: str, email: str, channel: str, ts: str, lang: str, refs: list[str],
        cfg: dict[str, str], me: str, thread_ts: str = "") -> dict:
    """Validate each reference and queue the ones that pass."""
    org = required(cfg, "GitHub org")
    domains = requester_domains(cfg)
    if not domains:
        return {"accepted": [], "rejected": [{"ref": ref, "reason": f"'{DOMAINS_KEY}' is empty"} for ref in refs]}
    if email.lower().rsplit("@", 1)[-1] not in domains or "@" not in email:
        return {"accepted": [], "rejected": [{"ref": ref, "reason": f"sender is not a {', '.join(domains)} account"}
                                             for ref in refs]}
    quiet = github_only_repos(cfg)
    requests = state()[0]
    known = {r["id"] for r in requests}
    today = datetime.now(timezone.utc).date().isoformat()
    used = sum(1 for r in requests if r["requester"] == requester and r["created"].startswith(today))
    accepted, rejected, records = [], [], []
    for ref in refs:
        try:
            repo, numbers = parse_ref(ref, org)
        except Rejected as reason:
            rejected.append({"ref": ref, "reason": str(reason)})
            continue
        for number in numbers:
            label = f"{repo}#{number}"
            entry_id = request_id(channel, ts, repo, number)
            if entry_id in known:
                rejected.append({"ref": label, "reason": "already queued from this message"})
                continue
            if used >= DAILY_CAP:
                rejected.append({"ref": label, "reason": f"daily limit of {DAILY_CAP} PRs per requester"})
                continue
            try:
                url = check_pr(repo, number, cfg, me)
            except Rejected as reason:
                rejected.append({"ref": label, "reason": str(reason)})
                continue
            record = {"type": "request", "id": entry_id, "created": now_iso(), "requester": requester,
                      "channel": channel, "ts": ts, "thread_ts": thread_ts or ts, "lang": lang,
                      "repo": repo, "number": number, "url": url,
                      "github_only": repo.split("/", 1)[1].lower() in quiet}
            records.append(record)
            known.add(entry_id)
            used += 1
            accepted.append({"id": entry_id, "pr": label, "url": url, "github_only": record["github_only"]})
    append(records)
    return {"accepted": accepted, "rejected": rejected}


def my_login() -> str:
    result = subprocess.run(["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True, timeout=60)
    if result.returncode != 0 or not result.stdout.strip():
        sys.exit(f"cannot read the GitHub login: {result.stderr.strip()}")
    return result.stdout.strip()


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("last-check").add_argument("--kind", choices=("dm", "mentions"), default="dm")
    setter = commands.add_parser("set-last-check")
    setter.add_argument("ts")
    setter.add_argument("--kind", choices=("dm", "mentions"), default="dm")
    commands.add_parser("mentions-due")
    commands.add_parser("mentions-ran")
    adder = commands.add_parser("add")
    for name in ("requester", "email", "channel", "ts", "lang"):
        adder.add_argument(f"--{name}", required=True)
    adder.add_argument("--thread-ts", default="")
    adder.add_argument("--pr", action="append", required=True, dest="refs")
    commands.add_parser("queued")
    commands.add_parser("replies")
    commands.add_parser("mark-replied").add_argument("id")
    args = parser.parse_args(argv)

    if args.command == "last-check":
        path = check_file(args.kind)
        print(path.read_text().strip() if path.exists() else "")
    elif args.command == "set-last-check":
        float(args.ts)  # refuse anything that is not a Slack/Unix timestamp
        path = check_file(args.kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args.ts + "\n")
    elif args.command == "mentions-due":
        print("yes" if mentions_due(read_config(), time.time()) else "no")
    elif args.command == "mentions-ran":
        MENTION_RAN_FILE.parent.mkdir(parents=True, exist_ok=True)
        MENTION_RAN_FILE.write_text(f"{time.time():.0f}\n")
    elif args.command == "add":
        if args.thread_ts:
            float(args.thread_ts)  # refuse anything that is not a Slack timestamp
        result = add(args.requester, args.email, args.channel, args.ts, args.lang, args.refs,
                     read_config(), my_login(), args.thread_ts)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command == "queued":
        print(json.dumps(queued(), indent=2, ensure_ascii=False))
    elif args.command == "replies":
        print(json.dumps(replies(), indent=2, ensure_ascii=False))
    elif args.command == "mark-replied":
        mark_replied(args.id)


if __name__ == "__main__":
    main(sys.argv[1:])
