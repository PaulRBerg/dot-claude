"""Plan metadata and PostToolUse command behavior."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import add_plan_frontmatter as hook
import pytest


@pytest.fixture(autouse=True)
def temporary_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))


@patch("subprocess.run")
def test_git_branch(run, tmp_path):
    run.return_value = subprocess.CompletedProcess([], 0, "main\n")
    assert hook.get_git_branch(str(tmp_path)) == "main"
    run.return_value = subprocess.CompletedProcess([], 1, "ignored")
    assert hook.get_git_branch(str(tmp_path)) == ""


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("git", 5), FileNotFoundError()])
def test_git_unavailable(error, tmp_path):
    with patch("subprocess.run", side_effect=error):
        assert hook.get_git_branch(str(tmp_path)) == ""


def test_empty_cwd_skips_git():
    with patch("subprocess.run") as run:
        assert hook.get_git_branch("") == ""
        run.assert_not_called()


def test_tilde_requires_home_boundary(tmp_path):
    sibling = f"{tmp_path}-other/repo"
    assert hook.to_tilde_path(str(tmp_path)) == "~"
    assert hook.to_tilde_path(sibling) == sibling


def test_plan_path_stays_on_one_line(tmp_path):
    plan = tmp_path / ".claude/plans/first\nsecond.md"
    result = hook.build_frontmatter({}, str(plan))
    assert r'plan_path: "~/.claude/plans/first\nsecond.md"' in result.splitlines()


def test_frontmatter(tmp_path):
    data = {"session_id": "abc123", "cwd": str(tmp_path / "My Documents" / "project")}
    plan = tmp_path / ".claude/plans/test.md"
    with (
        patch.object(hook, "datetime") as clock,
        patch.object(hook, "get_git_branch", return_value="feature/test"),
    ):
        clock.now.return_value = datetime(2025, 12, 2, 14, 30, tzinfo=UTC)
        result = hook.build_frontmatter(data, str(plan))

    clock.now.assert_called_once_with(UTC)
    expected = """---
created: "2025-12-02T14:30:00Z"
git_branch: "feature/test"
plan_path: "~/.claude/plans/test.md"
project_directory: "~/My Documents/project"
session_id: "abc123"
---"""
    assert result == expected


def test_non_home_paths_and_missing_branch(tmp_path):
    plan = str(tmp_path.parent / "plan.md")
    with patch.object(hook, "get_git_branch", return_value=""):
        result = hook.build_frontmatter({"cwd": r'C:\Users\name\"quoted"'}, plan)
    assert "git_branch" not in result
    assert f'plan_path: "{plan}"' in result
    assert r'project_directory: "C:\\Users\\name\\\"quoted\""' in result


def event(path: Path, tool: str = "Write") -> str:
    return json.dumps({"tool_name": tool, "tool_input": {"file_path": str(path)}})


def run_hook(payload: str):
    result = subprocess.run(
        [sys.executable, hook.__file__], input=payload, text=True, capture_output=True, check=True
    )
    assert result.stdout == result.stderr == ""


def test_invalid_json():
    run_hook("not valid json{")


@pytest.mark.parametrize(
    ("tool", "relative_path"),
    [
        ("Read", ".claude/plans/test.md"),
        ("Write", "other/test.md"),
        ("Write", ".claude/other/plans/test.md"),
        ("Write", ".claude/plans/test.txt"),
    ],
)
def test_skips_other_tools_and_paths(tmp_path, tool, relative_path):
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True)
    path.write_text("# Plan")
    run_hook(event(path, tool))
    assert path.read_text() == "# Plan"


@pytest.mark.parametrize(
    "relative_path", [".claude/plans/test.md", "repo/.claude/plans/sub/test.md"]
)
def test_writes_frontmatter_once(tmp_path, relative_path):
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True)
    path.write_text("# My Plan\n\nSome content")
    run_hook(event(path))
    content = path.read_text()
    assert content.startswith('---\ncreated: "')
    assert f'plan_path: "~/{relative_path}"' in content
    assert content.endswith("---\n# My Plan\n\nSome content")
    run_hook(event(path))
    assert path.read_text() == content


def test_missing_plan(tmp_path):
    run_hook(event(tmp_path / ".claude/plans/missing.md"))


def test_write_error_warns_on_stderr(tmp_path, monkeypatch, capsys):
    path = tmp_path / ".claude/plans/test.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Plan")
    monkeypatch.setattr(sys, "stdin", StringIO(event(path)))
    with patch.object(Path, "write_text", side_effect=OSError("Disk full")):
        hook.main()
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "Warning: Failed to add frontmatter: Disk full\n"
