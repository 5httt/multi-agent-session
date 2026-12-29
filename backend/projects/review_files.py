"""File version checks for the classic backend → review → frontend handoff."""

import hashlib
import os
import re
import subprocess

from backend.projects import worktree_runs


def _git_paths(root, *args, data=None):
    try:
        raw = worktree_runs._git_bytes(root, *args, data=data)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Without a positive Git result, retain the original version protection.
        return set()
    return {os.fsdecode(p) for p in raw.split(b"\0") if p}


def protected(root, paths):
    """Only exempt ignored, untracked runtime files. Keep the workspace snapshot intact."""
    candidates = set()
    envs = {p.partition("/")[0] for p in paths if p.startswith(".venv")}
    envs = {name for name in envs if re.fullmatch(r"\.venv\d+(?:\.\d+)*", name)
            and (root / name / "pyvenv.cfg").is_file()}
    for path in paths:
        if (path.partition("/")[0] in envs or
                path.startswith(".logs/") and path.lower().endswith((".csv", ".json", ".jsonl", ".log"))):
            candidates.add(path)
    if not candidates or not (root / ".git").exists():
        return set(paths)
    data = b"".join(os.fsencode(p) + b"\0" for p in candidates)
    ignored = _git_paths(root, "check-ignore", "--stdin", "-z", data=data)
    return set(paths) - (candidates & ignored)


def drift(root, recorded):
    changed = {}
    for relative, expected in recorded.items():
        path = root / relative
        actual = None
        if path.is_file():
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != expected:
            changed[relative] = actual
    return changed


def regenerated_reports(root, recorded):
    """Only a replacement of existing untracked reports can request a second look."""
    reports = {p: v for p, v in recorded.items()
               if v and p.startswith("reports/") and p.lower().endswith((".json", ".csv"))}
    if not reports or not (root / ".git").exists():
        return {}
    changed = drift(root, reports)
    if not changed or None in changed.values() or len(changed) > 20:
        return {}
    if not changed.keys() <= _git_paths(root, "ls-files", "--others", "-z", "--", "reports/"):
        return {}
    if drift(root, {p: v for p, v in recorded.items() if p not in reports}):
        return {}
    return changed
