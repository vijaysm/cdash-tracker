"""Command line entry point."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import urllib.parse
from pathlib import Path

from . import __version__, ledger
from .cdash import CDash, shape
from .core import resolve_date, run
from .github import github_token
from .http import Http
from .profile import BUILTIN, Profile
from .patterns import signature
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
    ap.add_argument("--test", help="regex filter on test name (scoped profiles set this per build group)")
    ap.add_argument("--include-notrun", action="store_true", help="count 'Not Run' tests as failures")
    ap.add_argument("--top", type=int, default=5, help="suspects kept per failing test (default: 5)")
    ap.add_argument("--max-logs", type=int, default=600,
                    help="read the CDash output of at most this many failing tests to find error lines; 0 disables (default: 600)")
    ap.add_argument("--save-logs", type=int, default=0, metavar="N",
                    help="save the raw CDash output of the first N new failures under OUT/logs-DATE/ (for tuning patterns)")
    ap.add_argument("--no-digest", action="store_true",
                    help="do not read the log archives uploaded with failing builds")
    ap.add_argument("--digest-builds", type=int, default=80,
                    help="read the log archives of at most this many failing builds (default: 80)")
    ap.add_argument("--digest-mb", type=float, default=800,
                    help="download at most this many MB of log archives per run; cached ones are free (default: 800)")
    ap.add_argument("--digest-file-mb", type=float, default=100,
                    help="skip log archives larger than this (default: 100 MB)")
    ap.add_argument("--max-archive-revisions", type=int, default=60,
                    help="read the source revision from at most this many builds' log archives when CDash has none (default: 60)")
    ap.add_argument("--no-github", action="store_true", help="only diff failures; skip attribution")
    ap.add_argument("--out", default="cdash-tracker-out", help="directory for reports (default: cdash-tracker-out)")
    ap.add_argument("--format", default="html,md,json", help="comma list of html, md, json (default: all)")
    ap.add_argument("--lookback", type=int, default=7,
                    help="days of CDash history used to find when each failure started (default: 7)")
    ap.add_argument("--no-clone", action="store_true",
                    help="do not fetch a local commit graph (ranges then come from the GitHub API, and the "
                         "'passes on another machine' check is skipped)")
    ap.add_argument("--max-peer-ranges", type=int, default=150,
                    help="at most this many extra commit ranges for onsets of the same test on other builds (default: 150)")
    ap.add_argument("--max-status-checks", type=int, default=80,
                    help="at most this many CDash lookups for the 'passes on another machine' check (default: 80)")
    ap.add_argument("--site-dir", help="also write index.html (latest) and archive.html here; --out must be inside it")
    ap.add_argument("--review", choices=("auto", "on", "off"), default="auto",
                    help="have a model review each cause group's cause and attribution (auto: when LLM_KEY, "
                         "LLM_ENDPOINT or ANTHROPIC_API_KEY is set; default)")
    ap.add_argument("--review-model", default=None,
                    help="model for --review (default: $LLM_MODEL, else claude-sonnet-5-5); the server is $LLM_ENDPOINT "
                         "(Anthropic or any OpenAI-compatible API) and the key $LLM_KEY, see llm.py")
    ap.add_argument("--review-max", type=int, default=80,
                    help="review at most this many cause groups, largest and newest first (default: 80)")
    ap.add_argument("--rerun-url", default="",
                    help="page that starts a new analysis (e.g. the GitHub workflow page); the site shows a "
                         "'Re-run analysis' button linking to it and the status of its latest run")
    ap.add_argument("--rebuild-ledger", action="store_true",
                    help="rebuild the failure history (ledger.json) from every report in --out instead of updating it")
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
    """Show what the server answers, so a new CDash version or project is easy to check."""
    today = dt.datetime.now(dt.timezone.utc).date()
    date = resolve_date(args.date, today).isoformat()
    cd = CDash(Http(None, args.verbose), profile.cdash_url, profile.cdash_project,
               profile.d["project"].get("revision_note_pattern", ""))
    idx = cd.index(date)
    print(f"index.php {date}: top-level keys = {sorted(idx)[:40]}")
    print(f"build groups: {[(g.get('name'), len(g.get('builds', []))) for g in idx.get('buildgroups', [])]}")
    builds = cd.builds(date)
    failing = [b for b in builds if b["fail"]]
    print(f"parsed {len(builds)} builds; with failures: {len(failing)}; failed tests per index: {sum(b['fail'] for b in builds)}")
    if not builds:
        print("no builds on this day; try another --date")
        return 1
    day = cd.day_failures(date)
    print("queryTests.php: " + ("not available (will ask build by build)" if day is None else
          f"{sum(len(v) for v in day.values())} failed tests in {len(day)} builds"))
    target = failing[0] if failing else builds[0]
    print(f"target build {target['id']} ({target['site']} / {target['buildname']}), CDash reports {target['fail']} failed")
    tests = cd.build_failures(target)
    print(f"GraphQL: {'available' if cd._gql_ok else 'not available, using api/v1'}; "
          f"failed tests read for the build: {len(tests)}")
    cd.build_info(target)
    print(f"source revision: {target['revision']}")
    sample = [(n, t) for n, t in tests.items() if t["btid"]][:3]
    for name, t in sample:
        out = cd.test_output(t["btid"])
        print(f"output of {name}: {len(out)} characters; details: {t['details']!r}; signature: {profile.error_signature(out)}")
    if not sample:
        print("test output: no test ids found, so logs cannot be read")
    if args.verbose and failing:
        print("first build as returned by index.php:")
        print(json.dumps(shape(next(b for g in idx["buildgroups"] for b in g.get("builds", []))), indent=1))
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    profile = load_profile(args)
    if args.probe:
        return probe(profile, args)
    res = run(profile, args)
    res["meta"]["rerun_url"] = args.rerun_url
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    # the record of every failure across reports: ages, time to fix, failures that came back
    led = ledger.update(None if args.rebuild_ledger else ledger.load(out / "ledger.json"), res, out)
    ledger.annotate(res, led)
    ledger.save(out / "ledger.json", led)
    res["meta"]["ledger"] = {"through": led["through"], "records": len(led["entries"])}
    stem = f"report-{res['meta']['date']}-vs-{res['meta']['ref']}"
    writers = {"json": lambda: json.dumps(res, indent=1), "md": lambda: to_markdown(res), "html": lambda: to_html(res)}
    formats = [f.strip() for f in args.format.split(",") if f.strip()]
    for fmt in formats:
        (out / f"{stem}.{fmt}").write_text(writers[fmt]())
        print(f"wrote {out / f'{stem}.{fmt}'}", file=sys.stderr)
    rows = [{"date": res["meta"]["date"], "site": f["site"], "build": f["buildname"], "test": f["test"],
             "kind": f["kind"], "class": f.get("digest_class", ""), "digest": f.get("digest", ""),
             "cause": (f.get("cause") or {}).get("type"), "attribution": f.get("attribution"), "url": f.get("url", "")}
            for f in res["failures"] if f.get("digest")]
    for r in rows:
        r["signature"] = signature(r)
    if rows:  # the corpus of digests and inferred causes, for evaluation and later training
        (out / f"digests-{res['meta']['date']}.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    if args.site_dir:
        if not {"html", "json"} <= set(formats):
            raise SystemExit("--site-dir needs both html and json in --format")
        write_site(Path(args.site_dir), out / f"{stem}.html", out, rerun_url=args.rerun_url)
        ledger.write_history(Path(args.site_dir), led, res["changes"], rerun_url=args.rerun_url)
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
        print(f"  {p['id']} {p['author']}: named for {r['top']}, candidate for {r['any'] - r['top']} - {p['title'][:60]}",
              file=sys.stderr)
    if args.print_md:
        print(to_markdown(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
