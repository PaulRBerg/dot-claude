"""Unit tests for copy_prompt_to_clipboard.py hook."""

import json
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import copy_prompt_to_clipboard as hook
import pytest

# A prompt that survives sanitization unchanged and clears MIN_CHARS, so it
# exercises the copy path rather than the short-prompt floor.
LONG_PROMPT = (
    "Please review the authentication refactor and confirm the session handling, "
    "token refresh, and error paths behave correctly across every supported provider "
    "before we merge this into the main branch and cut the next release."
)

TASK_NOTIFICATION_PROMPT = """<task-notification>
<task-id>a260896bd64023e94</task-id>
<tool-use-id>toolu_01H9VhksTUfcNuAjQhnpJgQX</tool-use-id>
<output-file>/private/tmp/claude-501/tasks/a260896bd64023e94.output</output-file>
<status>completed</status>
<summary>Agent "Explore onchain exporter conventions" finished</summary>
<result>Structured facts below.</result>
</task-notification>"""

OSC_COLOR_RESPONSE = "\x1b]11;rgb:2f4f/3403/3f33\x1b\\"


SESSION_ID = "00893aaf-19fa-41d2-8238-13269b9b3ca0"
PROMPT_ID = "05a02ee3-049e-46ae-ba8b-948ebf3ab578"
SESSION = {"session_id": SESSION_ID, "prompt_id": PROMPT_ID}
TYPED = {
    "type": "user",
    "sessionId": SESSION_ID,
    "promptId": PROMPT_ID,
    "turnOrigin": "human",
    "promptSource": "typed",
    "origin": {"kind": "human"},
    "isSidechain": False,
}
RECORD = {"pid": 123, "sessionId": SESSION_ID, "kind": "interactive", "entrypoint": "cli"}


