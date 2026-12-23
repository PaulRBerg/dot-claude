#!/usr/bin/env python3
"""Copy interactive Claude Code prompt prose to Raycast clipboard history.

UserPromptSubmit sends stdout to the model. Keep it empty, warn on stderr,
and exit successfully even if the clipboard is unavailable.
"""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PBCOPY = "/usr/bin/pbcopy"

MAX_SESSION_BYTES = 64 * 1024
# Prompt records embed pasted images as base64.
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
LONG_LINE_CHARS = 400
MAX_CHARS = 8000
MAX_LINES = 150
MIN_CHARS = 50
SHORT_ID_CHARS = 8
MAX_LABEL_CHARS = 32

MARKER_RE = re.compile(
    r"\[(?:Pasted|code|(?:Pasted text|Image|\.\.\.Truncated text) #\d+(?: \+\d+ lines)?\.*"
    r"|Pasted Content [\d,]+ chars|codex-clipboard-[^\]\n]*\.png \d+x\d+)\]"
)
PASTE_BLOCK_RE = re.compile(
    r'<pasted_content(?:\s+id="([^"\n]*)")?\s*>.*?(?:</pasted_content(?:\s+id="\1")?\s*>|\Z)',
    re.DOTALL,
)

FENCE_RE = re.compile(
    r"^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
UNTERMINATED_FENCE_RE = re.compile(
    r"^[ \t]*(?:`{3,}|~{3,}).*\Z",
    re.MULTILINE | re.DOTALL,
)
BLANK_LINES_RE = re.compile(r"\n{3,}")
TERMINAL_ESCAPE_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])")
CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
METADATA_VALUE_RE = re.compile(r"[^A-Za-z0-9._/@:-]+")
UUID_RE = re.compile(r"\b([0-9a-fA-F]{8})-[0-9a-fA-F-]{8,}\b")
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


def sanitize_prompt(prompt: str) -> str:
    """Keep only prose, cutting the bounded head at whole-line boundaries."""
    text = TERMINAL_ESCAPE_RE.sub("", prompt)
    text = CONTROL_CHARACTER_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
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
    """Prefer top-level fields, then the named children in order."""
    for record in (data, *(data.get(key) for key in NESTED_METADATA_KEYS)):
        if not isinstance(record, dict):
            continue
        for key in keys:
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _safe_metadata_value(value: str, max_chars: int) -> str:
    """Normalize a metadata value for a compact bracketed prefix."""
    text = re.sub(r"\s+", "-", value.strip())
    text = METADATA_VALUE_RE.sub("", text)
    return text[:max_chars].strip("-")


def _short_identifier(value: str) -> str:
    """Shorten a UUID or plain identifier for clipboard history."""
    match = UUID_RE.search(value)
    if match:
        return match.group(1).lower()

    return _safe_metadata_value(value, SHORT_ID_CHARS)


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


def _session_identifier(data: dict[str, Any]) -> str:
    """Use the transcript filename only when the session ID is unusable."""
    session_id = _short_identifier(_first_string(data, SESSION_ID_KEYS))
    if session_id:
        return session_id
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
    """Prefer the remote name and session ID, falling back to local Git or path data."""
    cwd = Path(_first_string(data, CWD_KEYS)).expanduser().absolute()
    remote = _git_output(cwd, "config", "--get", "remote.origin.url")
    match = GIT_REMOTE_PATH_RE.search(remote)
    project = _safe_metadata_value(match.group(1), MAX_LABEL_CHARS) if match else ""

    session_id = _session_identifier(data)
    if session_id:
        reference = f"session:{session_id}"
    else:
        head = _git_output(cwd, "rev-parse", "--short=8", "HEAD")
        reference = f"ref:{head}" if head else ""

    if not project or not reference:
        root = Path(_git_output(cwd, "rev-parse", "--show-toplevel") or cwd)
        project = project or _safe_metadata_value(root.name or str(root), MAX_LABEL_CHARS)
        reference = reference or f"ref:{_path_reference(root)}"

    return f"[repo:{project} {reference}]" if project else f"[{reference}]"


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


def _human_turn(path: Path, session_id: str, prompt_id: str) -> bool | None:
    """Verify human turn provenance, returning None while the record is pending."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                return False
            start = max(0, info.st_size - TRANSCRIPT_TAIL_BYTES)
            file.seek(start)
            lines = file.read(TRANSCRIPT_TAIL_BYTES).splitlines()
    except FileNotFoundError:
        return None
    except OSError, ValueError:
        return False

    # Ignore the potentially truncated first line. Never match by prompt text.
    marker = prompt_id.encode()
    for line in reversed(lines[1:] if start else lines):
        if marker not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError, RecursionError:
            continue
        if (
            not isinstance(row, dict)
            or row.get("type") != "user"
            or row.get("promptId") != prompt_id
            # Image-source and tool-result records share the ID but open no turn.
            or "turnOrigin" not in row
        ):
            continue
        origin = row.get("origin")
        return (
            row.get("sessionId") == session_id
            and row.get("turnOrigin") == "human"
            # Slash commands omit promptSource; scheduled ones keep their turnOrigin.
            and row.get("promptSource", "typed") in ("typed", "queued")
            and isinstance(origin, dict)
            and origin.get("kind") == "human"
            and not row.get("isSidechain")
            and not row.get("isMeta")
        )
    return None


def _is_user_prompt(data: dict[str, Any]) -> bool:
    """Exclude delegated and automated submissions even within a live session."""
    if data.get("agent_id"):
        return False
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
            return False
    transcript = data.get("transcript_path")
    prompt_id = data.get("prompt_id")
    if not isinstance(transcript, str) or not isinstance(prompt_id, str) or not prompt_id.strip():
        return False
    path = Path(transcript)
    if path.parent.name == "subagents" or not _interactive_session(data):
        return False

    # UserPromptSubmit runs before the transcript flush. This hook runs async
    # so Claude can finish writing the turn while we wait for its provenance.
    for _ in range(20):
        human = _human_turn(path, data["session_id"], prompt_id)
        if human is not None:
            return human
        time.sleep(0.1)
    return False


def format_clipboard_prompt(prompt: str, data: dict[str, Any]) -> str:
    """Sanitize a prompt and prepend compact source metadata."""
    if not _is_user_prompt(data):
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
        sys.exit(0)

    if not isinstance(data, dict):
        sys.exit(0)

    prompt = data.get("prompt", "")
    if not isinstance(prompt, str):
        sys.exit(0)
    try:
        text = format_clipboard_prompt(prompt, data)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"Warning: prompt filtering failed: {e}", file=sys.stderr)
        sys.exit(0)
    if not text:
        sys.exit(0)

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
