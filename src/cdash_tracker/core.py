"""Diff failures between two CDash testing days and rank suspect changes."""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import urllib.error
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import __version__
from .cdash import CDash
from .github import GitHub, github_token
from .http import Http
from .profile import Profile

BUILD_FIELDS = ("id", "url", "fail", "notrun", "pass", "revision", "builddate")


def resolve_date(s: str, today: dt.date, anchor: dt.date | None = None) -> dt.date:
    s = s.strip().lower()
    if s == "today":
        return today
    if s == "yesterday":
        return today - dt.timedelta(days=1)
    if re.fullmatch(r"-\d+", s):
        return (anchor or today) - dt.timedelta(days=int(s[1:]))
    return dt.date.fromisoformat(s)


def collect_day(cdash: CDash, date: dt.date, today: dt.date, opts) -> dict:
    """-> {key: build with 'tests' and 'revision'} for one testing day (latest build per key)."""
    cache = date < today - dt.timedelta(days=1) and not opts.no_cache  # old days no longer change
    keep = {}
    for b in cdash.builds(date.isoformat(), cache):
        if opts.group and not re.search(opts.group, b["group"], re.I):
            continue
        if opts.site and not re.search(opts.site, b["site"], re.I):
            continue
        if opts.build and not re.search(opts.build, b["buildname"], re.I):
            continue
        key = f"{b['group']} | {b['site']} | {b['buildname']}"
        if key not in keep or b["id"] > keep[key]["id"]:
            keep[key] = b

    def fill(b):
        b["tests"] = cdash.failed_tests(b, opts.include_notrun, cache)
        b["revision"] = cdash.revision(b, cache)
        return b

    with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
        list(ex.map(fill, keep.values()))
    return keep


