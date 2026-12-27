#!/usr/bin/env python3
"""Scan the worktree and reachable Git history for high-confidence secret patterns.

Only paths and commit IDs are reported. Matched values are never printed.
"""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
SECRET_PATTERN = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:sk|ghp|gho|glpat|xoxb)-[A-Za-z0-9_-]{16,}|"
    r"\bhttps?://[^\s/:]+:[^\s/@]+@|"
    r"(?i:\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token)"
    r"\s*[:=]\s*[\"']?[^\s\"',}]{8,})"
)
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".pyc"}


def git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True
    )
    return result.stdout


def scan_worktree() -> list[str]:
    findings: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or ".git" in path.parts:
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if SECRET_PATTERN.search(text):
            findings.append(str(path.relative_to(ROOT)))
    return findings


def scan_history() -> list[str]:
    findings: list[str] = []
    commits = git("rev-list", "--all").splitlines()
    for commit in commits:
        patch = git("show", "--format=", "--no-ext-diff", commit)
        if SECRET_PATTERN.search(patch):
            findings.append(commit)
    return findings


def main() -> None:
    worktree_findings = scan_worktree()
    history_findings = scan_history()
    if worktree_findings:
        for path in worktree_findings:
            print(f"FAIL: secret-like pattern in worktree path {path}", file=sys.stderr)
        raise SystemExit(1)
    if history_findings:
        for commit in history_findings:
            print(f"FAIL: secret-like pattern in commit {commit}", file=sys.stderr)
        raise SystemExit(1)
    commit_count = len(git("rev-list", "--all").splitlines())
    print(
        "PASS: no high-confidence secret patterns in worktree or "
        f"{commit_count} reachable Git commits"
    )


if __name__ == "__main__":
    main()
