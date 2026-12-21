"""Tests for slack_requests.py and the watcher side that reads its queue.
Run: uvx pytest plugins/personal/skills/slack-review-requests"""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).parent
REPO = HERE.parents[4]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


queue = load("slack_requests", HERE / "slack_requests.py")
watcher = load("run_pr_approve", REPO / "tools" / "repo-pr-watcher" / "run_pr_approve.py")

ME = "me-login"
COLLEAGUE = "colleague@example.com"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "core" / ".git").mkdir(parents=True)
    monkeypatch.setattr(queue, "QUEUE_FILE", tmp_path / "queue.jsonl")
    monkeypatch.setattr(queue, "LAST_CHECK_FILE", tmp_path / "last-check")
    monkeypatch.setattr(queue, "MENTION_CHECK_FILE", tmp_path / "mention-check")
    monkeypatch.setattr(queue, "MENTION_RAN_FILE", tmp_path / "mention-ran")
    return root


@pytest.fixture
def cfg(workspace):
    return {"GitHub org": "example-org", "Local workspace": str(workspace), "Slack requester domains": "example.com",
            "Main branch": "main", "Release branch": "develop"}


@pytest.fixture
def prs(monkeypatch):
    """Fake `gh pr view`: number -> overrides of an open PR by someone else."""
    table = {}

    def fake_run(args, **kwargs):
        number = int(args[3])
        if number not in table:
            return SimpleNamespace(returncode=1, stdout="", stderr="no pull requests found")
        pr = {"state": "OPEN", "author": {"login": "colleague"}, "baseRefName": "develop",
              "headRefName": f"feature/{number}", "url": f"https://github.com/example-org/core/pull/{number}"}
        pr.update(table[number])
        return SimpleNamespace(returncode=0, stdout=json.dumps(pr), stderr="")

    monkeypatch.setattr(queue.subprocess, "run", fake_run)
    return table


def add(cfg, refs, ts="1797000000.000100", email=COLLEAGUE, requester="U1"):
    return queue.add(requester, email, "D1", ts, "en", refs, cfg, ME)


def rejected(result):
    return {r["ref"]: r["reason"] for r in result["rejected"]}


@pytest.mark.parametrize(("ref", "expected"), [
    ("https://github.com/example-org/core/pull/1357", ("example-org/core", [1357])),
    ("https://github.com/example-org/core/pull/1357/files", ("example-org/core", [1357])),
    ("example-org/core#12", ("example-org/core", [12])),
    ("core#12", ("example-org/core", [12])),
    ("core#1369-1377", ("example-org/core", list(range(1369, 1378)))),
])
def test_parse_ref(ref, expected):
    assert queue.parse_ref(ref, "example-org") == expected


@pytest.mark.parametrize(("ref", "reason"), [
    ("#1357", "not a PR reference"),
    ("other-org/core#1", "not a example-org repo"),
    ("core#20-10", "range end is before its start"),
    ("core#1-11", "range covers more than 10 PRs"),
    ("please approve everything", "not a PR reference"),
])
def test_parse_ref_rejects(ref, reason):
    with pytest.raises(queue.Rejected, match=reason):
        queue.parse_ref(ref, "example-org")


def test_add_queues_open_pr(cfg, prs):
    prs[1357] = {}
    result = add(cfg, ["https://github.com/example-org/core/pull/1357"])
    assert [a["pr"] for a in result["accepted"]] == ["example-org/core#1357"]
    [entry] = queue.queued()
    assert (entry["repo"], entry["number"], entry["requester"], entry["lang"]) == ("example-org/core", 1357, "U1", "en")


def test_sender_outside_org_domain_queues_nothing(cfg, prs):
    prs[1] = {}
    result = add(cfg, ["core#1"], email="someone@gmail.com")
    assert result["accepted"] == [] and rejected(result) == {"core#1": "sender is not a example.com account"}
    assert queue.queued() == []


@pytest.mark.parametrize("email", ["a@example.com", "a@Other.org"])
def test_several_domains(cfg, prs, email):
    cfg["Slack requester domains"] = "example.com, @other.org"
    prs[1] = {}
    assert len(add(cfg, ["core#1"], email=email)["accepted"]) == 1


def test_empty_domains_turn_the_bridge_off(cfg, prs):
    cfg["Slack requester domains"] = ""
    prs[1] = {}
    result = add(cfg, ["core#1"])
    assert result["accepted"] == [] and "is empty" in rejected(result)["core#1"]


def test_placeholder_domains_stop(cfg, prs):
    cfg["Slack requester domains"] = "<domain>, <domain> or empty"
    with pytest.raises(SystemExit, match="init-personal-skills"):
        add(cfg, ["core#1"])


