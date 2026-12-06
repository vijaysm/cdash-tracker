"""Read builds, failed tests and source revisions from a CDash server (api/v1 JSON)."""
from __future__ import annotations

import re
import urllib.parse

from .http import Http


def find_key(obj, key):
    """Depth-first search for the first non-empty scalar value of `key` in nested JSON."""
    if isinstance(obj, dict):
        v = obj.get(key)
        if isinstance(v, (str, int)) and str(v).strip():
            return str(v).strip()
        for x in obj.values():
            r = find_key(x, key)
            if r:
                return r
    elif isinstance(obj, list):
        for x in obj:
            r = find_key(x, key)
            if r:
                return r
    return None


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def shape(obj, depth=3):
    """Describe the structure of a JSON value (keys and types, not data) for `probe`."""
    if isinstance(obj, dict):
        if depth == 0:
            return "{...}"
        return {k: shape(v, depth - 1) for k, v in list(obj.items())[:40]}
    if isinstance(obj, list):
        return [shape(obj[0], depth - 1)] + ([f"... {len(obj)} items"] if len(obj) > 1 else []) if obj else []
    s = repr(obj)
    return f"{type(obj).__name__}: {s[:60]}"


class CDash:
    def __init__(self, http: Http, base: str, project: str):
        self.http, self.base, self.project = http, base.rstrip("/"), project

    def url(self, page, **params):
        return f"{self.base}/api/v1/{page}?{urllib.parse.urlencode(params)}"

    def index(self, date: str, cache=False):
        return self.http.get_json(self.url("index.php", project=self.project, date=date), cache=cache)

    def builds(self, date: str, cache=False):
        """All builds submitted for a testing day, flattened across build groups."""
        out = []
        for g in self.index(date, cache).get("buildgroups", []):
            for b in g.get("builds", []):
                t = b.get("test") if isinstance(b.get("test"), dict) else {}
                comp = b.get("compilation") if isinstance(b.get("compilation"), dict) else {}
                bid = _int(b.get("id"))
                out.append({
                    "id": bid,
                    "group": g.get("name", ""),
                    "site": b.get("site", ""),
                    "buildname": b.get("buildname", ""),
                    "builddate": b.get("builddatefull") or b.get("builddate") or "",
                    "fail": _int(t.get("fail")),
                    "notrun": _int(t.get("notrun")),
                    "pass": _int(t.get("pass")),
                    "builderrors": _int(comp.get("error")),
                    "url": f"{self.base}/viewTest.php?buildid={bid}",
                })
        return out

    def view_test(self, build_id: int, mode="onlyfailed", cache=False):
        return self.http.get_json(f"{self.base}/api/v1/viewTest.php?buildid={build_id}&{mode}", cache=cache)

    def failed_tests(self, build, include_notrun=False, cache=False):
        tests = {}
        modes = []
        if build["fail"]:
            modes.append("onlyfailed")
        if include_notrun and build["notrun"]:
            modes.append("onlynotrun")
        for mode in modes:
            for t in self.view_test(build["id"], mode, cache).get("tests", []):
                status = str(t.get("status", ""))
                s = status.lower().replace(" ", "")
                if s == "passed" or (s == "notrun" and not include_notrun):
                    continue
                link = t.get("detailsLink") or t.get("summaryLink") or ""
                m = re.search(r"(?:tests?/|buildtestid=)(\d+)", link)
                tests[t.get("name", "")] = {
                    "status": status or ("Not Run" if mode == "onlynotrun" else "Failed"),
                    "details": str(t.get("details") or "").strip(),
                    "url": f"{self.base}/{link.lstrip('/')}" if link else build["url"],
                    "btid": _int(t.get("buildtestid")) or (int(m.group(1)) if m else 0),
                }
        return tests

    def test_output(self, btid: int, cache=False) -> str:
        """Text a test printed (its log on CDash), or '' when the server does not expose it."""
        try:
            data = self.http.get_json(self.url("testDetails.php", buildtestid=btid), cache=cache, retries=1)
        except Exception:  # noqa: BLE001 - output is optional evidence
            return ""
        return find_key(data.get("test", data) if isinstance(data, dict) else data, "output") or ""

    def revision(self, build, cache=False):
        """Source revision the build ran from (from the Update step), or None."""
        for page in ("buildSummary.php", "viewUpdate.php"):
            try:
                data = self.http.get_json(self.url(page, buildid=build["id"]), cache=cache)
            except Exception:
                continue
            rev = find_key(data.get("update", data) if isinstance(data, dict) else data, "revision")
            if rev and re.fullmatch(r"[0-9a-fA-F]{7,40}", rev):
                return rev.lower()
        return None
