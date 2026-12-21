"""Tests for the GitHub-only repos key in run_pr_approve.py. Run: uvx pytest tools/repo-pr-watcher"""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("run_pr_approve.py")
spec = importlib.util.spec_from_file_location("run_pr_approve", SCRIPT)
watcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watcher)

SECTION = """# Global

## repo-* skills
- GitHub org: example-org
- Local workspace: ~/workspace/
- Promotion repos:
- Slack channel ID: D000
- GitHub-only repos: {value}
- PR watcher interval: 1h

## Other section
- GitHub-only repos: ignored-repo
"""


@pytest.fixture
def claude_md(tmp_path, monkeypatch):
    def write(value: str) -> Path:
        path = tmp_path / "CLAUDE.md"
        path.write_text(SECTION.format(value=value))
        monkeypatch.setattr(watcher, "CLAUDE_MD", path)
        return path

    monkeypatch.delenv("REPO_WATCHER_GITHUB_ONLY", raising=False)
    return write


def test_key_read_from_repo_skills_section(claude_md):
    claude_md("cto-claude-marketplace, other-repo")
    cfg = watcher.load_config()
    assert watcher.github_only_repos(cfg["GitHub-only repos"]) == ["cto-claude-marketplace", "other-repo"]


def test_env_override_wins(claude_md, monkeypatch):
    claude_md("cto-claude-marketplace")
    monkeypatch.setenv("REPO_WATCHER_GITHUB_ONLY", "env-repo")
    cfg = watcher.load_config()
    assert watcher.github_only_repos(cfg["GitHub-only repos"]) == ["env-repo"]


@pytest.mark.parametrize("value", ["", "<repo>, <repo> or empty"])
def test_empty_or_placeholder_means_no_repos(claude_md, value):
    claude_md(value)
    cfg = watcher.load_config()
    assert watcher.github_only_repos(cfg["GitHub-only repos"]) == []


def test_empty_promotion_repos_is_not_a_placeholder(claude_md):
    claude_md("")
    assert watcher.read_section()["Promotion repos"] == ""


def test_directive_names_github_only_repos():
    text = watcher.automation_directive(Path("/ws"), "D000", ["cto-claude-marketplace"])
    assert "GitHub-only repos (cto-claude-marketplace): send NO DM" in text
    assert "Slack channel ID D000" in text


@pytest.fixture
def recent_run(tmp_path, monkeypatch):
    """A last full run one hour ago, so the pre-check asks GitHub."""
    now = watcher.datetime.now(watcher.timezone.utc)
    state = tmp_path / "last-run"
    state.write_text((now - watcher.timedelta(hours=1)).isoformat())
    monkeypatch.setattr(watcher, "STATE_FILE", state)
    return now


def fake_gh(monkeypatch, lines: list[str]):
    def run(*args, **kwargs):
        return watcher.subprocess.CompletedProcess(args, 0, stdout="\n".join(lines) + "\n", stderr="")

    monkeypatch.setattr(watcher.subprocess, "run", run)


PRECHECK_CFG = {"PR watcher precheck": "on", "GitHub org": "example-org", "PR watcher max skip": "6h"}


def test_author_only_activity_skips_the_run(recent_run, monkeypatch):
    fake_gh(monkeypatch, ["example-org\tcore\tauthor", "example-org\tcore\tauthor"])
    run, why = watcher.precheck(PRECHECK_CFG, recent_run)
    assert run is False
    assert "no new example-org activity" in why


@pytest.mark.parametrize("reason", ["comment", "review_requested", "mention", "team_mention", "assign"])
def test_active_reason_starts_the_run(recent_run, monkeypatch, reason):
    fake_gh(monkeypatch, ["example-org\tcore\tauthor", f"example-org\tcore\t{reason}"])
    run, why = watcher.precheck(PRECHECK_CFG, recent_run)
    assert run is True
    assert f"core#{reason}" in why
    assert "core#author" not in why


def test_other_org_activity_is_ignored(recent_run, monkeypatch):
    fake_gh(monkeypatch, ["other-org\tcore\treview_requested"])
    run, _ = watcher.precheck(PRECHECK_CFG, recent_run)
    assert run is False


def test_directive_without_github_only_repos_has_no_exception():
    text = watcher.automation_directive(Path("/ws"), "", [])
    assert "GitHub-only" not in text
    assert "send no summary message anywhere" in text


def test_section_ends_at_level_one_heading(tmp_path, monkeypatch):
    path = tmp_path / "CLAUDE.md"
    path.write_text("## repo-* skills\n- GitHub org: acme\n\n# Notes\n- GitHub-only repos: leaked\n")
    monkeypatch.setattr(watcher, "CLAUDE_MD", path)
    assert watcher.read_section() == {"GitHub org": "acme"}


