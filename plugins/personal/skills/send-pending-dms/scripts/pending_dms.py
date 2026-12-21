#!/usr/bin/env python3
"""List and mark the Slack messages repo-pr-watcher could not send.

The watcher appends one JSON object per unsent message to PENDING_FILE:
    {"id", "created", "recipient", "pr", "message"}
This script never rewrites the file. Marking appends a status line:
    {"id", "status": "sent" | "dropped", "at"}

    pending_dms.py list                    JSON array of entries with no status yet
    pending_dms.py mark <id> sent|dropped  record what happened to one entry
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PENDING_FILE = Path.home() / ".claude" / "repo-pr-watcher.pending-dms.jsonl"
STATUSES = ("sent", "dropped")


def read_lines() -> list[dict]:
    try:
        text = PENDING_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    entries = []
    for line in text.splitlines():
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue  # a torn or hand-edited line; skip it, keep the rest
    return entries


def pending() -> list[dict]:
    lines = read_lines()
    done = {line["id"] for line in lines if line.get("status") in STATUSES}
    return [line for line in lines if "status" not in line and line.get("id") not in done]


def mark(entry_id: str, status: str) -> None:
    if status not in STATUSES:
        sys.exit(f"status must be one of {', '.join(STATUSES)}, got {status!r}")
    if entry_id not in {entry["id"] for entry in pending()}:
        sys.exit(f"no pending entry with id {entry_id!r}")
    record = {"id": entry_id, "status": status, "at": datetime.now(timezone.utc).isoformat()}
    with PENDING_FILE.open("a", encoding="utf-8") as out:
        out.write(json.dumps(record) + "\n")


def main(argv: list[str]) -> None:
    if argv[:1] == ["list"]:
        print(json.dumps(pending(), indent=2, ensure_ascii=False))
        return
    if argv[:1] == ["mark"] and len(argv) == 3:
        mark(argv[1], argv[2])
        return
    sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
