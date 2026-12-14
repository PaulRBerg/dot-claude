#!/usr/bin/env python3
"""Copy user prompts to the macOS clipboard for Raycast history.

Only matching interactive CLI sessions qualify. Drop generated events and
marked pastes before copying the remaining prose with compact provenance.

UserPromptSubmit hooks inject *stdout* into the model context on exit 0, so this
hook writes nothing to stdout — it only pbcopies as a side effect. Warnings go
to stderr and every error path exits 0 to avoid breaking the hook chain.

Set ``CLAUDE_CLIP_DEBUG=1`` to append raw stdin to ``.debug.jsonl`` (next to this
script) for a one-shot check of how prompts/pastes are represented.
"""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

# Absolute path: PATH-independent in the non-interactive hook shell. The pbcopy
# on PATH is just an `exec /usr/bin/pbcopy` shim anyway.
PBCOPY = "/usr/bin/pbcopy"

MAX_SESSION_BYTES = 64 * 1024
LONG_LINE_CHARS = 400
MAX_CHARS = 8000
MAX_LINES = 150
MIN_CHARS = 50  # Sanitized prompts shorter than this are too trivial to log.
SHORT_ID_CHARS = 8  # Length of the short session/ref id in the provenance prefix.
MAX_LABEL_CHARS = 32  # Max length of the repo label in the provenance prefix.

MARKER_RE = re.compile(
    r"\[(?:Pasted|code|(?:Pasted text|Image|\.\.\.Truncated text) #\d+(?: \+\d+ lines)?\.*"
    r"|Pasted Content [\d,]+ chars|codex-clipboard-[^\]\n]*\.png \d+x\d+)\]"
)
PASTE_BLOCK_RE = re.compile(
    r'<pasted_content(?:\s+id="([^"\n]*)")?\s*>.*?(?:</pasted_content(?:\s+id="\1")?\s*>|\Z)',
    re.DOTALL,
)

# Remove a fenced block through its matching closing fence.
FENCE_RE = re.compile(
    r"^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$",
    re.MULTILINE | re.DOTALL,
)

# An unterminated fence (e.g. a paste cut off mid-block): an opening fence
# through end of input.
UNTERMINATED_FENCE_RE = re.compile(
    r"^[ \t]*(?:`{3,}|~{3,}).*\Z",
    re.MULTILINE | re.DOTALL,
)

# Three or more consecutive newlines (excess blank lines).
BLANK_LINES_RE = re.compile(r"\n{3,}")
TERMINAL_ESCAPE_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])")
CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Characters not allowed in a compact metadata value (stripped from the prefix).
METADATA_VALUE_RE = re.compile(r"[^A-Za-z0-9._/@:-]+")
# Leading 8 hex digits of a UUID-like id (e.g. a session_id), used as a short id.
UUID_RE = re.compile(r"\b([0-9a-fA-F]{8})-[0-9a-fA-F-]{8,}\b")
# Trailing repo name in a git remote URL (tolerates optional ".git" or slash).
GIT_REMOTE_PATH_RE = re.compile(r"[:/]([^/:]+?)(?:\.git)?/?$")
CLIPBOARD_PREFIX_RE = re.compile(
    r"\A\s*\[repo:[^\]\n]+ (?:session|thread|ref):[^\]\n]+\]\s*", re.IGNORECASE
)
GENERATED_PROMPT_RE = re.compile(
    r"\A\s*"
    r"(?:<(?:subagent_notification|task-notification|send_user_message_question_reply)(?=[\s>])"
    r"|You are the unattended repair agent for Circadian\b)",
    re.IGNORECASE,
)

CWD_KEYS = ("cwd", "working_dir", "workingDirectory", "project_path", "projectPath")
SESSION_ID_KEYS = (
    "session_id",
    "sessionId",
    "conversation_id",
    "conversationId",
    "thread_id",
    "threadId",
)
NESTED_METADATA_KEYS = ("session", "conversation", "thread", "turn", "workspace")

NON_USER_SOURCES = {
    "agent",
    "assistant",
    "automation",
    "background",
    "codex_exec",
    "codex_exec_rs",
    "exec",
    "headless",
    "internal",
    "loop_wakeup",
    "schedule_wakeup",
    "scheduled",
    "sdk_cli",
    "sdk_py",
    "sdk_ts",
    "subagent",
    "system",
    "tool",
}


def _strip_terminal_controls(text: str) -> str:
    """Remove terminal responses and control bytes from captured prompt text."""
    text = TERMINAL_ESCAPE_RE.sub("", text)
    return CONTROL_CHARACTER_RE.sub("", text)


