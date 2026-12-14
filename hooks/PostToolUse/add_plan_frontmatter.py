#!/usr/bin/env python3
"""Add YAML frontmatter after a Write to a Markdown file under .claude/plans/."""

import json
import subprocess
import sys
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path


def get_git_branch(cwd: str) -> str:
    if not cwd:
        return ""

    try:
        result = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except subprocess.SubprocessError, OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def to_tilde_path(path: str) -> str:
    """Convert absolute path to ~-prefixed path if under home directory."""
    home = str(Path.home())
    if path == home or path.startswith(f"{home}/"):
        return "~" + path[len(home) :]
    return path


def build_frontmatter(data: dict, plan_path: str) -> str:
    cwd = data.get("cwd", "")

    fields = [
        ("created", datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")),
        ("git_branch", get_git_branch(cwd)),
        ("plan_path", to_tilde_path(plan_path)),
        ("project_directory", to_tilde_path(cwd)),
        ("session_id", data.get("session_id", "unknown")),
    ]

    lines = ["---"]
    for key, value in fields:
        if value:
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines)


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        return

    if data.get("tool_name") != "Write":
        return
    plan_path = data.get("tool_input", {}).get("file_path")
    if not plan_path:
        return

    try:
        path = Path(plan_path).resolve()
    except ValueError, TypeError, OSError:
        return
    if path.suffix != ".md" or (".claude", "plans") not in pairwise(path.parts):
        return

    try:
        content = path.read_text()
    except OSError:
        return
    if content.startswith("---"):
        return

    frontmatter = build_frontmatter(data, plan_path)
    try:
        path.write_text(f"{frontmatter}\n{content}")
    except OSError as e:
        print(f"Warning: Failed to add frontmatter: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
