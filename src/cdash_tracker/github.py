"""Find the merged changes between two revisions using the GitHub REST API."""
from __future__ import annotations

import os
import re
import subprocess
import urllib.error
import urllib.parse

from .http import Http
from .profile import Profile

MERGE_BRANCH = re.compile(r"Merge (?:remote-tracking )?(?:branch|pull request #\d+ from) '?([^'\s]+)'?")
TAG = re.compile(r"\[([A-Za-z][A-Za-z \-]{1,20})\]")


def github_token():
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        return tok
    try:
        r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
        return (r.stdout.strip() or None) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


class GitHub:
    def __init__(self, http: Http, profile: Profile, token: str | None):
        self.http, self.profile, self.repo = http, profile, profile.repo
        self.api = profile.github_api.rstrip("/")
        self.headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.web = f"https://github.com/{self.repo}"

    def get(self, path, cache=False):
        return self.http.get_json(f"{self.api}/repos/{self.repo}/{path}", headers=self.headers, cache=cache)

    def paged(self, path, cache=False, max_pages=30):
        out, sep = [], "&" if "?" in path else "?"
        for page in range(1, max_pages + 1):
            items = self.get(f"{path}{sep}per_page=100&page={page}", cache=cache)
            out.extend(items)
            if len(items) < 100:
                break
        return out

    def commits_between(self, base, head):
        first = self.get(f"compare/{base}...{head}?per_page=100&page=1", cache=True)
        commits, total = list(first.get("commits", [])), first.get("total_commits", 0)
        page = 2
        while len(commits) < total and page <= 30:
            more = self.get(f"compare/{base}...{head}?per_page=100&page={page}", cache=True).get("commits", [])
            if not more:
                break
            commits.extend(more)
            page += 1
        return commits, first.get("status", ""), total

    def commits_in_window(self, branch, since, until):
        q = urllib.parse.urlencode({"sha": branch, "since": since, "until": until})
        return self.paged(f"commits?{q}")

    def _pr_number(self, text):
        for rx in self.profile.pr_patterns:
            m = rx.search(text)
            if m:
                return next((g for g in m.groups() if g), None)
        return None

    def changes_from_commits(self, commits, target_branch):
        """Reduce a commit list to the merged pull requests (and stray integration merges) in it."""
        seen, changes = set(), []
        integ = set(self.profile.integration_branches) | {target_branch}
        for c in commits:
            msg = c["commit"]["message"]
            first = msg.split("\n", 1)[0]
            is_merge = len(c.get("parents", [])) > 1
            if is_merge and re.match(r"Merge (remote-tracking )?branch '?(origin/)?(%s)'? " % "|".join(map(re.escape, integ)), first):
                continue  # an integration branch merged into a feature branch
            num = self._pr_number(first) or (self._pr_number(msg) if is_merge else None)
            if num:
                if num in seen:
                    continue
                seen.add(num)
                changes.append({"pr": int(num), "sha": c["sha"], "msg": first, "body": msg, "commit": c})
            elif is_merge:
                into = re.search(r"\binto\s+'?([\w./\-]+)'?", first)
                if into and into.group(1) not in integ and not into.group(1).startswith("maint"):
                    continue  # a merge inside somebody's feature branch
                changes.append({"pr": None, "sha": c["sha"], "msg": first, "body": msg, "commit": c})
        return changes

    def describe(self, change):
        """Fetch title, author, labels, changed files and their diff text for a change.

        Labels are read fresh (they are edited after merging); the file list of a
        merged pull request never changes, so it is cached.
        """
        c = change["commit"]
        merger = (c.get("author") or {}).get("login") or c["commit"]["author"].get("name", "")
        bm = MERGE_BRANCH.search(change["msg"])
        tags = sorted({t.strip() for t in TAG.findall(change["body"])}) if self.profile.message_tags else []
        base = {
            "merged_by": merger, "merge_sha": change["sha"], "merged_at": c["commit"]["committer"].get("date", ""),
            "summary": "\n".join(change["body"].split("\n")[1:]).strip()[:600],
            "head_sha": (c.get("parents") or [{}, {}])[-1].get("sha", "") if len(c.get("parents") or []) > 1 else "",
        }
        if change["pr"]:
            n = change["pr"]
            try:
                pr = self.get(f"pulls/{n}", cache=False)
                fl = self.paged(f"pulls/{n}/files", cache=True)
                labels = [l["name"] for l in pr.get("labels", [])]
                labels += [t for t in tags if t.lower() not in {l.lower() for l in labels}]
                return base | {
                    "id": f"#{n}", "number": n, "title": pr.get("title", ""),
                    "author": (pr.get("user") or {}).get("login", ""),
                    "branch": (pr.get("head") or {}).get("label") or (bm.group(1) if bm else ""),
                    "head_sha": (pr.get("head") or {}).get("sha") or base["head_sha"],
                    "labels": labels, "url": pr.get("html_url", f"{self.web}/pull/{n}"),
                    "files": [f["filename"] for f in fl],
                    "patches": {f["filename"]: (f.get("patch") or "")[:20000] for f in fl},
                }
            except urllib.error.HTTPError:
                pass  # the number in the message is not a pull request here; describe the commit itself
        sha = change["sha"]
        try:
            fl = self.get(f"commits/{sha}", cache=True).get("files", [])
        except Exception:  # noqa: BLE001
            fl = []
        return base | {
            "id": sha[:9], "number": None, "title": change["msg"], "author": merger,
            "branch": bm.group(1) if bm else "", "labels": tags, "url": f"{self.web}/commit/{sha}",
            "files": [f["filename"] for f in fl],
            "patches": {f["filename"]: (f.get("patch") or "")[:20000] for f in fl},
        }