@pytest.fixture(autouse=True)
def session_file(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_PID", "123")
    monkeypatch.delenv("CLAUDE_JOB_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CLIP_DEBUG", raising=False)
    path = tmp_path / "sessions" / "123.json"
    path.parent.mkdir()
    path.write_text(json.dumps(RECORD))
    transcript = tmp_path / f"{SESSION_ID}.jsonl"
    transcript.write_text(json.dumps(TYPED) + "\n")
    monkeypatch.setitem(SESSION, "transcript_path", str(transcript))
    return path


class TestSanitizePrompt:
    """Test sanitize_prompt() and its pipeline."""

    def test_preserves_normal_prompt(self):
        """Test that ordinary prose (incl. markdown) passes through untouched."""
        assert hook.sanitize_prompt("hello **world**") == "hello **world**"

    def test_preserves_non_ascii(self):
        """Test that non-ASCII text survives sanitization unchanged."""
        assert hook.sanitize_prompt("café — 日本語 → ✓") == "café — 日本語 → ✓"

    @pytest.mark.parametrize(
        "fragment",
        [
            "~~~py\nsecret\n~~~",
            "<pasted_content>secret</pasted_content>",
            "[Pasted]",
            "[code]",
            "[Pasted text #1 +50 lines]",
            "[Image #2]",
            "[...Truncated text #3 +9 lines...]",
            "[Pasted Content 1,000 chars]",
            "[codex-clipboard-abc.png 500x400]",
            '<pasted_content id="1">secret\nmore</pasted_content id="1">',
            '<pasted_content id="2">secret</pasted_content>',
            '<pasted_content id="1">example </pasted_content id="2">secret</pasted_content id="1">',
            "```ts\nconst x = 1;\n```",
            "````md\n```\nnested\n```\n````",
            "x" * (hook.LONG_LINE_CHARS + 1),
        ],
    )
    def test_removes_fragment_only(self, fragment):
        assert hook.sanitize_prompt(fragment) == ""
        assert hook.sanitize_prompt(f"before\n{fragment}\nafter").split() == ["before", "after"]

    @pytest.mark.parametrize("opening", ["```python", '<pasted_content id="123">'])
    def test_unterminated_block(self, opening):
        assert hook.sanitize_prompt(f"see this\n{opening}\nsecret") == "see this"

    def test_boundaries(self):
        lines = [f"line{i}" for i in range(200)]
        assert hook.sanitize_prompt("\n".join(lines)) == "\n".join(lines[: hook.MAX_LINES])
        line = "x" * hook.LONG_LINE_CHARS
        assert hook.sanitize_prompt("\n".join([line] * 20)) == "\n".join([line] * 19)

    def test_squeezes_blank_lines(self):
        """Test that runs of 3+ newlines collapse to a single blank line."""
        assert hook.sanitize_prompt("a\n\n\n\n\nb") == "a\n\nb"

    def test_strips_terminal_control_traffic(self):
        """Test terminal color responses and C0 bytes are not copied."""
        prompt = f"p{OSC_COLOR_RESPONSE}resent\x00 text"
        assert hook.sanitize_prompt(prompt) == "present text"

    def test_empty_after_sanitize_returns_empty(self):
        """Test that whitespace-only input sanitizes to an empty string."""
        assert hook.sanitize_prompt("   \n\n   ") == ""


def _local_git(cwd: Path, *args: str) -> str:
    """A local checkout with a commit and no origin."""
    return {"--show-toplevel": "/tmp/work/my repo", "HEAD": "dd66016a"}.get(args[-1], "")


class TestMetadataPrefix:
    def test_builds_metadata_with_session_id(self):
        data = {"cwd": "/tmp/work/my repo/subdir", **SESSION}
        with patch.object(hook, "_git_output", side_effect=_local_git):
            assert hook.build_metadata_prefix(data) == "[repo:my-repo session:00893aaf]"

    def test_prefers_remote_repo_name(self):
        data = {"cwd": "/tmp/work/.claude", **SESSION}
        remote = "git@github.com:PaulRBerg/dot-claude.git"
        with patch.object(hook, "_git_output", return_value=remote) as git:
            assert hook.build_metadata_prefix(data) == "[repo:dot-claude session:00893aaf]"
        git.assert_called_once_with(Path(data["cwd"]), "config", "--get", "remote.origin.url")

    @pytest.mark.parametrize(
        "data,expected",
        [
            ({"session": {"sessionId": "claude-session-1234567890"}}, "claude-s"),
            (
                {"transcript_path": "/Users/me/.claude/projects/demo/00893aaf-19fa.jsonl"},
                "00893aaf",
            ),
            (
                {**SESSION, "thread_id": "ignored", "transcript_path": "/tmp/other.jsonl"},
                "00893aaf",
            ),
        ],
    )
    def test_session_id_precedence(self, data, expected):
        with patch.object(hook, "_git_output", return_value=""):
            prefix = hook.build_metadata_prefix({"cwd": "/tmp/work/demo", **data})
        assert prefix == f"[repo:demo session:{expected}]"

    def test_builds_metadata_with_git_ref_when_session_missing(self):
        data = {"cwd": "/tmp/work/my repo/subdir"}
        with patch.object(hook, "_git_output", side_effect=_local_git):
            assert hook.build_metadata_prefix(data) == "[repo:my-repo ref:dd66016a]"

    def test_builds_metadata_with_path_ref_when_git_unavailable(self):
        data = {"cwd": "/tmp/work/demo"}
        with (
            patch.object(hook, "_git_output", return_value=""),
            patch.object(hook, "_path_reference", return_value="deadbeef") as path_ref,
        ):
            assert hook.build_metadata_prefix(data) == "[repo:demo ref:deadbeef]"
        path_ref.assert_called_once_with(Path(data["cwd"]))

    def test_formats_clipboard_prompt_with_metadata(self):
        """Test formatter prepends metadata to sanitized prompt."""
        with patch.object(
            hook,
            "build_metadata_prefix",
            return_value="[repo:demo session:00893aaf]",
        ):
            assert (
                hook.format_clipboard_prompt(LONG_PROMPT, SESSION)
                == f"[repo:demo session:00893aaf]\n{LONG_PROMPT}"
            )

    def test_format_skips_short_prompt(self):
        """Test that prompts under MIN_CHARS are dropped before metadata."""
        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            assert hook.format_clipboard_prompt("hello **world**", SESSION) == ""
            mock_prefix.assert_not_called()

    def test_format_skips_metadata_when_prompt_is_empty(self):
        """Test empty prompts never build metadata or touch clipboard text."""
        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            assert hook.format_clipboard_prompt("   \n", SESSION) == ""
            mock_prefix.assert_not_called()

    def test_format_skips_task_notification(self):
        """Test Claude's internal task envelopes never reach clipboard history."""
        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            assert hook.format_clipboard_prompt(TASK_NOTIFICATION_PROMPT, SESSION) == ""
            mock_prefix.assert_not_called()

    def test_format_skips_task_notification_split_by_terminal_response(self):
        """Test terminal traffic inside the opening tag cannot evade filtering."""
        prompt = TASK_NOTIFICATION_PROMPT.replace(
            "<task-notification>",
            f"<task-notifi{OSC_COLOR_RESPONSE}cation>",
            1,
        )

        with patch.object(hook, "build_metadata_prefix") as mock_prefix:
            assert hook.format_clipboard_prompt(prompt, SESSION) == ""
            mock_prefix.assert_not_called()

    def test_format_keeps_user_prompt_that_mentions_task_notification(self):
        """Test ordinary requests containing the tag literal remain eligible."""
        prompt = (
            "Fix the clipboard hook so an internal <task-notification> envelope "
            "is not copied. Keep ordinary user prompts containing that literal "
            "tag, including this request, and add focused regression coverage."
        )

        with patch.object(hook, "build_metadata_prefix", return_value=""):
            assert hook.format_clipboard_prompt(prompt, SESSION) == prompt


@pytest.fixture
def pbcopy():
    with patch.object(hook.subprocess, "run") as run:
        run.return_value.returncode = 0
        yield run


def run_hook(event, capsys):
    raw = event if isinstance(event, str) else json.dumps(event)
    with (
        patch.object(hook.sys, "stdin", StringIO(raw)),
        patch.object(hook, "_git_output", return_value="git@example.org:work/demo.git"),
        pytest.raises(SystemExit) as result,
    ):
        hook.main()
    assert result.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    return captured.err


@pytest.mark.parametrize("prompt_source", ["typed", "queued"])
def test_copies_sanitized_prompt(prompt_source, pbcopy, capsys):
    Path(SESSION["transcript_path"]).write_text(
        json.dumps({**TYPED, "promptSource": prompt_source})
    )
    prompt = f'[Pasted]\n{LONG_PROMPT}\n<pasted_content id="1">secret</pasted_content>'
    assert run_hook({**SESSION, "prompt": prompt}, capsys) == ""
    pbcopy.assert_called_once()
    assert pbcopy.call_args.args[0] == [hook.PBCOPY]
    assert pbcopy.call_args.kwargs["input"] == f"[repo:demo session:00893aaf]\n{LONG_PROMPT}"


@pytest.mark.parametrize("event", ["not valid json{", "123", SESSION, {**SESSION, "prompt": 123}])
def test_invalid_input_skips_copy(event, pbcopy, capsys):
    assert run_hook(event, capsys) == ""
    pbcopy.assert_not_called()


def test_handles_pbcopy_failure(pbcopy, capsys):
    pbcopy.side_effect = OSError("pbcopy not found")
    stderr = run_hook({**SESSION, "prompt": LONG_PROMPT}, capsys)
    assert "Warning: pbcopy failed: pbcopy not found" in stderr


def test_handles_pbcopy_nonzero_exit(pbcopy, capsys):
    pbcopy.return_value.returncode = 1
    pbcopy.return_value.stderr = "nope"
    stderr = run_hook({**SESSION, "prompt": LONG_PROMPT}, capsys)
    assert "Warning: pbcopy exited 1: nope" in stderr


def test_metadata_failure_copies_sanitized_prompt(pbcopy, capsys):
    prompt = LONG_PROMPT + "\n```\nsecret\n```"
    with patch.object(hook, "build_metadata_prefix", side_effect=RuntimeError("boom")):
        stderr = run_hook({**SESSION, "prompt": prompt}, capsys)
    assert pbcopy.call_args.kwargs["input"] == LONG_PROMPT
    assert "Warning: metadata prefix failed" in stderr


@pytest.mark.parametrize(
    "metadata",
    [
        {"agent_id": "child", "agent_type": "Explore"},
        {"transcript_path": "/tmp/session/subagents/agent-child.jsonl"},
        {"prompt_id": None},
        {"prompt_id": ""},
        {"transcript_path": None},
        {"source": "loop_wakeup"},
        {"source": "schedule_wakeup"},
        {"source": "automation"},
        {"client": "codex-exec"},
        {"origin": "exec"},
        {"session_id": None},
        {"session_id": "other"},
        {"prompt": "   "},
        {"prompt": TASK_NOTIFICATION_PROMPT},
        {"prompt": TASK_NOTIFICATION_PROMPT.replace("notifi", f"notifi{OSC_COLOR_RESPONSE}", 1)},
        {"prompt": f"[repo:demo thread:123]\n<send_user_message_question_reply>{LONG_PROMPT}"},
        {"prompt": f"<send_user_message_{OSC_COLOR_RESPONSE}question_reply>{LONG_PROMPT}"},
        {"prompt": f"<subagent_notification>{LONG_PROMPT}"},
        {"prompt": f"You are the unattended repair agent for Circadian. {LONG_PROMPT}"},
        {"prompt": "[Pasted]" * 10 + "x" * 49},
        {"prompt": "[repo:example-with-a-long-project-name session:01234567]\n[Pasted]"},
        {"prompt": "Go" + " [Pasted]" * 60 + "yes"},
        {
            "prompt": "[Pasted]\n<send_user_message_question_reply>\n[Pasted]\n</send_user_message_question_reply>"
        },
    ],
)
def test_excluded_events_never_reach_metadata_or_clipboard(metadata, pbcopy, capsys):
    data = {**SESSION, "prompt": LONG_PROMPT, **metadata}
    with patch.object(hook, "build_metadata_prefix", side_effect=RuntimeError("boom")) as prefix:
        assert run_hook(data, capsys) == ""
    prefix.assert_not_called()
    pbcopy.assert_not_called()


@pytest.mark.parametrize(
    "updates",
    [
        {
            "turnOrigin": "scheduled",
            "promptSource": "system",
            "scheduledTaskId": "test",
            "origin": None,
        },
        {"turnOrigin": "peer", "promptSource": "system", "origin": {"kind": "peer"}},
        {"turnOrigin": None},
        {"turnOrigin": "scheduled"},
        {"promptSource": "system"},
        {"promptSource": "unknown"},
        {"origin": {"kind": "automation"}},
        {"origin": None},
        {"isSidechain": True},
        {"isMeta": True},
        {"sessionId": "other"},
    ],
)
@pytest.mark.parametrize("prompt_source", ["typed", "queued"])
def test_requires_human_turn_in_same_session(updates, prompt_source, pbcopy, capsys):
    Path(SESSION["transcript_path"]).write_text(
        json.dumps({**TYPED, "promptSource": prompt_source, **updates})
    )
    assert run_hook({**SESSION, "prompt": LONG_PROMPT}, capsys) == ""
    pbcopy.assert_not_called()


@pytest.mark.parametrize("image_bytes", [0, 1024 * 1024])
def test_copies_typed_turn_followed_by_records_sharing_its_prompt_id(image_bytes, pbcopy, capsys):
    turn = {**TYPED, "message": {"content": [{"type": "image", "data": "A" * image_bytes}]}}
    follower = {key: TYPED[key] for key in ("type", "sessionId", "promptId", "isSidechain")}
    rows = [{**TYPED, "promptId": "previous"}, turn, {**follower, "isMeta": True}, follower]
    Path(SESSION["transcript_path"]).write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert run_hook({**SESSION, "prompt": LONG_PROMPT}, capsys) == ""
    pbcopy.assert_called_once()


@pytest.mark.parametrize(("origin", "copies"), [("human", 1), ("scheduled", 0)])
def test_slash_command_without_prompt_source_copies_only_human_turns(
    origin, copies, pbcopy, capsys
):
    row = {key: value for key, value in TYPED.items() if key != "promptSource"}
    Path(SESSION["transcript_path"]).write_text(json.dumps({**row, "turnOrigin": origin}))
    assert run_hook({**SESSION, "prompt": f"/review {LONG_PROMPT}"}, capsys) == ""
    assert pbcopy.call_count == copies


def test_records_without_turn_origin_never_copy(pbcopy, capsys):
    row = {key: value for key, value in TYPED.items() if key != "turnOrigin"}
    Path(SESSION["transcript_path"]).write_text(json.dumps(row))
    with patch.object(hook.time, "sleep"):
        assert run_hook({**SESSION, "prompt": LONG_PROMPT}, capsys) == ""
    pbcopy.assert_not_called()


def test_stale_or_incomplete_turn_never_copies(pbcopy, capsys):
    previous = {**TYPED, "promptId": "previous"}
    Path(SESSION["transcript_path"]).write_text(
        json.dumps(previous) + "\n" + json.dumps(TYPED)[:-1]
    )
    with patch.object(hook.time, "sleep"):
        assert run_hook({**SESSION, "prompt": LONG_PROMPT}, capsys) == ""
    pbcopy.assert_not_called()


def test_waits_for_current_turn(pbcopy, capsys):
    transcript = Path(SESSION["transcript_path"])
    transcript.rename(transcript.with_suffix(".other"))
    with patch.object(
        hook.time, "sleep", side_effect=lambda _: transcript.write_text(json.dumps(TYPED))
    ):
        assert run_hook({**SESSION, "prompt": LONG_PROMPT}, capsys) == ""
    pbcopy.assert_called_once()


@pytest.mark.parametrize(
    "updates",
    [
        {"kind": "background"},
        {"entrypoint": "sdk-cli"},
        {"entrypoint": "claude-desktop"},
        {"pid": 42},
        {"pid": "123"},
        {"pid": 123.0},
        {"sessionId": ""},
        {"sessionId": "other"},
    ],
)
def test_mismatched_session(session_file, updates):
    session_file.write_text(json.dumps({**RECORD, **updates}))
    assert hook.format_clipboard_prompt(LONG_PROMPT, SESSION) == ""


@pytest.mark.parametrize("raw", [b"{", b"[]", b"\xff", json.dumps(RECORD).encode() + b" " * 65536])
def test_invalid_session(session_file, raw):
    session_file.write_bytes(raw)
    assert hook.format_clipboard_prompt(LONG_PROMPT, SESSION) == ""


def test_missing_or_symlink_session(session_file):
    target = session_file.rename(session_file.with_suffix(".other"))
    assert hook.format_clipboard_prompt(LONG_PROMPT, SESSION) == ""
    session_file.symlink_to(target)
    assert hook.format_clipboard_prompt(LONG_PROMPT, SESSION) == ""


@pytest.mark.parametrize(
    "key,value",
    [
        ("CLAUDE_PID", ""),
        ("CLAUDE_PID", "../sessions/123"),
        ("CLAUDE_JOB_DIR", ""),
    ],
)
def test_invalid_environment(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert hook.format_clipboard_prompt(LONG_PROMPT, SESSION) == ""


def test_default_config_dir(monkeypatch, session_file, tmp_path):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    session_file.parent.rename(tmp_path / ".claude" / "sessions")
    with patch.object(hook, "build_metadata_prefix", return_value=""):
        assert hook.format_clipboard_prompt("x" * 50, SESSION) == "x" * 50


def test_incidental_mentions_survive():
    prompt = (
        "Explain why <send_user_message_question_reply> and the phrase "
        "'You are the unattended repair agent for Circadian' appear here."
    )
    with patch.object(hook, "build_metadata_prefix", return_value=""):
        assert hook.format_clipboard_prompt(prompt, SESSION) == prompt


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"agent_type": "security-reviewer"},
        {"agent_id": None},
        {"agent_id": ""},
    ],
)
def test_user_prompt_survives_agent_profile_and_empty_agent_id(metadata):
    with patch.object(hook, "build_metadata_prefix", return_value=""):
        assert hook.format_clipboard_prompt(LONG_PROMPT, {**SESSION, **metadata}) == LONG_PROMPT
