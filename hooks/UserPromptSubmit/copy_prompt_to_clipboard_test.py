"""Unit tests for copy_prompt_to_clipboard.py hook."""

import json
from io import StringIO
from unittest.mock import MagicMock, patch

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
SESSION = {"session_id": SESSION_ID}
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


class TestMetadataPrefix:
    """Test compact clipboard provenance metadata."""

    def test_builds_metadata_with_session_id(self):
        """Test that Claude's session_id is shortened into the prefix."""
        data = {
            "cwd": "/tmp/work/my repo/subdir",
            "session_id": "00893aaf-19fa-41d2-8238-13269b9b3ca0",
        }

        with patch.object(hook, "_git_output", side_effect=["/tmp/work/my repo", ""]):
            assert hook.build_metadata_prefix(data) == "[repo:my-repo session:00893aaf]"

    def test_prefers_remote_repo_name(self):
        """Test that git remote names beat ambiguous folder names."""
        data = {
            "cwd": "/tmp/work/.claude",
            "session_id": "00893aaf-19fa-41d2-8238-13269b9b3ca0",
        }

        with patch.object(
            hook,
            "_git_output",
            side_effect=[
                "/tmp/work/.claude",
                "git@github.com:PaulRBerg/dot-claude.git",
            ],
        ):
            assert hook.build_metadata_prefix(data) == "[repo:dot-claude session:00893aaf]"

    def test_builds_metadata_with_nested_session_id(self):
        """Test that one-level nested metadata is accepted."""
        data = {
            "cwd": "/tmp/work/demo",
            "session": {"sessionId": "claude-session-1234567890"},
        }

        with patch.object(hook, "_git_output", side_effect=["/tmp/work/demo", ""]):
            assert hook.build_metadata_prefix(data) == "[repo:demo session:claude-s]"

    def test_builds_metadata_with_transcript_path_when_session_missing(self):
        """Test transcript path stem is a useful session fallback."""
        data = {
            "cwd": "/tmp/work/demo",
            "transcript_path": "/Users/me/.claude/projects/demo/00893aaf-19fa.jsonl",
        }

        with patch.object(hook, "_git_output", side_effect=["/tmp/work/demo", ""]):
            assert hook.build_metadata_prefix(data) == "[repo:demo session:00893aaf]"

    def test_builds_metadata_with_git_ref_when_session_missing(self):
        """Test git HEAD is used when no session-like id exists."""
        data = {"cwd": "/tmp/work/demo"}

        with patch.object(
            hook,
            "_git_output",
            side_effect=["/tmp/work/demo", "", "dd66016a"],
        ):
            assert hook.build_metadata_prefix(data) == "[repo:demo ref:dd66016a]"

    def test_builds_metadata_with_path_ref_when_git_unavailable(self):
        """Test non-git directories still get a short stable reference."""
        data = {"cwd": "/tmp/work/demo"}

        with (
            patch.object(hook, "_git_output", return_value=""),
            patch.object(hook, "_path_reference", return_value="deadbeef"),
        ):
            assert hook.build_metadata_prefix(data) == "[repo:demo ref:deadbeef]"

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


