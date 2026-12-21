"""Tests for pending_dms.py and the watcher side that writes its file.
Run: uvx pytest plugins/personal/skills/send-pending-dms"""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).parent
REPO = HERE.parents[4]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pending_dms = load("pending_dms", HERE / "pending_dms.py")
watcher = load("run_pr_approve", REPO / "tools" / "repo-pr-watcher" / "run_pr_approve.py")


@pytest.fixture
def pending_file(tmp_path, monkeypatch):
    path = tmp_path / "pending.jsonl"
    monkeypatch.setattr(pending_dms, "PENDING_FILE", path)
    monkeypatch.setattr(watcher, "PENDING_FILE", path)
    return path


RUN_TIME = datetime(2026, 12, 21, 9, 55, tzinfo=timezone.utc)


def test_watcher_entries_are_listed(pending_file):
    watcher.save_pending(["alice | core#1402 | Approved, ready to merge", "D000 | core#1402 | summary"], RUN_TIME)
    entries = pending_dms.pending()
    assert [(e["recipient"], e["pr"], e["message"]) for e in entries] == [
        ("alice", "core#1402", "Approved, ready to merge"),
        ("D000", "core#1402", "summary"),
    ]
    assert len({e["id"] for e in entries}) == 2


def test_pipe_inside_message_is_kept(pending_file):
    watcher.save_pending(["alice | core#1 | a | b"], RUN_TIME)
    assert pending_dms.pending()[0]["message"] == "a | b"


def test_malformed_line_keeps_whole_text_as_message(pending_file):
    watcher.save_pending(["no separators here"], RUN_TIME)
    entry = pending_dms.pending()[0]
    assert (entry["recipient"], entry["pr"], entry["message"]) == ("", "", "no separators here")


@pytest.mark.parametrize("status", ["sent", "dropped"])
def test_marked_entry_is_no_longer_pending(pending_file, status):
    watcher.save_pending(["alice | core#1 | one", "bob | core#2 | two"], RUN_TIME)
    first = pending_dms.pending()[0]["id"]
    pending_dms.mark(first, status)
    assert [e["recipient"] for e in pending_dms.pending()] == ["bob"]


def test_marking_appends_and_never_rewrites(pending_file):
    watcher.save_pending(["alice | core#1 | one"], RUN_TIME)
    before = pending_file.read_text()
    pending_dms.mark(pending_dms.pending()[0]["id"], "sent")
    assert pending_file.read_text().startswith(before)


def test_unknown_id_or_status_is_refused(pending_file):
    watcher.save_pending(["alice | core#1 | one"], RUN_TIME)
    with pytest.raises(SystemExit):
        pending_dms.mark("nope", "sent")
    with pytest.raises(SystemExit):
        pending_dms.mark(pending_dms.pending()[0]["id"], "maybe")


def test_missing_file_and_torn_line(pending_file):
    assert pending_dms.pending() == []
    watcher.save_pending(["alice | core#1 | one"], RUN_TIME)
    with pending_file.open("a") as out:
        out.write('{"id": "half\n')
    assert len(pending_dms.pending()) == 1


def test_list_prints_json(pending_file, capsys):
    watcher.save_pending(["alice | core#1 | one"], RUN_TIME)
    pending_dms.main(["list"])
    assert json.loads(capsys.readouterr().out)[0]["recipient"] == "alice"


def test_save_creates_missing_folder(tmp_path, monkeypatch):
    path = tmp_path / "missing" / "pending.jsonl"
    monkeypatch.setattr(watcher, "PENDING_FILE", path)
    monkeypatch.setattr(pending_dms, "PENDING_FILE", path)
    watcher.save_pending(["alice | core#1 | one"], RUN_TIME)
    assert pending_dms.pending()[0]["recipient"] == "alice"
