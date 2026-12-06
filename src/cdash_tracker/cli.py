"""Command line entry point."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from . import __version__
from .cdash import CDash, shape
from .core import apply_state, resolve_date, run
from .http import Http
from .profile import Profile
from .report import to_html, to_markdown, write_site

DESCRIPTION = """Compare the failed tests on one CDash testing day with another day, find the
code merged in between, and rank the changes most likely to have caused each new failure."""


def build_parser():
    ap = argparse.ArgumentParser(prog="cdash-tracker", description=DESCRIPTION)
    ap.add_argument("--profile", default="e3sm", help="built-in profile (e3sm, generic) or path to a .toml (default: e3sm)")
    ap.add_argument("--date", default="today", help="testing day to inspect: YYYY-MM-DD, today, yesterday (default: today, UTC)")
    ap.add_argument("--ref", default="-1", help="day to compare against: YYYY-MM-DD, or -N days before --date (default: -1)")
    ap.add_argument("--cdash-url", help="override the profile's CDash server")
    ap.add_argument("--project", help="override the profile's CDash project")
    ap.add_argument("--repo", help="override the profile's GitHub repository (owner/name)")
    ap.add_argument("--github-api", help="override the GitHub API base URL (GitHub Enterprise)")
    ap.add_argument("--branch", help="override the branch assumed when no branch rule matches a build name")
    ap.add_argument("--group", help="regex filter on CDash build group")
    ap.add_argument("--site", help="regex filter on site (machine)")
    ap.add_argument("--build", help="regex filter on build name")
    ap.add_argument("--include-notrun", action="store_true", help="count 'Not Run' tests as failures")
    ap.add_argument("--top", type=int, default=5, help="suspects kept per failing test (default: 5)")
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


def load_profile(args) -> Profile:
    p = Profile.load(args.profile)
    over = {"cdash_url": args.cdash_url, "cdash_project": args.project, "repo": args.repo,
            "default_branch": args.branch, "github_api": args.github_api}
    if any(over.values()):
        d = dict(p.d)
        d["project"] = dict(d["project"]) | {k: v for k, v in over.items() if v}
        if args.project and not args.profile.startswith("e3sm"):
            d["project"]["name"] = d["project"].get("name") or args.project
        p = Profile(d, p.source)
    if not p.cdash_project:
        raise SystemExit("No CDash project configured: pass --project or use a profile that sets it.")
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
    print(f"\nviewTest.php for build {target['id']} ({target['site']} / {target['buildname']}):")
    vt = cd.view_test(target["id"])
    print(json.dumps(shape({k: v for k, v in vt.items() if k == "tests"} or vt), indent=1))
    print(f"parsed failed tests: {len(cd.failed_tests(target))} (CDash reports {target['fail']})")
    print(f"revision: {cd.revision(target)}")
    for page in ("buildSummary.php", "viewUpdate.php"):
        try:
            data = cd.http.get_json(cd.url(page, buildid=target["id"]))
            print(f"{page} 'update' structure:")
            print(json.dumps(shape(data.get("update", data), 2), indent=1))
        except Exception as e:  # noqa: BLE001 - diagnostic output
            print(f"{page}: {e}")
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
        apply_state(res, Path(args.state))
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