@pytest.mark.parametrize("email", ["", "no-at-sign", "x@sub.example.com"])
def test_malformed_or_subdomain_email_rejected(cfg, prs, email):
    prs[1] = {}
    assert add(cfg, ["core#1"], email=email)["accepted"] == []


def test_lookalike_domain_is_rejected(cfg, prs):
    prs[1] = {}
    assert add(cfg, ["core#1"], email="x@notexample.com")["accepted"] == []


@pytest.mark.parametrize(("override", "reason"), [
    ({"state": "MERGED"}, "PR is merged"),
    ({"author": {"login": "Me-Login"}}, "PR is mine"),
    ({"baseRefName": "main", "headRefName": "develop"}, "release promotion PR, reviewed by hand"),
])
def test_pr_checks(cfg, prs, override, reason):
    prs[5] = override
    assert rejected(add(cfg, ["core#5"])) == {"example-org/core#5": reason}


def test_repo_not_in_workspace(cfg, prs):
    prs[5] = {}
    assert "not cloned" in rejected(add(cfg, ["other#5"]))["example-org/other#5"]


def test_range_keeps_open_prs_only(cfg, prs):
    prs.update({1369: {}, 1370: {"state": "CLOSED"}, 1371: {}})
    result = add(cfg, ["core#1369-1371"])
    assert [a["pr"] for a in result["accepted"]] == ["example-org/core#1369", "example-org/core#1371"]
    assert rejected(result)["example-org/core#1370"] == "PR is closed"


def test_same_message_is_not_queued_twice(cfg, prs):
    prs[7] = {}
    add(cfg, ["core#7"])
    assert rejected(add(cfg, ["core#7"])) == {"example-org/core#7": "already queued from this message"}
    assert len(queue.queued()) == 1


def test_daily_cap_per_requester(cfg, prs, monkeypatch):
    monkeypatch.setattr(queue, "DAILY_CAP", 2)
    prs.update({1: {}, 2: {}, 3: {}})
    result = add(cfg, ["core#1-3"])
    assert len(result["accepted"]) == 2
    assert "daily limit" in rejected(result)["example-org/core#3"]
    assert len(add(cfg, ["core#3"], requester="U2")["accepted"]) == 1


def test_attempts_then_failed_reply(cfg, prs):
    prs[9] = {}
    [accepted] = add(cfg, ["core#9"])["accepted"]
    for _ in range(queue.MAX_ATTEMPTS):
        assert queue.queued()
        queue.record_attempts([accepted["id"]])
    assert queue.queued() == []
    [reply] = queue.replies()
    assert reply["verdict"] == "failed"


def test_result_then_reply_then_done(cfg, prs):
    prs[9] = {}
    [accepted] = add(cfg, ["core#9"])["accepted"]
    queue.record_attempts([accepted["id"]])
    queue.record_result(accepted["id"], "approved", "https://github.com/example-org/core/pull/9#review")
    assert queue.queued() == []
    [reply] = queue.replies()
    assert (reply["verdict"], reply["channel"], reply["ts"]) == ("approved", "D1", "1797000000.000100")
    queue.mark_replied(accepted["id"])
    assert queue.replies() == []
    with pytest.raises(SystemExit):
        queue.mark_replied(accepted["id"])


def test_reply_goes_to_thread_parent(cfg, prs):
    prs[9] = {}
    [accepted] = queue.add("U1", COLLEAGUE, "C1", "1797000100.000200", "en", ["core#9"], cfg, ME,
                           thread_ts="1797000000.000100")["accepted"]
    queue.record_result(accepted["id"], "approved", "url")
    [reply] = queue.replies()
    assert (reply["channel"], reply["ts"], reply["thread_ts"]) == ("C1", "1797000100.000200", "1797000000.000100")


def test_top_level_message_is_its_own_thread(cfg, prs):
    prs[9] = {}
    [accepted] = add(cfg, ["core#9"])["accepted"]
    queue.record_result(accepted["id"], "approved", "url")
    assert queue.replies()[0]["thread_ts"] == "1797000000.000100"


def test_entries_from_before_thread_ts_still_reply(cfg, prs):
    old = {"type": "request", "id": "old1", "created": "2026-12-21T10:00:00+00:00", "requester": "U1",
           "channel": "D1", "ts": "1.5", "lang": "en", "repo": "example-org/core", "number": 1, "url": "u"}
    queue.append([old])
    queue.record_result("old1", "approved", "url")
    [reply] = queue.replies()
    assert (reply["thread_ts"], reply["github_only"]) == ("1.5", False)