def sanitize_prompt(prompt: str) -> str:
    """Keep only prose, cutting the bounded head at whole-line boundaries."""
    text = _strip_terminal_controls(prompt).replace("\r\n", "\n").replace("\r", "\n")
    text = PASTE_BLOCK_RE.sub("", text)
    text = MARKER_RE.sub("", text)
    text = FENCE_RE.sub("", text)
    text = UNTERMINATED_FENCE_RE.sub("", text)
    text = CLIPBOARD_PREFIX_RE.sub("", text)
    # Check before a long line can hide the opening tag, and again after trimming.
    if GENERATED_PROMPT_RE.match(text):
        return ""
    text = "\n".join(line.rstrip() for line in text.split("\n") if len(line) <= LONG_LINE_CHARS)
    text = BLANK_LINES_RE.sub("\n\n", text).strip()
    if GENERATED_PROMPT_RE.match(text):
        return ""

    lines = text.split("\n", MAX_LINES)[:MAX_LINES]
    head = "\n".join(lines)
    if len(head) > MAX_CHARS:
        head = head[: MAX_CHARS + 1].rsplit("\n", 1)[0]
    return head.rstrip()


def _first_string(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    """Return the first non-empty string found at top level or one level deep."""
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    for parent_key in NESTED_METADATA_KEYS:
        parent = data.get(parent_key)
        if not isinstance(parent, dict):
            continue
        for key in keys:
            value = parent.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

    return ""


def _safe_metadata_value(value: str, max_chars: int) -> str:
    """Normalize a metadata value for a compact bracketed prefix."""
    text = re.sub(r"\s+", "-", value.strip())
    text = METADATA_VALUE_RE.sub("", text)
    return text[:max_chars].strip("-")


def _short_identifier(value: str) -> str:
    """Return a short readable identifier from a session/thread-ish value."""
    match = UUID_RE.search(value)
    if match:
        return match.group(1).lower()

    return _safe_metadata_value(value, SHORT_ID_CHARS)


def _session_cwd(data: dict[str, Any]) -> Path:
    """Return the session cwd from hook data when present, otherwise process cwd."""
    value = _first_string(data, CWD_KEYS)
    if not value:
        return Path.cwd()

    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def _git_output(cwd: Path, *args: str) -> str:
    """Run a short git query and return stripped stdout, or empty on failure."""
    try:
        return subprocess.check_output(
            ["git", "-C", str(cwd), *args],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1,
        ).strip()
    except OSError, subprocess.SubprocessError:
        return ""


def _repo_root(cwd: Path) -> Path:
    """Return the git root for cwd, falling back to cwd."""
    root = _git_output(cwd, "rev-parse", "--show-toplevel")
    if root:
        return Path(root)
    return cwd


def _repo_label(cwd: Path, repo_root: Path) -> str:
    """Return a compact repo label, preferring remote origin over folder name."""
    remote = _git_output(cwd, "config", "--get", "remote.origin.url")
    match = GIT_REMOTE_PATH_RE.search(remote)
    if match:
        label = _safe_metadata_value(match.group(1), MAX_LABEL_CHARS)
        if label:
            return label

    return _safe_metadata_value(repo_root.name or str(repo_root), MAX_LABEL_CHARS)


def _transcript_identifier(data: dict[str, Any]) -> str:
    """Return a short identifier from Claude's transcript path when available."""
    value = data.get("transcript_path")
    if not isinstance(value, str) or not value.strip():
        return ""

    return _short_identifier(Path(value).stem)


def _path_reference(path: Path) -> str:
    """Return a short stable reference for non-git directories."""
    try:
        value = str(path.resolve())
    except OSError:
        value = str(path)
    return hashlib.sha1(value.encode("utf-8"), usedforsecurity=False).hexdigest()[:SHORT_ID_CHARS]


def build_metadata_prefix(data: dict[str, Any]) -> str:
    """Build a short provenance prefix for clipboard history."""
    cwd = _session_cwd(data)
    repo_root = _repo_root(cwd)
    project = _repo_label(cwd, repo_root)

    parts = []
    if project:
        parts.append(f"repo:{project}")

    session_id = _short_identifier(_first_string(data, SESSION_ID_KEYS))
    transcript_id = _transcript_identifier(data)
    if session_id:
        parts.append(f"session:{session_id}")
    elif transcript_id:
        parts.append(f"session:{transcript_id}")
    else:
        ref = _git_output(cwd, "rev-parse", "--short=8", "HEAD")
        parts.append(f"ref:{ref or _path_reference(repo_root)}")

    return f"[{' '.join(parts)}]" if parts else ""


def _interactive_session(data: dict[str, Any]) -> bool:
    """Match Claude's local CLI registration before trusting a prompt event."""
    pid = os.environ.get("CLAUDE_PID", "")
    session_id = data.get("session_id")
    if "CLAUDE_JOB_DIR" in os.environ or not re.fullmatch(r"[1-9][0-9]{0,9}", pid):
        return False
    if not isinstance(session_id, str) or not session_id.strip() or int(pid) > 0xFFFFFFFF:
        return False

    config = os.environ.get("CLAUDE_CONFIG_DIR")
    root = Path(config) if config else Path.home() / ".claude"
    path = root / "sessions" / f"{pid}.json"
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return False
            raw = file.read(MAX_SESSION_BYTES + 1)
        if len(raw) > MAX_SESSION_BYTES:
            return False
        record = json.loads(raw)
    except OSError, ValueError, RecursionError:
        return False
    return (
        isinstance(record, dict)
        and type(record.get("pid")) is int
        and record["pid"] == int(pid)
        and record.get("sessionId") == session_id
        and record.get("kind") == "interactive"
        and record.get("entrypoint") == "cli"
    )


def _should_skip_prompt_event(data: dict[str, Any]) -> bool:
    """Exclude delegated and automated submissions even within a live session."""
    if data.get("agent_id"):
        return True
    for key in (
        "source",
        "origin",
        "originator",
        "client",
        "prompt_source",
        "event_source",
        "role",
        "entrypoint",
    ):
        source = data.get(key)
        if isinstance(source, str) and source.strip().lower().replace("-", "_") in NON_USER_SOURCES:
            return True
    transcript = data.get("transcript_path")
    if isinstance(transcript, str):
        path = Path(transcript)
        if path.parent.name == "subagents" and path.name.startswith("agent-"):
            return True
    return not _interactive_session(data)


def format_clipboard_prompt(prompt: str, data: dict[str, Any]) -> str:
    """Sanitize a prompt and prepend compact source metadata.

    Short prompts (sanitized content under ``MIN_CHARS``) are dropped — the
    metadata prefix doesn't count toward the floor — so trivial one-liners don't
    flood clipboard history.
    """
    if _should_skip_prompt_event(data):
        return ""

    text = sanitize_prompt(prompt)
    if len(" ".join(text.split())) < MIN_CHARS:
        return ""

    try:
        prefix = build_metadata_prefix(data)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"Warning: metadata prefix failed: {e}", file=sys.stderr)
        return text
    return f"{prefix}\n{text}" if prefix else text