def run(profile: Profile, opts, http: Http | None = None) -> dict:
    today = opts.today or dt.datetime.now(dt.timezone.utc).date()
    date = resolve_date(opts.date, today)
    ref = resolve_date(opts.ref, today, anchor=date)
    if ref >= date:
        raise SystemExit("--ref must be earlier than --date")
    http = http or Http(None if opts.no_cache else Path(opts.cache_dir).expanduser(), opts.verbose)
    cdash = CDash(http, profile.cdash_url, profile.cdash_project)
    notes = []

    print(f"CDash {profile.cdash_project}: {date} vs {ref}", file=sys.stderr)
    cur = collect_day(cdash, date, today, opts)
    old = collect_day(cdash, ref, today, opts)
    if not cur:
        notes.append(f"No builds found on {date}: nothing submitted yet, or the filters are too narrow.")
    if not old:
        notes.append(f"No builds found on the reference day {ref}, so nothing can be classified as new or fixed.")

    # ---- diff failures build by build
    builds, failures, infos = [], [], []
    for key in sorted(set(cur) | set(old)):
        c, o = cur.get(key), old.get(key)
        b = c or o
        bi = len(builds)
        builds.append({
            "key": key, "group": b["group"], "site": b["site"], "buildname": b["buildname"],
            "branch": profile.branch_for(b["buildname"]),
            "cur": c and {k: c[k] for k in BUILD_FIELDS}, "ref": o and {k: o[k] for k in BUILD_FIELDS},
            "status": "matched" if c and o else "no-reference" if c else "missing-today", "range": None,
        })
        ct, ot = (c or {}).get("tests", {}), (o or {}).get("tests", {})
        for name in sorted(set(ct) | set(ot)):
            if name in ct:
                cat, t = (("persist" if name in ot else "new") if o else "noref"), ct[name]
            elif c:
                cat, t = "fixed", ot[name]
            else:
                continue  # the build did not report today, so the test cannot be called fixed
            info = profile.parse_test(name, b["group"], b["buildname"], b["site"])
            infos.append(info)
            failures.append({
                "test": name, "category": cat, "status": t["status"], "details": t["details"], "url": t["url"],
                "kind": profile.failure_kind(t["details"], t["status"]), "build": bi, "group": b["group"],
                "site": b["site"], "buildname": b["buildname"], "comps": sorted(info["comps"]),
                "machine": info["machine"], "compiler": info["compiler"], "suspects": [], "hint": "",
            })

    # ---- commit ranges: one per distinct base..head, shared by many builds
    ranges, changes = {}, {}
    gh = None
    if not opts.no_github and profile.repo:
        token = github_token()
        if not token:
            notes.append("No GitHub token found: using the unauthenticated API (60 requests/hour). Set GITHUB_TOKEN.")
        gh = GitHub(http, profile, token)
    elif not profile.repo:
        notes.append("No repository configured, so failures are diffed but not attributed.")
    new_by_build = Counter(f["build"] for f in failures if f["category"] == "new")
    for bi, b in enumerate(builds):
        if b["status"] != "matched" or not new_by_build.get(bi) or gh is None:
            continue
        base, head = b["ref"]["revision"], b["cur"]["revision"]
        rk = f"{base[:12]}..{head[:12]}" if base and head else f"{b['branch']}@{ref}..{date}"
        b["range"] = rk
        if rk in ranges:
            continue
        r = ranges[rk] = {"id": rk, "branch": b["branch"], "base": base, "head": head, "method": "revision",
                          "n_commits": 0, "changes": [], "url": "", "note": ""}
        try:
            if base and head and base == head:
                r["method"] = "same-revision"
                r["note"] = "Same source revision on both days."
                continue
            if base and head:
                commits, status, total = gh.commits_between(base, head)
                r.update(n_commits=total, url=f"{gh.web}/compare/{base}...{head}")
                if status in ("behind", "diverged"):
                    r["note"] = (f"History is '{status}' between the two builds (branch reset or rebuilt?); "
                                 "showing commits only reachable from today's revision.")
            else:
                since = f"{ref.isoformat()}T00:00:00Z"
                until = f"{(date + dt.timedelta(days=1)).isoformat()}T00:00:00Z"
                commits = gh.commits_in_window(b["branch"], since, until)
                r.update(method="time-window", n_commits=len(commits), url=f"{gh.web}/commits/{b['branch']}",
                         note=f"CDash has no source revision for this build, so the range is every commit on "
                              f"'{b['branch']}' dated {ref} through {date} (branch guessed from the build name).")
            for ch in gh.changes_from_commits(commits, b["branch"]):
                d = gh.describe(ch)
                if d["id"] not in changes:
                    d["fsum"] = profile.summarize_files(d["files"])
                    changes[d["id"]] = d
                r["changes"].append(d["id"])
        except RuntimeError as e:
            r["note"] = f"Could not get the commit range: {e}"
            notes.append(str(e))
        except urllib.error.HTTPError as e:
            r["note"] = (f"GitHub returned {e.code} for this range: the revision is not in {profile.repo} "
                         "(a fork, or a local test merge that was never pushed?).")

    # ---- rank suspects for each new failure
    roll = defaultdict(lambda: {"top": 0, "any": 0, "score": 0.0, "sites": set(), "tests": set(), "kinds": Counter()})
    for f, info in zip(failures, infos):
        if f["category"] != "new":
            continue
        r = ranges.get(builds[f["build"]]["range"] or "")
        if r is None:
            continue
        ranked = []
        for cid in r["changes"]:
            sc, why = profile.score(changes[cid], info, f["kind"])
            if sc > 0:
                ranked.append({"id": cid, "score": sc, "confidence": profile.confidence(sc), "why": why})
        ranked.sort(key=lambda x: -x["score"])
        f["suspects"] = ranked[: opts.top]
        if r["method"] == "same-revision":
            f["hint"] = profile.hints.get("no_change", "")
        elif not ranked or ranked[0]["score"] < profile.w["medium"]:
            f["hint"] = profile.hints.get("no_suspect", "")
        else:
            f["hint"] = profile.hints.get(f["kind"], profile.hints.get("unknown", ""))
        for i, sus in enumerate(f["suspects"]):
            if sus["score"] < profile.w["medium"]:
                continue
            e = roll[sus["id"]]
            e["any"] += 1
            e["score"] += sus["score"]
            e["sites"].add(f["site"])
            e["tests"].add(f["test"])
            if i == 0:
                e["top"] += 1
                e["kinds"][f["kind"]] += 1
    rollup = sorted(
        ({"id": k, "top": v["top"], "any": v["any"], "score": round(v["score"], 1), "sites": sorted(v["sites"]),
          "n_tests": len(v["tests"]), "kinds": dict(v["kinds"])} for k, v in roll.items()),
        key=lambda x: (-x["top"], -x["score"]),
    )

    for ch in changes.values():  # slim down for output
        files, fs = ch.pop("files"), ch.pop("fsum")
        ch["n_files"] = len(files)
        ch["areas"] = sorted(fs["comp_n"], key=lambda c: -fs["comp_n"][c])[:6] + sorted(fs["shared"]) + (
            ["machine files"] if fs["machine_files"] else [])
        ch["sample_files"] = files[:12]

    counts = Counter(f["category"] for f in failures)
    return {
        "meta": {
            "project": profile.name, "date": date.isoformat(), "ref": ref.isoformat(), "repo": profile.repo,
            "cdash_url": profile.cdash_url, "cdash_project": profile.cdash_project, "profile": profile.source,
            "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "version": __version__,
            "notes": sorted(set(notes)), "api_calls": http.calls,
            "counts": {k: counts.get(k, 0) for k in ("new", "persist", "fixed", "noref")},
            "builds": {"today": len(cur), "ref": len(old),
                       "missing_today": sum(b["status"] == "missing-today" for b in builds)},
        },
        "builds": builds, "ranges": ranges, "changes": changes, "failures": failures, "rollup": rollup,
    }


def apply_state(res: dict, path: Path) -> None:
    """Carry 'failing since' and the suspects found on the first failing day across daily runs."""
    state = json.loads(path.read_text()) if path.exists() else {"date": "", "tests": {}}
    date, ref, tests, new_tests = res["meta"]["date"], res["meta"]["ref"], state.get("tests", {}), {}
    for f in res["failures"]:
        if f["category"] == "fixed":
            continue
        key = f"{res['builds'][f['build']]['key']} | {f['test']}"
        old = tests.get(key)
        if f["category"] == "new":
            since, exact = date, True
            onset = [{"id": s["id"], "score": s["score"], "author": res["changes"][s["id"]]["author"],
                      "url": res["changes"][s["id"]]["url"], "title": res["changes"][s["id"]]["title"]}
                     for s in f["suspects"][:3]]
        elif old and old["last_seen"] >= ref:  # an unbroken failing streak we have been watching
            since, exact, onset = old["first_seen"], old.get("exact", False), old.get("onset", [])
        else:  # already failing when tracking started
            since, exact, onset = ref, False, []
        f["since"], f["since_exact"] = since, exact
        if f["category"] != "new" and onset:
            f["onset_suspects"] = onset
        new_tests[key] = {"first_seen": since, "exact": exact, "last_seen": date, "onset": onset}
    if date >= state.get("date", ""):  # never let a back-dated run overwrite newer state
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"date": date, "tests": new_tests}, indent=1, sort_keys=True))
