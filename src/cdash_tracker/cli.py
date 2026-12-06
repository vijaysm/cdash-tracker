"""Command line entry point."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import urllib.parse
from pathlib import Path

from . import __version__
from .cdash import CDash, shape
from .core import apply_state, resolve_date, run
from .github import github_token
from .http import Http
from .profile import BUILTIN, Profile
from .report import to_html, to_markdown, write_site

DESCRIPTION = """Compare the failed tests on one CDash testing day with another day, find the
code merged in between, and rank the changes most likely to have caused each new failure."""


def build_parser():
    ap = argparse.ArgumentParser(prog="cdash-tracker", description=DESCRIPTION)
    ap.add_argument("cdash", nargs="?", metavar="CDASH_ADDRESS",
                    help="dashboard address, e.g. 'https://my.cdash.org/index.php?project=E3SM'")
    ap.add_argument("source", nargs="?", metavar="REPO_ADDRESS",
                    help="source repository, e.g. https://github.com/E3SM-Project/E3SM or git@github.com:owner/name.git")
    ap.add_argument("--profile", help="built-in profile (e3sm, generic) or path to a .toml "
                    "(default: chosen from the addresses; e3sm when none are given)")
    ap.add_argument("--date", default="today", help="testing day to inspect: YYYY-MM-DD, today, yesterday (default: today, UTC)")
    ap.add_argument("--ref", default="-1", help="day to compare against: YYYY-MM-DD, or -N days before --date (default: -1)")
    ap.add_argument("--cdash-url", help="override the profile's CDash server")
    ap.add_argument("--project", help="override the profile's CDash project")
    ap.add_argument("--repo", help="GitHub repository as owner/name or as an address (same as REPO_ADDRESS)")
    ap.add_argument("--github-api", help="override the GitHub API base URL (GitHub Enterprise)")
    ap.add_argument("--branch", help="override the branch assumed when no branch rule matches a build name")
    ap.add_argument("--group", help="regex filter on CDash build group")
    ap.add_argument("--site", help="regex filter on site (machine)")
    ap.add_argument("--build", help="regex filter on build name")
    ap.add_argument("--include-notrun", action="store_true", help="count 'Not Run' tests as failures")
    ap.add_argument("--top", type=int, default=5, help="suspects kept per failing test (default: 5)")
    ap.add_argument("--max-logs", type=int, default=200,
                    help="read the CDash output of at most this many failing tests to find error lines; 0 disables (default: 200)")
    ap.add_argument("--no-github", action="store_true", help="only diff failures; skip attribution")
    ap.add_argument("--out", default="cdash-tracker-out", help="directory for reports (default: cdash-tracker-out)")
    ap.add_argument("--format", default="html,md,json", help="comma list of html, md, json (default: all)")
    ap.add_argument("--state", help="JSON file that carries 'failing since' between daily runs")
    ap.add_argument("--site-dir", help="also write index.html (latest) and archive.html here; --out must be inside it")
    ap.add_argument("--summary", help="append the Markdown report to this file (e.g. $GITHUB_STEP_SUMMARY)")
    ap.add_argument("--cache-dir", default="~/.cache/cdash-tracker")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--jobs", type=int, default=6, help="parallel CDash requests (default: 6)")
    ap.add_argument("--print", dest="print_md", action="store_true", help="print the Markdown report to stdout")
    ap.add_argument("--probe", action="store_true",
                    help="print the structure of the CDash responses for --date and exit (for checking a new server)")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=__version__)
    ap.set_defaults(today=None)
    return ap


def parse_cdash_address(addr: str):
    """'https://host/sub/index.php?project=X' -> ('https://host/sub', 'X')."""
    u = urllib.parse.urlsplit(addr if "://" in addr else "https://" + addr)
    project = (urllib.parse.parse_qs(u.query).get("project") or [""])[0]
    path = re.sub(r"/[^/]*\.php$", "", u.path).rstrip("/")
    path = re.sub(r"/api/v1$", "", path)
    return f"{u.scheme}://{u.netloc}{path}", project


def parse_repo_address(addr: str) -> str:
    """Accept https, ssh or owner/name forms and return 'owner/name'."""
    m = re.search(r"(?:github\.com[:/])?([\w.\-]+)/([\w.\-]+?)(?:\.git)?/?$", addr.strip())
    if not m:
        raise SystemExit(f"Cannot read a GitHub repository from '{addr}'.")
    return f"{m.group(1)}/{m.group(2)}"


def pick_profile(project: str, repo: str) -> str:
    """Choose the built-in profile written for this project, else the generic one."""
    for name in BUILTIN:
        p = Profile.load(name)
        if (repo and p.repo.lower() == repo.lower()) or (project and not repo and p.cdash_project.lower() == project.lower()):
            return name
    return "generic"


def load_profile(args) -> Profile:
    url = project = repo = None
    if args.cdash:
        url, project = parse_cdash_address(args.cdash)
    if args.source:
        repo = parse_repo_address(args.source)
    url, project = args.cdash_url or url, args.project or project
    repo = parse_repo_address(args.repo) if args.repo else repo
    name = args.profile or (pick_profile(project or "", repo or "") if (project or repo) else "e3sm")
    p = Profile.load(name)
    over = {"cdash_url": url, "cdash_project": project, "repo": repo,
            "default_branch": args.branch, "github_api": args.github_api}
    d = dict(p.d)
    d["project"] = dict(d["project"]) | {k: v for k, v in over.items() if v}
    if not d["project"]["name"]:
        d["project"]["name"] = d["project"]["cdash_project"]
    p = Profile(d, p.source)
    if not p.cdash_project:
        raise SystemExit("No CDash project: give the dashboard address (with ?project=NAME) or pass --project.")
    if p.repo and not args.branch and p.source == "builtin:generic":
        try:  # ask GitHub which branch is the default instead of assuming "main"
            info = Http().get_json(f"{p.github_api.rstrip('/')}/repos/{p.repo}",
                                   headers={"Authorization": f"Bearer {t}"} if (t := github_token()) else None)
            if info.get("default_branch"):
                d["project"]["default_branch"] = info["default_branch"]
                p = Profile(d, p.source)
        except Exception:  # noqa: BLE001 - the configured default still works
            pass
    return p


def probe(profile: Profile, args) -> int:
    """Show what the server actually returns, so field-name mismatches are easy to spot."""
    today = dt.datetime.now(dt.timezone.utc).date()
    date = resolve_date(args.date, today).isoformat()
    cd = CDash(Http(None, True), profile.cdash_url, profile.cdash_project)
    idx = cd.index(date)
    groups = idx.get("buildgroups", [])
    print(f"index.php {date}: top-level keys = {sorted(idx)[:40]}")
    print(f"build groups: {[(g.get('name'), len(g.get('builds', []))) for g in groups]}")
    builds = cd.builds(date)
    print(f"parsed {len(builds)} builds; with failures: {sum(1 for b in builds if b['fail'])}")
    first = next((b for g in groups for b in g.get("builds", [])), None)
    if first is None:
        print("no builds on this day; try another --date")
        return 1
    print("first build structure:")
    print(json.dumps(shape(first), indent=1))
    target = next((b for b in builds if b["fail"]), builds[0])
    bid, base, proj = target["id"], cd.base, urllib.parse.quote(profile.cdash_project)
    print(f"\ntarget build {bid} ({target['site']} / {target['buildname']}), CDash reports {target['fail']} failed")
    failed = f"project={proj}&date={date}&filtercount=1&showfilters=1&field1=status&compare1=61&value1=Failed"
    candidates = [
        f"{base}/api/v1/viewTest.php?buildid={bid}&onlyfailed",
        f"{base}/api/v1/viewTest.php?buildid={bid}&onlyfailed=1",
        f"{base}/api/v1/viewTest.php?buildid={bid}",
        f"{base}/api/v1/queryTests.php?{failed}&limit=3",
        f"{base}/api/v1/queryTests.php?project={proj}&date={date}&limit=3",
        f"{base}/api/v1/buildSummary.php?buildid={bid}",
        f"{base}/api/v1/viewUpdate.php?buildid={bid}",
        f"{base}/api/v1/viewNotes.php?buildid={bid}",
        f"{base}/api/v1/viewBuildError.php?buildid={bid}",
        f"{base}/api/v1/testOverview.php?project={proj}&date={date}",
    ]
    found = {}
    for url in candidates:
        try:
            data = cd.http.get_json(url, retries=1)
            found[url] = data
            print(f"OK   {url}\n{json.dumps(shape(data, 4), indent=1)[:3500]}")
        except Exception as e:  # noqa: BLE001 - diagnostic output
            print(f"FAIL {url}: {e}")
    def gql(label, q, limit=3000):
        try:
            data = cd.http.post_json(f"{base}/graphql", {"query": q})
            print(f"OK   graphql {label}\n{json.dumps(data, indent=1)[:limit]}")
            return data.get("data") or {}
        except Exception as e:  # noqa: BLE001
            print(f"FAIL graphql {label}: {e}")
            return {}

    tref = "type { name kind ofType { name kind ofType { name kind ofType { name } } } }"
    gql("query fields", "{ __schema { queryType { fields { name args { name } } } } }", 2500)
    d = gql("Build field types", "{ __type(name: \"Build\") { fields { name args { name %s } %s } } }" % (tref, tref), 200)

    def leaf(t):
        while t and not t.get("name"):
            t = t.get("ofType")
        return (t or {}).get("name")

    types = {f["name"]: leaf(f["type"]) for f in ((d.get("__type") or {}).get("fields") or [])}
    print("Build field -> type:", types)
    for fld in ("updateStep", "notes", "tests", "site", "labels"):
        if types.get(fld):
            gql(f"type {types[fld]}", "{ __type(name: \"%s\") { fields { name args { name %s } %s } inputFields { name } } }"
                % (types[fld], tref, tref), 1800)
    for tname in ("TestStatus", "BuildTestsFilterInput", "BuildTestsFilterInputMultiFilterInput", "Update", "UpdateStep", "Note"):
        gql(f"type {tname}", "{ __type(name: \"%s\") { kind enumValues { name } fields { name } inputFields { name %s } } }" % (tname, tref), 1500)
    raw = [b for g in groups for b in g.get("builds", [])]
    upd = next((b for b in raw if b.get("hasupdate")), None)
    print("builds with hasupdate:", sum(1 for b in raw if b.get("hasupdate")), "of", len(raw),
          "| example:", upd and (upd.get("id"), upd.get("site"), upd.get("buildname")))
    for label, b in (("failing build", bid), ("build with update", upd and upd.get("id"))):
        if not b:
            continue
        gql(f"{label} {b}: update and notes",
            "{ build(id: \"%s\") { name startTime endTime submissionTime sourceDirectory command "
            "updateStep { revision priorRevision command type } notes(first: 3) { edges { node { name text } } } } }" % b, 4000)
    gql("failed tests with output",
        "{ build(id: \"%d\") { failedTestsCount notRunTestsCount tests(first: 2, filters: {eq: {status: FAILED}}) "
        "{ pageInfo { hasNextPage endCursor } edges { node { id name status details output } } } } }" % bid, 5000)
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    profile = load_profile(args)
    if args.probe:
        return probe(profile, args)
    res = run(profile, args)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if args.state:
        apply_state(res, Path(args.state), profile)
    stem = f"report-{res['meta']['date']}-vs-{res['meta']['ref']}"
    writers = {"json": lambda: json.dumps(res, indent=1), "md": lambda: to_markdown(res), "html": lambda: to_html(res)}
    formats = [f.strip() for f in args.format.split(",") if f.strip()]
    for fmt in formats:
        (out / f"{stem}.{fmt}").write_text(writers[fmt]())
        print(f"wrote {out / f'{stem}.{fmt}'}", file=sys.stderr)
    if args.site_dir:
        if not {"html", "json"} <= set(formats):
            raise SystemExit("--site-dir needs both html and json in --format")
        write_site(Path(args.site_dir), out / f"{stem}.html", out)
    if args.summary:
        with open(args.summary, "a") as fh:
            fh.write(to_markdown(res, max_list=25) + "\n")
    for g in res["causes"][:8]:
        print(f"  cause [{g['label']}] {g['group'][:70]}: {g['n']} tests", file=sys.stderr)
    c = res["meta"]["counts"]
    print(f"{c['new']} new, {c['persist']} still failing, {c['fixed']} fixed ({res['meta']['api_calls']} API calls)",
          file=sys.stderr)
    for r in res["rollup"][:5]:
        p = res["changes"][r["id"]]
        print(f"  suspect {p['id']} {p['author']} ({p['branch']}): top for {r['top']} tests - {p['title'][:60]}",
              file=sys.stderr)
    if args.print_md:
        print(to_markdown(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
