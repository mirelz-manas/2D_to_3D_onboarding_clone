#!/usr/bin/env python3
"""PreToolUse hook: stop Claude from reading or writing .env secret files.

Blocks any tool call that names a .env file (.env, .env.local, backend/.env, ...),
except .env.example / .env.sample / .env.template, which hold no secrets. For Bash it
also blocks reading another process's environment (/proc/<pid>/environ) and the
`dotenv` CLI, since a running backend holds the key in its environment.
Exit code 2 = block; the reason on stderr is shown to Claude.
"""
import fnmatch
import json
import os
import re
import sys

SAFE = {"example", "sample", "template", "dist"}
# a ".env" path segment, optionally with a suffix: .env, .env.local, .env.production ...
ENV_REF = re.compile(r"(?:^|[\s/\\'\"=:<>(`,;|&*{])\.env(?:\.([A-Za-z0-9_-]+))?(?![A-Za-z0-9_-])")
BASH_EXTRA = [
    (re.compile(r"/proc/[^\s/]+/environ"), "reading a process environment (/proc/*/environ)"),
    (re.compile(r"(?:^|[\s;|&(`])dotenv(?:\s|$)"), "the dotenv CLI"),
]


def env_refs(text: str):
    for m in ENV_REF.finditer(text or ""):
        suffix = (m.group(1) or "").lower()
        if suffix not in SAFE:
            yield m.group(0).strip(" \t\n/\\'\"=:<>(`,;|&*{")


def deny(why: str) -> None:
    print(f"Blocked by .claude/hooks/block-env-files.py: {why}. "
          ".env files hold secrets and are off-limits; use .env.example for the variable names, "
          "or ask the user to check the value themselves.", file=sys.stderr)
    sys.exit(2)


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except Exception:
        return  # not our business; never break other tools
    tool = data.get("tool_name", "")
    ti = data.get("tool_input") or {}
    fields = [ti.get(k) for k in ("file_path", "notebook_path", "path", "pattern", "glob", "command")]
    for text in filter(lambda v: isinstance(v, str), fields):
        hits = list(env_refs(text))
        if hits:
            deny(f"{tool} call references {hits[0]}")
    cmd = ti.get("command") if tool in ("Bash", "PowerShell") else None
    if isinstance(cmd, str):
        for rx, what in BASH_EXTRA:
            if rx.search(cmd):
                deny(f"Bash command uses {what}")
    # Grep over a directory that holds a .env file would search the secret too.
    if tool == "Grep":
        root = ti.get("path") or data.get("cwd") or os.getcwd()
        if os.path.isdir(root):
            glob = ti.get("glob") or ""
            ftype = ti.get("type") or ""
            # A type filter or a glob that cannot match ".env" keeps the secret out of the search.
            patterns = [g.strip() for g in re.split(r"[,{}]", glob) if g.strip()]
            narrowed = bool(ftype) or (bool(patterns) and not any(
                fnmatch.fnmatch(".env", g.split("/")[-1]) or fnmatch.fnmatch(".env.local", g.split("/")[-1])
                for g in patterns))
            for dirpath, dirnames, files in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in {"node_modules", ".venv", ".git", "__pycache__"}]
                if any(f == ".env" or (f.startswith(".env.") and f.split(".", 2)[2].lower() not in SAFE) for f in files):
                    if not narrowed:
                        deny(f"Grep over {root} would also search {os.path.join(dirpath, '.env')}; "
                             "narrow it with a glob like '*.py' or a type filter")
                    break


if __name__ == "__main__":
    main()