def test_section_read_through_utf8_bom(tmp_path, monkeypatch):
    path = tmp_path / "CLAUDE.md"
    path.write_bytes(b"\xef\xbb\xbf## repo-* skills\n- GitHub org: acme\n")
    monkeypatch.setattr(watcher, "CLAUDE_MD", path)
    assert watcher.read_section().get("GitHub org") == "acme"


def test_non_utf8_claude_md_is_treated_as_missing(tmp_path, monkeypatch):
    path = tmp_path / "CLAUDE.md"
    path.write_bytes(b"## repo-* skills\n- GitHub org: caf\xe9\n")
    monkeypatch.setattr(watcher, "CLAUDE_MD", path)
    assert watcher.read_section() == {}


def test_unreadable_claude_md_is_treated_as_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "CLAUDE_MD", tmp_path)  # a directory: read fails
    assert watcher.read_section() == {}


def test_trailing_html_comment_is_not_a_placeholder(tmp_path, monkeypatch):
    path = tmp_path / "CLAUDE.md"
    path.write_text("## repo-* skills\n- Local workspace: ~/workspace/acme/ <!-- main laptop -->\n")
    monkeypatch.setattr(watcher, "CLAUDE_MD", path)
    monkeypatch.delenv("REPO_WATCHER_WORKSPACE", raising=False)
    assert watcher.load_config()["Local workspace"] == "~/workspace/acme/"


class FakeRun:
    """Stands in for subprocess.run; records each call's argv."""

    def __init__(self, returncode=0, stdout=""):
        self.returncode, self.stdout, self.calls = returncode, stdout, []

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        return type("Result", (), {"returncode": self.returncode, "stdout": self.stdout, "stderr": ""})()


def test_env_token_wins_over_keychain(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "from-env")
    fake = FakeRun(stdout="from-keychain\n")
    monkeypatch.setattr(watcher.subprocess, "run", fake)
    env, source = watcher.claude_env()
    assert (env["CLAUDE_CODE_OAUTH_TOKEN"], source, fake.calls) == ("from-env", "environment", [])


def test_keychain_token_used_when_env_unset(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    fake = FakeRun(stdout="from-keychain\n")
    monkeypatch.setattr(watcher.subprocess, "run", fake)
    env, source = watcher.claude_env()
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "from-keychain"
    assert "from-keychain" not in source
    assert fake.calls == [["security", "find-generic-password", "-s", "claude-pr-watcher-token", "-w"]]


def test_missing_keychain_item_leaves_env_unset(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(watcher.subprocess, "run", FakeRun(returncode=44))
    env, source = watcher.claude_env()
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert source.startswith("none")


def test_no_security_binary_means_no_token(monkeypatch):
    def run(*args, **kwargs):
        raise FileNotFoundError("security")

    monkeypatch.setattr(watcher.subprocess, "run", run)
    assert watcher.keychain_token() == ""


def test_auth_alert_sent_once_a_day(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "AUTH_ALERT_FILE", tmp_path / "alerted")
    fake = FakeRun()
    monkeypatch.setattr(watcher.subprocess, "run", fake)
    watcher.alert_auth_failure("2026-12-21")
    watcher.alert_auth_failure("2026-12-21")
    watcher.alert_auth_failure("2026-12-22")
    assert [call[0] for call in fake.calls] == ["osascript", "osascript"]


def test_directive_asks_for_pending_dm_lines():
    text = watcher.automation_directive(Path("/ws"), "D000", [])
    assert "PENDING_DM: <recipient" in text
    assert "Skip it if the Slack connector is unavailable" not in text


def test_pending_dm_lines_are_extracted():
    output = "Approved both PRs.\n- PENDING_DM: alice | core#1402 | Approved, ready to merge\nPENDING_DM: D000 | core#1402 | summary\nDone."
    assert watcher.pending_dms(output) == ["alice | core#1402 | Approved, ready to merge", "D000 | core#1402 | summary"]


def test_no_pending_dm_lines():
    assert watcher.pending_dms("Approved both PRs. Sent the DMs.") == []


def test_notification_text_is_quoted_for_applescript(monkeypatch):
    fake = FakeRun()
    monkeypatch.setattr(watcher.subprocess, "run", fake)
    watcher.notify('say "hi" \\ bye')
    assert fake.calls[0][2] == 'display notification "say \\"hi\\" \\\\ bye" with title "repo-pr-watcher"'