class TestMain:
    """Test main() entry point."""

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_copies_sanitized_prompt(self, mock_stdin, mock_run):
        """Test that the sanitized prompt is piped to pbcopy."""
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        mock_stdin.write(
            json.dumps(
                {
                    **SESSION,
                    "prompt": f'[Pasted]\n{LONG_PROMPT}\n<pasted_content id="1">secret</pasted_content>',
                }
            )
        )
        mock_stdin.seek(0)

        with (
            patch.object(
                hook,
                "build_metadata_prefix",
                return_value="[repo:demo session:00893aaf]",
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            hook.main()

        assert exc_info.value.code == 0
        mock_run.assert_called_once()
        assert mock_run.call_args.args[0] == [hook.PBCOPY]
        assert mock_run.call_args.kwargs["input"] == f"[repo:demo session:00893aaf]\n{LONG_PROMPT}"

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_writes_nothing_to_stdout(self, mock_stdin, mock_run, capsys):
        """Test stdout discipline — the hook must emit nothing on stdout."""
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        mock_stdin.write(json.dumps({**SESSION, "prompt": LONG_PROMPT}))
        mock_stdin.seek(0)

        with (
            patch.object(
                hook,
                "build_metadata_prefix",
                return_value="[repo:demo session:00893aaf]",
            ),
            pytest.raises(SystemExit),
        ):
            hook.main()

        assert capsys.readouterr().out == ""

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_skips_pbcopy_when_empty(self, mock_stdin, mock_run):
        """Test that an empty-after-sanitize prompt does not touch the clipboard."""
        mock_stdin.write(json.dumps({**SESSION, "prompt": "   "}))
        mock_stdin.seek(0)

        with (
            patch.object(hook, "build_metadata_prefix") as mock_prefix,
            pytest.raises(SystemExit) as exc_info,
        ):
            hook.main()

        assert exc_info.value.code == 0
        mock_run.assert_not_called()
        mock_prefix.assert_not_called()

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_skips_pbcopy_when_prompt_missing(self, mock_stdin, mock_run):
        """Test that a missing prompt key is treated as empty and skipped."""
        mock_stdin.write(json.dumps({"session_id": "abc"}))
        mock_stdin.seek(0)

        with pytest.raises(SystemExit) as exc_info:
            hook.main()

        assert exc_info.value.code == 0
        mock_run.assert_not_called()

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_skips_pbcopy_for_task_notification(self, mock_stdin, mock_run):
        """Test internal task envelopes do not invoke pbcopy."""
        mock_stdin.write(json.dumps({**SESSION, "prompt": TASK_NOTIFICATION_PROMPT}))
        mock_stdin.seek(0)

        with pytest.raises(SystemExit) as exc_info:
            hook.main()

        assert exc_info.value.code == 0
        mock_run.assert_not_called()

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_skips_pbcopy_for_control_corrupted_task_notification(
        self,
        mock_stdin,
        mock_run,
    ):
        """Test terminal responses inside an envelope never invoke pbcopy."""
        prompt = TASK_NOTIFICATION_PROMPT.replace(
            "<task-notification>",
            f"<task-notifi{OSC_COLOR_RESPONSE}cation>",
            1,
        )
        mock_stdin.write(json.dumps({**SESSION, "prompt": prompt}))
        mock_stdin.seek(0)

        with pytest.raises(SystemExit) as exc_info:
            hook.main()

        assert exc_info.value.code == 0
        mock_run.assert_not_called()

    @patch("sys.stdin", new_callable=StringIO)
    def test_exits_on_invalid_json(self, mock_stdin):
        """Test graceful exit on invalid JSON."""
        mock_stdin.write("not valid json{")
        mock_stdin.seek(0)

        with pytest.raises(SystemExit) as exc_info:
            hook.main()

        assert exc_info.value.code == 0

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_exits_on_non_object_json(self, mock_stdin, mock_run):
        """Test graceful exit when JSON is valid but not an object."""
        mock_stdin.write("123")
        mock_stdin.seek(0)

        with pytest.raises(SystemExit) as exc_info:
            hook.main()

        assert exc_info.value.code == 0
        mock_run.assert_not_called()

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_handles_pbcopy_failure(self, mock_stdin, mock_run):
        """Test graceful exit when pbcopy cannot be launched."""
        mock_run.side_effect = OSError("pbcopy not found")
        mock_stdin.write(json.dumps({**SESSION, "prompt": LONG_PROMPT}))
        mock_stdin.seek(0)

        with (
            patch.object(
                hook,
                "build_metadata_prefix",
                return_value="[repo:demo session:00893aaf]",
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            hook.main()

        assert exc_info.value.code == 0

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_handles_pbcopy_nonzero_exit(self, mock_stdin, mock_run):
        """Test graceful exit when pbcopy returns a non-zero status."""
        mock_run.return_value = MagicMock(returncode=1, stderr="nope")
        mock_stdin.write(json.dumps({**SESSION, "prompt": LONG_PROMPT}))
        mock_stdin.seek(0)

        with (
            patch.object(
                hook,
                "build_metadata_prefix",
                return_value="[repo:demo session:00893aaf]",
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            hook.main()

        assert exc_info.value.code == 0

    @patch("subprocess.run")
    @patch("sys.stdin", new_callable=StringIO)
    def test_metadata_failure_copies_sanitized_prompt(self, mock_stdin, mock_run, capsys):
        """Test provenance errors do not prevent copying the prompt."""
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        mock_stdin.write(json.dumps({**SESSION, "prompt": LONG_PROMPT + "\n```\nsecret\n```"}))
        mock_stdin.seek(0)

        with (
            patch.object(
                hook,
                "build_metadata_prefix",
                side_effect=RuntimeError("boom"),
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            hook.main()

        assert exc_info.value.code == 0
        assert mock_run.call_args.kwargs["input"] == LONG_PROMPT
        assert "Warning: metadata prefix failed" in capsys.readouterr().err


@pytest.mark.parametrize(
    "metadata",
    [
        {"agent_id": "child", "agent_type": "Explore"},
        {"transcript_path": "/tmp/session/subagents/agent-child.jsonl"},
        {"source": "loop_wakeup"},
        {"source": "schedule_wakeup"},
        {"source": "automation"},
        {"client": "codex-exec"},
        {"origin": "exec"},
        {"session_id": None},
        {"session_id": "other"},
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
def test_excluded_events_never_reach_metadata_or_clipboard(metadata, capsys):
    data = {**SESSION, "prompt": LONG_PROMPT, **metadata}
    with (
        patch.object(hook, "build_metadata_prefix", side_effect=RuntimeError("boom")) as prefix,
        patch.object(hook.subprocess, "run") as pbcopy,
        patch.object(hook.sys, "stdin", StringIO(json.dumps(data))),
        pytest.raises(SystemExit) as result,
    ):
        hook.main()
    assert result.value.code == 0
    assert capsys.readouterr().out == ""
    prefix.assert_not_called()
    pbcopy.assert_not_called()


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
        {"agent_id": None, "transcript_path": "/tmp/session.jsonl"},
        {"agent_id": "", "transcript_path": "/tmp/agent-project/session.jsonl"},
    ],
)
def test_user_prompt_survives_agent_profile_and_empty_agent_id(metadata):
    with patch.object(hook, "build_metadata_prefix", return_value=""):
        assert hook.format_clipboard_prompt(LONG_PROMPT, {**SESSION, **metadata}) == LONG_PROMPT
