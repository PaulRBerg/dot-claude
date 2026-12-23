# Hooks

Edit [settings/hooks.jsonc](../settings/hooks.jsonc) to change events, matchers, commands or timeouts. Follow the
[settings workflow](../README.md#settings) to check for drift and regenerate `settings.json`.

The Python hooks live here. Install the external
[toolkit CLIs](https://github.com/PaulRBerg/agent-skills/tree/main/toolkit) for notifications and coordination. Herdr
manages `herdr-agent-state.sh` and overwrites it on updates. Keep its `SessionStart` command verbatim so Herdr
recognizes the integration.

## 1. ai-notify

[ai-notify](https://github.com/PaulRBerg/agent-skills/tree/main/toolkit/notify) tracks the active prompt on
`UserPromptSubmit`. Its notification preferences control which desktop alerts you see.

- `PreToolUse` matches `AskUserQuestion` when Claude asks a question.
- `Elicitation` reports an MCP server's request for input.
- `Notification` tracks waiting state and reports actionable input and quota alerts.
- `Stop` and `StopFailure` report turn completion and failure.

Registering `PermissionRequest` would restore prompts for dangerous removals. See
[guard_rm](#5-guard_rm-pretooluse-bash).

## 2. copy_prompt_to_clipboard (UserPromptSubmit)

Copies prompt prose to the macOS clipboard via `pbcopy` for [Raycast](https://www.raycast.com) history. The hook
requires an interactive CLI record in `$CLAUDE_CONFIG_DIR/sessions/$CLAUDE_PID.json` (default config directory
`~/.claude`) matching the process and submitted session. It skips jobs, wakeups, subagents, internal notifications,
question replies and Circadian repair prompts. A custom main agent remains eligible.

A scheduled task or peer message can fire the same [hook](https://code.claude.com/docs/en/hooks#userpromptsubmit) inside
that CLI session. The hook runs asynchronously so Claude can write the turn. It waits up to two seconds for a user
record in the last 4 MiB of the transcript with the same session ID and `promptId` matching the hook's `prompt_id`.
Claude Code records typed and queued input with `promptSource: typed` or `promptSource: queued`, respectively. The hook
requires `turnOrigin: human` and `origin.kind: human` for both. Typed slash commands omit `promptSource`, while
scheduled ones keep `turnOrigin: scheduled`. Pasted images are stored inline in the prompt record. Image-source and
tool-result records reuse its `promptId` without a `turnOrigin`, so the hook ignores them. Missing or ambiguous evidence
skips the copy, even for a genuine prompt.

The hook removes paste and image markers, `<pasted_content>` blocks, fenced code and lines over 400 characters. It
squeezes blank lines and keeps complete lines up to 150 lines or 8,000 characters. With at least 50 characters left, it
adds a prefix such as `[repo:dot-claude session:00893aaf]` and copies the result. Unmarked pasted prose can look
identical to typed input.

### Notes

- `UserPromptSubmit` hooks inject **stdout** into the model context, so this hook writes nothing to stdout — it only
  copies as a side effect and always exits 0.
- Set `CLAUDE_CLIP_DEBUG=1` to append raw stdin to `UserPromptSubmit/.debug.jsonl` for a one-shot check of how a paste
  is represented.

## 3. ai-coord

[ai-coord](https://github.com/PaulRBerg/agent-skills/tree/main/toolkit/coord) tracks session and subagent lifecycle
across Claude Code and Codex. The Claude hooks also run a background waker after Bash calls matching `ai-coord start *`
on both `PostToolUse` and `PostToolUseFailure`.

On `UserPromptSubmit`, the CLI can add a presence line to the prompt context.

```text
ai-coord: Findings: pending=1; triaging=0; handed-off=0. Peers: 2; queued work: 1; unread messages: 1. Acquire scopes with `ai-coord start` before the first edit.
```

The line can show finding counts, peers, queued work, unread messages, pending recommendations and coordination waiver
changes. If another session has active or queued work, or changes have no owner, the CLI adds a scope reminder when
space permits. It collapses whitespace, strips control characters and caps the line at 200 characters. Only counts
appear for findings to prevent their text from injecting instructions.

## 4. add_plan_frontmatter (PostToolUse, `Write`)

After a `Write`, the hook prepends YAML to `.md` files anywhere under a resolved `.claude/plans/` directory, including
home and project plans. It skips files that already start with `---`. The header records the UTC creation time, plan
path, project directory, session ID and Git branch when available. See
[claude-code#12378](https://github.com/anthropics/claude-code/issues/12378).

## 5. guard_rm (PreToolUse, `Bash`)

Sessions run in `bypassPermissions` mode, and `~/.zshenv` exports `CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1`
so that Claude Code no longer prompts for `rm` on critical paths. Claude Code reads the variable from the launch
environment only, and ignores it when any of these holds:

- a deny or ask rule in any settings file names Bash, Edit, or Read
- a `PermissionRequest` hook is registered
- a `PreToolUse` hook answers `ask` for a removal

The four `PreToolUse` guards replace permission rules. A guarded removal must return `deny`. A startup line that says
the variable `has no effect in this session` means one of the conditions above is back.

With the built-in prompt off, guard_rm denies a recursive `rm` of:

- the filesystem root and system top-level directories, such as `/usr` or `/Volumes/<drive>`
- the home directory, its visible top-level directories, and a fixed list of dot-directories, such as `~/.claude`
- a git repository root or its `.git` directory, outside temp, cache, and `node_modules` directories
- the whole contents of any of these through a `*` or `.*` glob, such as `repo/*`
- a path under an unset variable that lands on one of these when the variable is empty, such as `"$DIR"/*`

The repository check looks for a `.git` directory. Linked worktrees and submodules with a `.git` file skip that check.
Other removals can run unprompted. A denial has no approval prompt. Claude must narrow the path or ask you to run the
command.

It tracks `cd` and plain assignments within the command and expands `~`, environment variables, `$(pwd)`, and globs.
`xargs rm`, `find -delete`, and other command substitutions pass through unchecked, so it guards against mistakes, not
adversarial commands.

## 6. git_guard (PreToolUse, `Bash`)

This hook parses every git invocation in a Bash command, including compound commands, `$(...)`, wrappers such as `env`,
and `bash -c` scripts, and checks its options in any order:

- denies bare `git stash` and stash push/save/clear, `git add -A`/`--all`/`.`/pathless `-u`,
  `git commit -a`/`--all`/`.`, `git checkout .`, `git restore .`, `git reset --hard`, `git clean`, and autostash on
  pull, rebase, or merge.
- asks before any force push, including `git -C repo push --force` and `+refspec` pushes.

`git stash list`/`show`/`pop` stay usable. All four guards use `shell_commands.py` to parse commands and
`hook_output.py` to report decisions. The parser skips heredocs unless they feed a shell. If it cannot parse a whole
script, it checks one line at a time.

## 7. enable_computer_use (SessionStart, `startup`)

The hook enables the built-in `computer-use` MCP server in `~/.claude.json` under `projects[<path>].enabledMcpServers`,
the per-project list that `/mcp` updates. It uses the nearest Git root or the resolved working directory. Creating a
partial entry would shadow Claude's defaults, so a new project waits until a later startup after Claude has recorded it.
To backfill every known project, run `hooks/SessionStart/enable_computer_use.py --all` from the repository root.

## 8. command_guard (PreToolUse, `Bash`)

Denies system-level commands wherever they appear in a Bash command, including behind wrappers and in `bash -c` scripts:

- `sudo`, `doas`, `su`, `passwd`, `userdel`, `usermod`
- `dd`, `mkfs`, `reboot`, `shutdown`, `systemctl`
- `killall` and `kill -9`
- recursive `chmod` and `chown`
- `npm publish`

It matches the program a command names, so `xargs`, `eval`, or an interpreter can still hide one.

## 9. path_guard (PreToolUse, file tools and `Bash`)

Denies reads and edits of everything under `~/.ssh` and `~/Drive/Secrets`, and of any `PROMPT.md` or `TODO.md`. It
checks the path a file tool names, the directory Grep and Glob search, and in Bash the operands of file commands such as
`cat`, `sed`, and `cp`, plus redirection targets. It resolves symlinks.

It does not see a command that reads files without naming them, such as `grep -r pattern .`. Unlike the `Read` deny
rules it replaces, it does not filter `@file` mentions or the results of a Grep or Glob over a parent directory.

## Testing and troubleshooting

From the repository root, run `just test-hooks` for hooks or `just test` for the whole suite. To isolate one hook, use a
pytest filter such as `just test-hooks -k add_plan_frontmatter`.

1. Check the event and matcher in [settings/hooks.jsonc](../settings/hooks.jsonc) and run `just settings-drift`.
2. Check Claude Code's logs for the hook output. Compare the input with the
   [Claude Code hooks reference](https://code.claude.com/docs/en/hooks).
3. For an external command, check `command -v ai-notify` or `command -v ai-coord` in the launch environment.
4. For a directly executed script, check its mode with `ls -l`. Restore execute permission on that script alone, for
   example `chmod +x hooks/PostToolUse/add_plan_frontmatter.py`. Tests and imported helpers need no execute bit.
