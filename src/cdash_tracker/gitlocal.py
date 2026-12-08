"""A commit-only local clone of the source repository.

Answers "which commits are between these two revisions" and "is this commit
part of that revision" exactly and without API calls.  It holds commits but no
trees or file contents (git's tree:0 filter), so it stays small even for large
repositories.  Every method returns None when it cannot answer, and callers
then fall back to the GitHub API or skip the check.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


class LocalGit:
    def __init__(self, path: Path, url: str, verbose: bool = False):
        self.path, self.url, self.verbose, self.ok = Path(path), url, verbose, False

    def _git(self, *args, timeout=600):
        r = subprocess.run(["git", "--git-dir", str(self.path), *args], capture_output=True, text=True, timeout=timeout)
        if self.verbose and r.returncode:
            print(f"  git {' '.join(args)[:120]}: {r.stderr.strip()[:200]}", file=sys.stderr)
        return r

    def fetch(self, branches, since: str) -> bool:
        """Fetch the commits of `branches` made since `since` (YYYY-MM-DD)."""
        if not shutil.which("git"):
            return False
        try:
            if not (self.path / "HEAD").exists():
                self.path.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "init", "-q", "--bare", str(self.path)], check=True, capture_output=True)
            got = 0
            for b in sorted(set(branches)):
                r = self._git("fetch", "-q", "--filter=tree:0", f"--shallow-since={since}", self.url,
                              f"+refs/heads/{b}:refs/heads/{b}")
                got += r.returncode == 0
            self.ok = got > 0
        except (OSError, subprocess.SubprocessError):
            self.ok = False
        return self.ok

    def has(self, sha: str) -> bool:
        return self.ok and bool(sha) and self._git("cat-file", "-e", f"{sha}^{{commit}}").returncode == 0

    def is_ancestor(self, a: str, b: str):
        """True if commit a is part of revision b, None if unknown."""
        if not (self.has(a) and self.has(b)):
            return None
        return self._git("merge-base", "--is-ancestor", a, b).returncode == 0

    def rev_at(self, branch: str, epoch: float):
        """The last commit made directly on a branch before a time (what a build that started then checked out)."""
        if not self.ok or not epoch:
            return None
        r = self._git("rev-list", "-1", "--first-parent", f"--before={int(epoch)}", f"refs/heads/{branch}")
        return r.stdout.strip() or None if r.returncode == 0 else None

    def head(self, branch: str):
        """The commit a fetched branch points to, or None."""
        r = self._git("rev-parse", "--verify", "-q", f"refs/heads/{branch}") if self.ok else None
        return r.stdout.strip() or None if r and r.returncode == 0 else None

    def first_parent(self, branch: str, since: str):
        """The commits made directly on a branch since a date (its merges, newest first); None if unknown."""
        if not self.head(branch):
            return None
        r = self._git("log", "--first-parent", f"--since={since}", "--format=%H%x1f%P%x1f%an%x1f%cI%x1f%B%x1e",
                      f"refs/heads/{branch}")
        return None if r.returncode else self._parse(r.stdout)

    def commits_between(self, base: str, head: str):
        """Commits in head that are not in base, shaped like GitHub's commit objects; None if unknown."""
        if not (self.has(base) and self.has(head)):
            return None
        r = self._git("log", "--format=%H%x1f%P%x1f%an%x1f%cI%x1f%B%x1e", f"{base}..{head}")
        if r.returncode:
            return None
        return self._parse(r.stdout)

    @staticmethod
    def _parse(stdout: str):
        out = []
        for rec in stdout.split("\x1e"):
            rec = rec.strip("\n")
            if not rec:
                continue
            sha, parents, name, date, msg = (rec.split("\x1f") + [""] * 5)[:5]
            out.append({"sha": sha, "parents": [{"sha": p} for p in parents.split()], "author": {"login": ""},
                        "commit": {"message": msg.strip(), "author": {"name": name}, "committer": {"date": date}}})
        return out
