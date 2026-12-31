---
argument-hint: "[skill-name]"
description: Create a project-local agent skill
---

## Context

- Working directory: !`pwd`
- Git repository root: !`git rev-parse --show-toplevel 2>/dev/null || echo "not a git repo"`
- Arguments: $ARGUMENTS

## Task

Activate the `agents-brain` skill. Run its `create-skill` workflow and follow `references/create-skill.md`.

Use `references/writing-great-skills.md` for skill authoring. Read `references/asd-ste100.md` completely before writing
agent-facing prose, and apply its review. For bundled scripts, follow `references/script-standards.md`.

Apply the read-only review in `references/create-skill.md` before scaffolding or a catalog handoff. If local creation
proceeds, keep it in the current working directory's scope. Follow the repository's own lifecycle for catalog skills.
