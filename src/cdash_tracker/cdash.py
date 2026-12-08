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
    """Client for a CDash server.

    CDash 4/5 answers the build list and the test query through api/v1 and
    everything about one build or test through GraphQL.  Older servers answer
    all of it through api/v1 (viewTest, buildSummary, testDetails).  Each
    method tries the current interface first and falls back to the old one.
    """

    def __init__(self, http: Http, base: str, project: str, revision_note_pattern: str = ""):
        self.http, self.base, self.project = http, base.rstrip("/"), project
        self._gql_ok = None
        self._note_rx = re.compile(revision_note_pattern or r"(?i)\b(?:commit|revision|sha)\b[:= ]+([0-9a-f]{7,40})\b")

    def url(self, page, **params):
        return f"{self.base}/api/v1/{page}?{urllib.parse.urlencode(params)}"

    def gql(self, query: str):
        """Run a GraphQL query; None when the server has no usable GraphQL endpoint."""
        if self._gql_ok is False:
            return None
        try:
            d = self.http.post_json(f"{self.base}/graphql", {"query": query})
            if not isinstance(d, dict) or d.get("data") is None:
                raise RuntimeError(str(d)[:200])
            self._gql_ok = True
            return d["data"]
        except Exception:  # noqa: BLE001 - fall back to api/v1
            if self._gql_ok is None:
                self._gql_ok = False
            return None

    # ------------------------------------------------------------------ builds
    def index(self, date: str, cache=False):
        return self.http.get_json(self.url("index.php", project=self.project, date=date), cache=cache)

    def coverage(self, date: str, cache=False) -> list:
        """Coverage results of a testing day: [{site, buildname, buildid, percentage, diff, tested, untested}]."""
        idx = self.index(date, cache)
        seen, out = set(), []
        for c in idx.get("coverages") or []:
            bid = _int(c.get("buildid"))
            if bid in seen or c.get("percentage") is None:  # the dashboard lists some coverage builds twice
                continue
            seen.add(bid)
            try:
                out.append({"site": c.get("site", ""), "buildname": c.get("buildname", ""), "buildid": bid,
                            "percentage": float(c["percentage"]), "diff": c.get("percentagediff"),
                            "tested": _int(c.get("loctested")), "untested": _int(c.get("locuntested")),
                            "url": f"{self.base}/builds/{bid}/coverage"})
            except (TypeError, ValueError):
                continue
        return out

    def day_start(self, date: str, cache=False):
        """Epoch at which the testing day begins (the project's nightly start time), or None."""
        ts = self.index(date, cache).get("unixtimestamp")
        return _int(ts) or None

    def builds(self, date: str, cache=False):
        """All builds the dashboard lists for a testing day, flattened across build groups.

        Groups of type "Latest" list each build's most recent submission, however old: compare a
        build's start with day_start() to tell today's builds from those carried forward."""
        out = []
        groups = self.index(date, cache).get("buildgroups", [])
        # A build can be listed under several groups (e.g. a catch-all plus its own): keep the most specific.
        size = {g.get("name", ""): len(g.get("builds", [])) for g in groups}
        for g in sorted(groups, key=lambda g: size[g.get("name", "")]):
            for b in g.get("builds", []):
                if any(o["id"] == _int(b.get("id")) for o in out):
                    continue
                t = b.get("test") if isinstance(b.get("test"), dict) else {}
                comp = b.get("compilation") if isinstance(b.get("compilation"), dict) else {}
                bid = _int(b.get("id"))
                out.append({
                    "id": bid,
                    "group": g.get("name", ""),
                    "group_type": g.get("type", ""),
                    "site": b.get("site", ""),
                    "buildname": b.get("buildname", ""),
                    "builddate": b.get("builddateelapsed") or b.get("builddate") or "",
                    "start": _int(b.get("builddatefull")),
                    "fail": _int(t.get("fail")),
                    "notrun": _int(t.get("notrun")),
                    "pass": _int(t.get("pass")),
                    "builderrors": _int(comp.get("error")),
                    "url": f"{self.base}/viewTest.php?buildid={bid}",
                    "revision": None,
                })
        return out

    def build_info(self, build, cache=False) -> None:
        """Fill build['revision'] (and a start time if missing) from the update step or the build notes."""
        d = self.gql('{ build(id: "%d") { startTime updateStep { revision } '
                     'notes(first: 10) { edges { node { name text } } } } }' % build["id"])
        if d and d.get("build"):
            b = d["build"]
            rev = (b.get("updateStep") or {}).get("revision") or ""
            if not re.fullmatch(r"[0-9a-fA-F]{7,40}", rev.strip()):
                rev = ""
                for e in (b.get("notes") or {}).get("edges", []):
                    m = self._note_rx.search((e.get("node") or {}).get("text") or "")
                    if m:
                        rev = m.group(1)
                        break
            build["revision"] = rev.strip().lower() or None
            build["start_iso"] = b.get("startTime") or ""
            return
        build["revision"] = self._legacy_revision(build, cache)

    def _legacy_revision(self, build, cache=False):
        for page in ("buildSummary.php", "viewUpdate.php"):
            try:
                data = self.http.get_json(self.url(page, buildid=build["id"]), cache=cache, retries=1)
            except Exception:  # noqa: BLE001
                continue
            rev = find_key(data.get("update", data) if isinstance(data, dict) else data, "revision")
            if rev and re.fullmatch(r"[0-9a-fA-F]{7,40}", rev):
                return rev.lower()
        return None

    # ------------------------------------------------------------------ failed tests
    def day_failures(self, date: str, include_notrun=False, cache=False):
        """Every failed test of a testing day in one query. -> {build id: {test name: test}} or None."""
        out = {}
        for status in ("Failed", "Not Run"):  # Not Run is always read, so the history can tell it from a pass
            url = self.url("queryTests.php", project=self.project, date=date, filtercount=1, showfilters=1,
                           field1="status", compare1=61, value1=status, limit=200000)
            try:
                data = self.http.get_json(url, cache=cache)
            except Exception:  # noqa: BLE001 - old servers: ask build by build instead
                return None
            for t in data.get("builds", []):
                mb = re.search(r"(\d+)", str(t.get("buildSummaryLink", "")))
                if not mb:
                    continue
                link = str(t.get("testDetailsLink") or "")
                mt = re.search(r"tests?/(\d+)", link)
                out.setdefault(int(mb.group(1)), {})[t.get("testname", "")] = {
                    "status": t.get("status") or status,
                    "details": str(t.get("details") or "").strip(),
                    "url": f"{self.base}/{link.lstrip('/')}" if link else "",
                    "btid": int(mt.group(1)) if mt else 0,
                }
        return out

    def day_namelists(self, date: str, cache=False) -> dict:
        """Tests that ran but whose namelists differ from the baseline (CDash counts them as passed, details
        'NLFAIL'). -> {build id: {test name: test}}; {} when the server cannot answer."""
        url = self.url("queryTests.php", project=self.project, date=date, filtercount=1, showfilters=1,
                       field1="details", compare1=63, value1="NLFAIL", limit=200000)
        try:
            data = self.http.get_json(url, cache=cache)
        except Exception:  # noqa: BLE001 - optional information
            return {}
        out = {}
        for t in data.get("builds", []):
            mb = re.search(r"(\d+)", str(t.get("buildSummaryLink", "")))
            if not mb or "nlfail" not in str(t.get("details", "")).lower():
                continue
            link = str(t.get("testDetailsLink") or "")
            mt = re.search(r"tests?/(\d+)", link)
            out.setdefault(int(mb.group(1)), {})[t.get("testname", "")] = {
                "status": t.get("status") or "", "url": f"{self.base}/{link.lstrip('/')}" if link else "",
                "btid": int(mt.group(1)) if mt else 0}
        return out

    def revision_from_tests(self, build) -> str | None:
        """The source revision CIME prints in every test's output, read from one of the build's tests."""
        from . import baseline
        tests = build.get("tests") or {}
        first = sorted(tests, key=lambda n: not re.search(r"baseline|_cmp$", n))  # comparisons print both revisions
        for t in [tests[n] for n in first[:3]] + list((build.get("nl_tests") or {}).values())[:1]:
            if t.get("btid"):
                rv = baseline.model_version(self.test_output(t["btid"]))
                if rv:
                    return rv
        return None

    def build_files(self, build_id: int) -> list:
        """Files uploaded with a build: [{id, name, size, sha1sum}] (CDash 5 GraphQL), or []."""
        d = self.gql('{ build(id: "%d") { files(first: 50) { edges { node { id name size sha1sum } } } } }' % build_id)
        edges = (((d or {}).get("build") or {}).get("files") or {}).get("edges") or []
        return [e["node"] for e in edges if e.get("node")]

    def open_file(self, build_id: int, file_id):
        """A streaming response for one uploaded file (caller closes it)."""
        import urllib.request
        req = urllib.request.Request(f"{self.base}/builds/{build_id}/files/{file_id}",
                                     headers={"User-Agent": "cdash-tracker"})
        return urllib.request.urlopen(req, timeout=300)

    def revision_from_archive(self, build_id: int, pattern: str):
        """Source revision read from the build's uploaded log archive, or None."""
        from . import digest
        try:
            arch = next((x for x in self.build_files(build_id) if re.search(pattern, x.get("name", ""))), None)
            if not arch:
                return None
            resp = self.open_file(build_id, arch["id"])
            try:
                return digest.find_model_version(resp)
            finally:
                resp.close()
        except Exception:  # noqa: BLE001 - optional evidence
            return None

    def test_status(self, build_id: int, name: str):
        """'PASSED', 'FAILED' or 'NOT_RUN' for one test of one build; None if absent or unknown."""
        q = name.replace("\\", "\\\\").replace('"', '\\"')
        d = self.gql('{ build(id: "%d") { tests(first: 1, filters: {eq: {name: "%s"}}) '
                     '{ edges { node { status } } } } }' % (build_id, q))
        edges = (((d or {}).get("build") or {}).get("tests") or {}).get("edges") or []
        return edges[0]["node"]["status"] if edges else None

    def test_id(self, build_id: int, name: str):
        """The id of one test of one build (to read its output), or None."""
        q = name.replace("\\", "\\\\").replace('"', '\\"')
        d = self.gql('{ build(id: "%d") { tests(first: 1, filters: {eq: {name: "%s"}}) '
                     '{ edges { node { id } } } } }' % (build_id, q))
        edges = (((d or {}).get("build") or {}).get("tests") or {}).get("edges") or []
        try:
            return int(edges[0]["node"]["id"]) if edges else None
        except (KeyError, TypeError, ValueError):
            return None

    def build_failures(self, build, include_notrun=False, cache=False):
        """Failed tests of one build: GraphQL, else the old viewTest page."""
        tests, ok = {}, True
        for status in ["FAILED"] + (["NOT_RUN"] if include_notrun else []):
            after = ""
            while True:
                d = self.gql('{ build(id: "%d") { tests(first: 100%s, filters: {eq: {status: %s}}) '
                             '{ pageInfo { hasNextPage endCursor } edges { node { id name status details } } } } }'
                             % (build["id"], f', after: "{after}"' if after else "", status))
                if not d or not d.get("build"):
                    ok = False
                    break
                conn = d["build"]["tests"]
                for e in conn.get("edges", []):
                    n = e["node"]
                    tests[n["name"]] = {
                        "status": "Not Run" if n.get("status") == "NOT_RUN" else "Failed",
                        "details": str(n.get("details") or "").strip(),
                        "url": f"{self.base}/tests/{n['id']}", "btid": _int(n["id"]),
                    }
                if not conn["pageInfo"].get("hasNextPage"):
                    break
                after = conn["pageInfo"]["endCursor"]
            if not ok:
                break
        return tests if ok else self._legacy_failures(build, include_notrun, cache)

    def _legacy_failures(self, build, include_notrun=False, cache=False):
        tests = {}
        modes = (["onlyfailed"] if build["fail"] else []) + (["onlynotrun"] if include_notrun and build["notrun"] else [])
        for mode in modes:
            data = self.http.get_json(f"{self.base}/api/v1/viewTest.php?buildid={build['id']}&{mode}", cache=cache)
            for t in data.get("tests", []):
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
        d = self.gql('{ test(id: "%d") { output } }' % btid)
        if d is not None:
            return (d.get("test") or {}).get("output") or ""
        try:
            data = self.http.get_json(self.url("testDetails.php", buildtestid=btid), cache=cache, retries=1)
        except Exception:  # noqa: BLE001 - output is optional evidence
            return ""
        return find_key(data.get("test", data) if isinstance(data, dict) else data, "output") or ""
