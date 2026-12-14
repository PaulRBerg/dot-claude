#!/usr/bin/env python3
"""Deny git commands that sweep other agents' work in a shared worktree.

This PreToolUse hook is the only enforcement of these rules: a deny or ask rule for Bash in
``settings/`` would bring back Claude Code's prompt for dangerous ``rm`` commands (see
``settings/basics.jsonc``). It parses every git invocation in a shell command and checks its
options in any order. Bare ``git stash`` implies a push, while ``git stash list/show/pop``
stay usable.

Force pushes in any form, including ``git -C <repo> push --force``, get an "ask" decision,
which still prompts in bypass mode. A script that cannot be lexed as a whole is checked line
by line.
"""

from __future__ import annotations

import json
import shlex
import sys
from collections.abc import Iterator
from pathlib import PurePath

from hook_output import emit_decision
from shell_commands import walk_commands

GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--config-env", "--git-dir", "--namespace", "--work-tree"}
TREE_PATHSPECS = {".", "./", ":/", ":/."}
FORCE_PUSH_FLAGS = {"--force", "-f", "--force-with-lease", "--force-if-includes"}
AUTOSTASH_CONFIG_KEYS = {"merge.autostash", "rebase.autostash"}
FALSE_VALUES = {"0", "false", "no", "off"}

# Short options whose value is attached or the next argument; they end an option cluster.
SHORT_VALUE_OPTIONS = {
    "checkout": "bB",
    "commit": "mFCct",
    "push": "o",
    "restore": "s",
}
# Short options whose optional value can only be attached, such as `git commit -S<keyid>`.
SHORT_ATTACHED_OPTIONS = {"commit": "Su"}
LONG_VALUE_OPTIONS = {
    "commit": {
        "--author",
        "--cleanup",
        "--date",
        "--file",
        "--fixup",
        "--message",
        "--reedit-message",
        "--reuse-message",
        "--squash",
        "--template",
        "--trailer",
    },
    "push": {"--push-option", "--receive-pack", "--repo"},
    "restore": {"--source"},
}

SHARED_WORK = "including other agents' uncommitted work"
REASONS = {
    "add": f"stages every change in the shared worktree, {SHARED_WORK}; stage the paths you "
    "edited instead",
    "commit": f"commits every tracked modification in the shared worktree, {SHARED_WORK}; "
    "stage the paths you edited and commit with `ai-commit`",
    "stash": f"moves uncommitted changes into the shared stash, {SHARED_WORK}. Read-only "
    "`git stash list` and `git stash show` stay available",
    "checkout": f"discards every uncommitted change in the shared worktree, {SHARED_WORK}; "
    "restore only paths you edited",
    "restore": f"resets every path in the shared worktree or index, {SHARED_WORK}; restore "
    "only paths you edited",
    "reset": f"discards every uncommitted change in the shared worktree, {SHARED_WORK}; "
    "revert only paths you edited",
    "clean": f"deletes untracked files in the shared worktree, {SHARED_WORK}; remove only "
    "paths you created",
    "autostash": f"stashes the shared worktree, {SHARED_WORK}; pull or rebase with "
    "`--no-autostash` on a clean tree",
    "push": "force-pushes, which rewrites remote history and can drop other agents' or "
    "collaborators' commits; confirm the branch and intent first",
}


def parse_options(subcommand: str, args: Iterator[str]) -> tuple[set[str], list[str]]:
    """Return the options (``--long`` names or ``-x`` letters) and operands of a subcommand."""
    short_values = SHORT_VALUE_OPTIONS.get(subcommand, "")
    short_attached = SHORT_ATTACHED_OPTIONS.get(subcommand, "")
    long_values = LONG_VALUE_OPTIONS.get(subcommand, set())
    options: set[str] = set()
    operands: list[str] = []
    for arg in args:
        if arg == "--":
            operands.extend(args)
            break
        if arg.startswith("--"):
            name, attached, _ = arg.partition("=")
            options.add(name)
            if not attached and name in long_values:
                next(args, None)
        elif arg.startswith("-") and len(arg) > 1:
            for position, letter in enumerate(arg[1:], start=2):
                options.add(f"-{letter}")
                if letter in short_values:
                    if position == len(arg):
                        next(args, None)
                    break
                if letter in short_attached:
                    break
        else:
            operands.append(arg)
    return options, operands


def git_rule(git_args: list[str]) -> str | None:
    """Return the matching key in REASONS, or None to allow this invocation."""
    args = iter(git_args)
    autostash_config = False
    for arg in args:
        if not arg.startswith("-"):
            subcommand = arg
            break
        if arg in GIT_OPTIONS_WITH_VALUE:
            key, _, setting = next(args, "").partition("=")
            if arg == "-c" and key.lower() in AUTOSTASH_CONFIG_KEYS:
                autostash_config = setting.lower() not in FALSE_VALUES
    else:
        return None

    if subcommand == "stash":
        action = next(args, "push")  # Bare stash implies push.
        return "stash" if action in {"clear", "push", "save"} or action.startswith("-") else None
    if subcommand == "clean":
        return "clean"

    options, operands = parse_options(subcommand, args)
    tree_operand = not TREE_PATHSPECS.isdisjoint(operands)
    if subcommand == "add":
        pathless_update = not operands and bool({"-u", "--update"} & options)
        matched = tree_operand or pathless_update or bool({"-A", "--all"} & options)
    elif subcommand == "commit":
        matched = tree_operand or bool({"-a", "--all"} & options)
    elif subcommand in {"checkout", "restore"}:
        matched = tree_operand
    elif subcommand == "reset":
        matched = "--hard" in options
    elif subcommand in {"merge", "pull", "rebase"}:
        if "--no-autostash" in options:
            return None
        return "autostash" if "--autostash" in options or autostash_config else None
    elif subcommand == "push":
        matched = bool(FORCE_PUSH_FLAGS & options) or any(arg.startswith("+") for arg in operands)
    else:
        return None
    return subcommand if matched else None


def command_decision(script: str) -> tuple[str, str] | None:
    """Return the first (decision, reason) for any git invocation in a shell script.

    Force pushes get "ask" so the user can approve them; every other match is denied.
    """
    for _, words in walk_commands(script):
        if words and PurePath(words[0]).name == "git":
            rule = git_rule(words[1:])
            if rule:
                decision = "ask" if rule == "push" else "deny"
                return decision, f"`{shlex.join(words)}` {REASONS[rule]}."
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        command = payload["tool_input"]["command"]
        script = shlex.join(command) if isinstance(command, list) else command
        result = command_decision(script)
    except KeyError, TypeError, ValueError:
        return 0
    if result:
        emit_decision(*result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
