"""Write a Claude Code PreToolUse permission decision to stdout."""

import json


def emit_decision(decision: str, reason: str) -> None:
    output = {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason,
    }
    print(json.dumps({"hookSpecificOutput": output}))