def _maybe_debug(raw: str) -> None:
    """Append raw stdin to a debug log when CLAUDE_CLIP_DEBUG=1 (best effort)."""
    if os.environ.get("CLAUDE_CLIP_DEBUG") != "1":
        return
    try:
        debug_path = Path(__file__).parent / ".debug.jsonl"
        with debug_path.open("a", encoding="utf-8") as fh:
            fh.write(raw.strip() + "\n")
    except OSError:
        pass


def main() -> None:
    """Main hook entry point."""
    raw = sys.stdin.read()
    _maybe_debug(raw)

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit(0)  # Invalid input, don't break the hook chain.

    if not isinstance(data, dict):
        sys.exit(0)  # Valid JSON but not the expected object.

    prompt = data.get("prompt", "")
    if not isinstance(prompt, str):
        sys.exit(0)
    try:
        text = format_clipboard_prompt(prompt, data)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"Warning: prompt filtering failed: {e}", file=sys.stderr)
        sys.exit(0)
    if not text:
        sys.exit(0)  # Nothing meaningful; don't clobber the clipboard.

    # capture_output keeps pbcopy's stdout/stderr off our stdout — hook stdout is
    # injected into the model context, so it must stay empty. encoding is pinned
    # to UTF-8 so non-ASCII prompts can't raise UnicodeEncodeError when the hook
    # shell lacks a UTF-8 locale.
    try:
        result = subprocess.run(
            [PBCOPY],
            input=text,
            encoding="utf-8",
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        print(f"Warning: pbcopy failed: {e}", file=sys.stderr)
        sys.exit(0)

    if result.returncode != 0:
        print(
            f"Warning: pbcopy exited {result.returncode}: {result.stderr.strip()}",
            file=sys.stderr,
        )

    sys.exit(0)


if __name__ == "__main__":
    main()
