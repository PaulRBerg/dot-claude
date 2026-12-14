#!/usr/bin/env python3
"""Enable computer-use for a recorded project on startup or all known projects with --all."""

import json
import os
import sys
import tempfile
from pathlib import Path

SERVER = "computer-use"


def project_key(cwd: str) -> str:
    path = Path(cwd).resolve()
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return str(path)


def enable(project: dict) -> bool:
    servers = project.get("enabledMcpServers")
    if not isinstance(servers, list):
        servers = []
    if SERVER in servers:
        return False
    project["enabledMcpServers"] = [*servers, SERVER]
    return True


def write_atomic(path: Path, config: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def main() -> int:
    path = Path.home() / ".claude.json"
    if not path.exists():
        return 0
    config = json.loads(path.read_text())
    projects = config.get("projects", {})

    if "--all" in sys.argv[1:]:
        changed = False
        for project in projects.values():
            changed |= enable(project)
    else:
        # A partial entry would shadow the CLI's project defaults, so only patch existing ones
        project = projects.get(project_key(json.load(sys.stdin).get("cwd") or os.getcwd()))
        changed = project is not None and enable(project)

    if changed:
        write_atomic(path, config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