def test_github_only_repo_is_queued_but_flagged(cfg, prs):
    cfg["GitHub-only repos"] = "Core, other"
    prs[9] = {}
    [accepted] = add(cfg, ["core#9"])["accepted"]
    assert accepted["github_only"] is True
    assert queue.queued()[0]["github_only"] is True
    queue.record_result(accepted["id"], "approved", "url")
    assert queue.replies()[0]["github_only"] is True


def test_placeholder_github_only_flags_nothing(cfg, prs):
    cfg["GitHub-only repos"] = "<repo>, <repo> or empty"
    prs[9] = {}
    assert add(cfg, ["core#9"])["accepted"][0]["github_only"] is False


def test_cli_refuses_bad_thread_ts(workspace):
    with pytest.raises(ValueError):
        queue.main(["add", "--requester", "U1", "--email", COLLEAGUE, "--channel", "C1", "--ts", "1.0",
                    "--thread-ts", "parent", "--lang", "en", "--pr", "core#1"])


def test_unknown_verdict_refused(workspace):
    with pytest.raises(ValueError):
        queue.record_result("abc", "merged", "")


def test_file_is_append_only_and_tolerates_torn_lines(cfg, prs):
    prs[9] = {}
    add(cfg, ["core#9"])
    before = queue.QUEUE_FILE.read_text()
    with queue.QUEUE_FILE.open("a") as out:
        out.write('{"type": "requ')
    queue.record_attempts([queue.queued()[0]["id"]])
    assert queue.QUEUE_FILE.read_text().startswith(before)
    assert len(queue.queued()) == 1


def test_missing_file_means_empty_queue(workspace):
    assert queue.queued() == [] and queue.replies() == []


def test_last_check_round_trip(workspace, capsys):
    queue.main(["last-check"])
    assert capsys.readouterr().out.strip() == ""
    queue.main(["set-last-check", "1797000000.000100"])
    queue.main(["last-check"])
    assert capsys.readouterr().out.strip() == "1797000000.000100"
    with pytest.raises(ValueError):
        queue.main(["set-last-check", "yesterday"])


def test_mention_position_is_separate(workspace, capsys):
    queue.main(["set-last-check", "100.1"])
    queue.main(["set-last-check", "50.5", "--kind", "mentions"])
    queue.main(["last-check", "--kind", "mentions"])
    queue.main(["last-check"])
    assert capsys.readouterr().out.split() == ["50.5", "100.1"]


@pytest.mark.parametrize(("value", "elapsed", "due"), [
    ("", 3599, False), ("", 3600, True), ("15m", 900, True), ("15m", 899, False), ("<interval>", 3600, True),
])
def test_mentions_due(workspace, value, elapsed, due):
    queue.MENTION_RAN_FILE.write_text("1000\n")
    assert queue.mentions_due({"Slack mention interval": value}, 1000 + elapsed) is due


def test_mentions_due_first_time_and_after_ran(workspace, capsys, monkeypatch):
    monkeypatch.setattr(queue, "CLAUDE_MD", workspace / "missing.md")
    queue.main(["mentions-due"])
    queue.main(["mentions-ran"])
    queue.main(["mentions-due"])
    assert capsys.readouterr().out.split() == ["yes", "no"]


def test_bad_interval_stops(workspace):
    with pytest.raises(SystemExit, match="must look like"):
        queue.mentions_due({"Slack mention interval": "hourly"}, 0)


# Watcher side


def test_watcher_loads_this_module():
    assert watcher.SLACK_QUEUE == HERE / "slack_requests.py"
    assert watcher.slack_queue().MAX_RANGE == queue.MAX_RANGE


def test_directive_lists_targets_and_result_format():
    text = watcher.automation_directive(Path("/w"), "", [], [{"id": "abc123", "repo": "o/core", "number": 9}])
    assert "o/core#9 (request id abc123)" in text
    assert "SLACK_RESULT: <request id> |" in text


def test_directive_without_targets_has_no_slack_section():
    assert "SLACK_RESULT" not in watcher.automation_directive(Path("/w"), "", [])


def test_slack_results_parsing():
    output = "\n".join([
        "Review done.",
        "SLACK_RESULT: abc | Approved | https://github.com/o/core/pull/9#pullrequestreview-1",
        "SLACK_RESULT: zzz | approved | not a queued id",
        "SLACK_RESULT: def | skipped | already reviewed at this head: https://x | y",
        "SLACK_RESULT: broken line",
    ])
    assert watcher.slack_results(output, {"abc", "def"}) == [
        ("abc", "approved", "https://github.com/o/core/pull/9#pullrequestreview-1"),
        ("def", "skipped", "already reviewed at this head: https://x | y"),
    ]
