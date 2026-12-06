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

BUILD_FIELDS = ("id", "url", "fail", "notrun", "pass", "revision", "builddate", "start")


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

    day = cdash.day_failures(date.isoformat(), opts.include_notrun, cache)

    def fill(b):
        want = b["fail"] + (b["notrun"] if opts.include_notrun else 0)
        tests = (day or {}).get(b["id"], {})
        if want and len(tests) != want:  # the day query missed some (or is unavailable): ask the build itself
            tests = cdash.build_failures(b, opts.include_notrun, cache) or tests
        b["tests"] = tests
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
    cdash = CDash(http, profile.cdash_url, profile.cdash_project, profile.d["project"].get("revision_note_pattern", ""))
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
            fl = info["fields"]
            norm = ".".join(x for x in (fl.get("type"), fl.get("grid"), fl.get("compset"), fl.get("mods")) if x) \
                if info["structured"] and fl.get("compset") else name
            failures.append({
                "test": name, "category": cat, "status": t["status"], "details": t["details"], "url": t["url"],
                "kind": profile.failure_kind(t["details"], t["status"]), "build": bi, "group": b["group"],
                "site": b["site"], "buildname": b["buildname"], "comps": sorted(info["comps"]),
                "machine": info["machine"], "compiler": info["compiler"], "suspects": [], "hint": "",
                "norm": norm, "btid": t.get("btid", 0), "error": None,
            })

    # ---- error signatures from the test output (new failures first, bounded)
    order = {"new": 0, "noref": 1, "persist": 2}
    want = sorted((f for f in failures if f["category"] in order and f["btid"]), key=lambda f: order[f["category"]])
    want = want[: max(0, opts.max_logs)]

    got_output, saved, per_slot = [0], [0], Counter()
    info_of = {id(f): info for f, info in zip(failures, infos)}

    def read_log(f):
        out = cdash.test_output(f["btid"])
        got_output[0] += bool(out)
        slot = (f["site"], f["kind"], f["category"])
        if out and opts.save_logs and saved[0] < opts.save_logs and per_slot[slot] < 2:
            saved[0] += 1
            per_slot[slot] += 1
            d = Path(opts.out) / f"logs-{date}"
            d.mkdir(parents=True, exist_ok=True)
            (d / (re.sub(r"[^\w.\-]+", "_", f"{f['site']}__{f['test']}")[:150] + ".txt")).write_text(out)
        f["error"] = profile.error_signature(out)
        e = f["error"]
        if e:
            info_of[id(f)]["log_files"] = e.pop("tokens", set())
        if e and e.get("phase") and f["kind"] in ("unknown", "run"):
            k = profile.failure_kind(e["phase"], f["status"])
            f["kind"] = k if k != "unknown" else f["kind"]
        if e and f["kind"] == "unknown" and e["class"] in ("timeout", "build", "diff", "run", "nml", "perf"):
            f["kind"] = e["class"]

    if want:
        with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
            list(ex.map(read_log, want))
        if not got_output[0]:
            notes.append("No test output could be read from CDash, so causes rest on the failure phase and code changes only.")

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
    # source revisions, only for the builds that need a commit range
    need = [x for bi, b in enumerate(builds) if b["status"] == "matched" and new_by_build.get(bi)
            for x in (cur[b["key"]], old[b["key"]])]
    if need:
        with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
            list(ex.map(cdash.build_info, need))
        for bi, b in enumerate(builds):
            if b["status"] == "matched" and new_by_build.get(bi):
                b["cur"]["revision"], b["ref"]["revision"] = cur[b["key"]]["revision"], old[b["key"]]["revision"]

    def window(b):
        t0, t1 = old[b["key"]].get("start"), cur[b["key"]].get("start")
        if t0 and t1 and t1 > t0:
            iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
            return iso(t0), iso(t1), "between the start times of the two builds"
        return (f"{ref.isoformat()}T00:00:00Z", f"{(date + dt.timedelta(days=1)).isoformat()}T00:00:00Z",
                f"dated {ref} through {date}")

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
            commits = None
            if base and head:
                try:
                    commits, status, total = gh.commits_between(base, head)
                    r.update(n_commits=total, url=f"{gh.web}/compare/{base}...{head}")
                    if status in ("behind", "diverged"):
                        r["note"] = (f"History is '{status}' between the two builds (branch reset or rebuilt?); "
                                     "showing commits only reachable from today's revision.")
                except urllib.error.HTTPError as e:
                    r["note"] = (f"GitHub returned {e.code} for the recorded revisions (a local test merge that was "
                                 "never pushed?). ")
            if commits is None:
                since, until, how = window(b)
                commits = gh.commits_in_window(b["branch"], since, until)
                r.update(method="time-window", n_commits=len(commits), url=f"{gh.web}/commits/{b['branch']}",
                         note=r["note"] + f"The range is every commit on '{b['branch']}' {how} "
                                          "(branch taken from the build name).")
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
    for f, info in zip(failures, infos):
        if f["category"] != "new":
            continue
        r = ranges.get(builds[f["build"]]["range"] or "")
        if r is None:
            continue
        ranked = []
        for cid in r["changes"]:
            sc, why, declared = profile.score(changes[cid], info, f["kind"])
            if sc > 0:
                ranked.append({"id": cid, "score": sc, "confidence": profile.confidence(sc), "why": why,
                               "declared": declared})
        ranked.sort(key=lambda x: -x["score"])
        f["suspects"] = ranked[: opts.top]
        if r["method"] == "same-revision":
            f["hint"] = profile.hints.get("no_change", "")
        elif not ranked or ranked[0]["score"] < profile.w["medium"]:
            f["hint"] = profile.hints.get("no_suspect", "")
        else:
            f["hint"] = profile.hints.get(f["kind"], profile.hints.get("unknown", ""))

    for ch in changes.values():  # slim down for output
        files, fs = ch.pop("files"), ch.pop("fsum")
        ch["n_files"] = len(files)
        ch["areas"] = sorted(fs["comp_n"], key=lambda c: -fs["comp_n"][c])[:6] + sorted(fs["shared"]) + (
            ["machine files"] if fs["machine_files"] else [])
        ch["sample_files"] = files[:12]

    counts = Counter(f["category"] for f in failures)
    res = {
        "meta": {
            "project": profile.name, "date": date.isoformat(), "ref": ref.isoformat(), "repo": profile.repo,
            "cdash_url": profile.cdash_url, "cdash_project": profile.cdash_project, "profile": profile.source,
            "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "version": __version__,
            "notes": sorted(set(notes)), "api_calls": http.calls,
            "counts": {k: counts.get(k, 0) for k in ("new", "persist", "fixed", "noref")},
            "builds": {"today": len(cur), "ref": len(old),
                       "missing_today": sum(b["status"] == "missing-today" for b in builds)},
        },
        "builds": builds, "ranges": ranges, "changes": changes, "failures": failures, "rollup": [],
    }
    analyze_causes(res, profile)
    return res


CAUSE_LABELS = {
    "code": "Code change",
    "expected": "Expected change (declared by its author)",
    "machine": "Machine or environment",
    "input": "Missing input data",
    "intermittent": "Intermittent",
    "preexisting": "Failing before the comparison window",
    "noref": "No reference build",
    "unknown": "Unexplained",
}


def analyze_causes(res: dict, profile: Profile) -> None:
    """Give every current failure one most-likely cause, and group failures that share it.

    Evidence, strongest first: a system error in the test output; no code change
    between the two builds; a merged change that declares the failure; a merged
    change that touches what the test exercises; a whole build failing at once on
    one site only; a recent pass/fail history.  Safe to call again after
    apply_state() has added history.
    """
    builds, ch, fails, hints = res["builds"], res["changes"], res["failures"], profile.hints
    medium, ref = profile.w["medium"], res["meta"]["ref"]
    input_labels = [x.lower() for x in profile.d["input_labels"]]
    new_by_build = Counter(f["build"] for f in fails if f["category"] == "new")
    sites_new = defaultdict(set)
    for f in fails:
        if f["category"] == "new":
            sites_new[f["norm"]].add(f["site"])

    sys_err = Counter(f["build"] for f in fails
                      if f["category"] == "new" and (f.get("error") or {}).get("class") in ("machine", "memory"))
    incident = {bi for bi, n in sys_err.items() if n >= max(2, 0.3 * new_by_build[bi])}

    def sitewide(bi):
        c = builds[bi]["cur"]
        total = c["fail"] + c["pass"] + c["notrun"]
        return new_by_build[bi] >= 5 and total > 0 and new_by_build[bi] / total >= 0.5

    def label_of(tied):
        c = ch[tied[0]["id"]]
        if len(tied) == 1:
            return f"{c['id']} {c['author']}: {c['title'][:70]}"
        ids = sorted(f"{ch[x['id']]['id']} {ch[x['id']]['author']}" for x in tied)
        return "one of " + ", ".join(ids[:5]) + (f" and {len(ids) - 5} more" if len(ids) > 5 else "")

    def who(cid):
        c = ch[cid]
        return f"{c['id']} by {c['author']}" + (f" ({c['branch']})" if c["branch"] else "")

    for f in fails:
        if f["category"] == "fixed":
            f["cause"] = None
            continue
        err = f.get("error") or {}
        quote = f" Test output: \"{err['line']}\"" if err.get("line") else ""
        top = f["suspects"][0] if f["suspects"] and f["suspects"][0]["score"] >= medium else None
        ctype, group, why, action = "unknown", f"{f['site']}: {err.get('line') or f['kind']}", "", hints.get("cause_unknown", "")
        if f["category"] == "noref":
            ctype, group = "noref", f"{f['site']} / {f['buildname']}"
            why = f"This build did not report on {ref}, so there is nothing to compare with."
        elif f["category"] == "persist":
            ctype, onset, since = "preexisting", f.get("onset_suspects") or [], f.get("since")
            if onset:
                o = onset[0]
                group = f"{o['id']} {o['author']}: {o['title'][:70]}"
                why = f"Failing since {since}. The top suspect on that day was {o['id']} by {o['author']}."
            else:
                group = f"{f['site']} / {f['buildname']}"
                why = f"Already failing on {since or ref}" + ("." if f.get("since_exact") else " or earlier; the day it started is not known.")
        else:
            b = builds[f["build"]]
            r = res["ranges"].get(b["range"] or "")
            nsites = len(sites_new[f["norm"]])
            also = f" The same test newly fails on {nsites} sites, which points at code." if nsites > 1 else ""
            # suspects that the evidence cannot tell apart from the top one
            tied = [x for x in f["suspects"] if top and x["score"] >= max(medium, top["score"] - 1.0)
                    and bool(x.get("declared")) == bool(top.get("declared"))]
            rivals = (f" The evidence does not separate it from {len(tied) - 1} other change(s) in the range: "
                      + ", ".join(who(x["id"]) for x in tied[1:4]) + ".") if len(tied) > 1 else ""
            touches_machine = bool(top) and any("machine" in w for w in top["why"])
            alone = sitewide(f["build"]) and nsites == 1
            n, c = new_by_build[f["build"]], b["cur"]
            together = (f"{n} of {c['fail'] + c['pass'] + c['notrun']} tests in this build started failing together, "
                        "and none of them newly fails on another site.")
            lines_by = {err.get("class"): err.get("line"), **(err.get("others") or {})}
            if "input" in lines_by:
                ctype, group = "input", f["site"]
                why = "The test output shows that a required input file is missing on this machine."
                if "machine" in lines_by:
                    why += f" Fetching it failed with a system error: \"{lines_by['machine']}\"."
                adders = [cid for cid in (r["changes"] if r else [])
                          if any(any(x in l.lower() for x in input_labels) for l in ch[cid]["labels"])]
                if adders:
                    why += " In the range, " + ", ".join(who(c) for c in adders[:3]) + " is labelled as changing input data."
                quote = f" Test output: \"{lines_by['input']}\""
            elif err.get("class") in ("machine", "memory"):
                ctype, group, why = "machine", f["site"], "The test output shows a system error."
            elif r and r["method"] == "same-revision":
                ctype, group = "machine", f["site"]
                why = "Both days ran the same source revision, so no merge can be responsible."
            elif f["build"] in incident and not (top and top.get("declared")):
                ctype, group = "machine", f["site"]
                why = (f"{sys_err[f['build']]} of the {n} new failures in this build show system errors in their output, "
                       "so the build as a whole was probably hit by a machine problem.")
            elif top and top.get("declared") and not alone:
                ctype, group = "expected", label_of(tied)
                why = f"{who(top['id'])} merged in the range: {'; '.join(top['why'])}.{also}{rivals}"
            elif top and (not alone or touches_machine or top["confidence"] == "high"):
                ctype, group = "code", label_of(tied)
                why = f"{who(top['id'])} merged in the range: {'; '.join(top['why'])}.{also}{rivals}"
            elif alone:
                ctype, group, why = "machine", f["site"], together
                if top:
                    why += f" Weaker code suspect: {who(top['id'])}."
            elif f.get("flaky"):
                ctype, group = "intermittent", f["norm"]
                why = f"It was last fixed on {f['flaky']} and fails again with no change that explains it."
            elif err.get("class") == "timeout":
                ctype, group = "machine", f["site"]
                why = "It hit a time limit and no merged change explains a slowdown."
            else:
                why = ("No merged change in the range touches what this test exercises." if r
                       else "The commit range for this build could not be determined.")
        why += quote
        if ctype in ("code",):
            action = f["hint"] or hints.get(f["kind"], hints.get("unknown", ""))
        elif ctype != "unknown":
            action = hints.get(f"cause_{ctype}", "")
        f["cause"] = {"type": ctype, "label": CAUSE_LABELS[ctype], "group": group, "why": why, "action": action}

    groups = {}
    for i, f in enumerate(fails):
        c = f.get("cause")
        if not c:
            continue
        g = groups.setdefault((c["type"], c["group"]), {
            "type": c["type"], "label": c["label"], "group": c["group"], "why": c["why"], "action": c["action"],
            "members": [], "sites": set(), "new": 0})
        g["members"].append(i)
        g["sites"].add(f["site"])
        g["new"] += f["category"] == "new"
    # Suspect roll-up: only failures whose cause is a code change count against a change.
    roll = defaultdict(lambda: {"top": 0, "any": 0, "score": 0.0, "sites": set(), "tests": set()})
    for f in fails:
        if f["category"] != "new" or f["cause"]["type"] not in ("code", "expected"):
            continue
        for i, sus in enumerate(f["suspects"]):
            if sus["score"] < medium:
                continue
            e = roll[sus["id"]]
            e["any"] += 1
            e["score"] += sus["score"]
            e["sites"].add(f["site"])
            e["tests"].add(f["test"])
            e["top"] += i == 0
    res["rollup"] = sorted(
        ({"id": k, "top": v["top"], "any": v["any"], "score": round(v["score"], 1), "sites": sorted(v["sites"]),
          "n_tests": len(v["tests"])} for k, v in roll.items()),
        key=lambda x: (-x["top"], -x["score"]),
    )
    order = list(CAUSE_LABELS)
    res["causes"] = sorted(
        ({**g, "sites": sorted(g["sites"]), "n": len(g["members"])} for g in groups.values()),
        key=lambda g: (-g["new"], order.index(g["type"]), -g["n"]),
    )
    res["meta"]["cause_counts"] = dict(Counter(f["cause"]["type"] for f in fails if f.get("cause")))


CAUSE_LABELS = {
    "code": "Code change",
    "expected": "Expected change (declared by its author)",
    "machine": "Machine or environment",
    "input": "Missing input data",
    "intermittent": "Intermittent",
    "preexisting": "Failing before the comparison window",
    "noref": "No reference build",
    "unknown": "Unexplained",
}


def analyze_causes(res: dict, profile: Profile) -> None:
    """Give every current failure one most-likely cause, and group failures that share it.

    Evidence, strongest first: a system error in the test output; no code change
    between the two builds; a merged change that declares the failure; a merged
    change that touches what the test exercises; a whole build failing at once on
    one site only; a recent pass/fail history.  Safe to call again after
    apply_state() has added history.
    """
    builds, ch, fails, hints = res["builds"], res["changes"], res["failures"], profile.hints
    medium, ref = profile.w["medium"], res["meta"]["ref"]
    input_labels = [x.lower() for x in profile.d["input_labels"]]
    new_by_build = Counter(f["build"] for f in fails if f["category"] == "new")
    sites_new = defaultdict(set)
    for f in fails:
        if f["category"] == "new":
            sites_new[f["norm"]].add(f["site"])

    sys_err = Counter(f["build"] for f in fails
                      if f["category"] == "new" and (f.get("error") or {}).get("class") in ("machine", "memory"))
    incident = {bi for bi, n in sys_err.items() if n >= max(2, 0.3 * new_by_build[bi])}

    def sitewide(bi):
        c = builds[bi]["cur"]
        total = c["fail"] + c["pass"] + c["notrun"]
        return new_by_build[bi] >= 5 and total > 0 and new_by_build[bi] / total >= 0.5

    def label_of(tied):
        c = ch[tied[0]["id"]]
        if len(tied) == 1:
            return f"{c['id']} {c['author']}: {c['title'][:70]}"
        ids = sorted(f"{ch[x['id']]['id']} {ch[x['id']]['author']}" for x in tied)
        return "one of " + ", ".join(ids[:5]) + (f" and {len(ids) - 5} more" if len(ids) > 5 else "")

    def who(cid):
        c = ch[cid]
        return f"{c['id']} by {c['author']}" + (f" ({c['branch']})" if c["branch"] else "")

    for f in fails:
        if f["category"] == "fixed":
            f["cause"] = None
            continue
        err = f.get("error") or {}
        quote = f" Test output: \"{err['line']}\"" if err.get("line") else ""
        top = f["suspects"][0] if f["suspects"] and f["suspects"][0]["score"] >= medium else None
        ctype, group, why, action = "unknown", f"{f['site']}: {err.get('line') or f['kind']}", "", hints.get("cause_unknown", "")
        if f["category"] == "noref":
            ctype, group = "noref", f"{f['site']} / {f['buildname']}"
            why = f"This build did not report on {ref}, so there is nothing to compare with."
        elif f["category"] == "persist":
            ctype, onset, since = "preexisting", f.get("onset_suspects") or [], f.get("since")
            if onset:
                o = onset[0]
                group = f"{o['id']} {o['author']}: {o['title'][:70]}"
                why = f"Failing since {since}. The top suspect on that day was {o['id']} by {o['author']}."
            else:
                group = f"{f['site']} / {f['buildname']}"
                why = f"Already failing on {since or ref}" + ("." if f.get("since_exact") else " or earlier; the day it started is not known.")
        else:
            b = builds[f["build"]]
            r = res["ranges"].get(b["range"] or "")
            nsites = len(sites_new[f["norm"]])
            also = f" The same test newly fails on {nsites} sites, which points at code." if nsites > 1 else ""
            # suspects that the evidence cannot tell apart from the top one
            tied = [x for x in f["suspects"] if top and x["score"] >= max(medium, top["score"] - 1.0)
                    and bool(x.get("declared")) == bool(top.get("declared"))]
            rivals = (f" The evidence does not separate it from {len(tied) - 1} other change(s) in the range: "
                      + ", ".join(who(x["id"]) for x in tied[1:4]) + ".") if len(tied) > 1 else ""
            touches_machine = bool(top) and any("machine" in w for w in top["why"])
            alone = sitewide(f["build"]) and nsites == 1
            n, c = new_by_build[f["build"]], b["cur"]
            together = (f"{n} of {c['fail'] + c['pass'] + c['notrun']} tests in this build started failing together, "
                        "and none of them newly fails on another site.")
            lines_by = {err.get("class"): err.get("line"), **(err.get("others") or {})}
            if "input" in lines_by:
                ctype, group = "input", f["site"]
                why = "The test output shows that a required input file is missing on this machine."
                if "machine" in lines_by:
                    why += f" Fetching it failed with a system error: \"{lines_by['machine']}\"."
                adders = [cid for cid in (r["changes"] if r else [])
                          if any(any(x in l.lower() for x in input_labels) for l in ch[cid]["labels"])]
                if adders:
                    why += " In the range, " + ", ".join(who(c) for c in adders[:3]) + " is labelled as changing input data."
                quote = f" Test output: \"{lines_by['input']}\""
            elif err.get("class") in ("machine", "memory"):
                ctype, group, why = "machine", f["site"], "The test output shows a system error."
            elif r and r["method"] == "same-revision":
                ctype, group = "machine", f["site"]
                why = "Both days ran the same source revision, so no merge can be responsible."
            elif f["build"] in incident and not (top and top.get("declared")):
                ctype, group = "machine", f["site"]
                why = (f"{sys_err[f['build']]} of the {n} new failures in this build show system errors in their output, "
                       "so the build as a whole was probably hit by a machine problem.")
            elif top and top.get("declared") and not alone:
                ctype, group = "expected", label_of(tied)
                why = f"{who(top['id'])} merged in the range: {'; '.join(top['why'])}.{also}{rivals}"
            elif top and (not alone or touches_machine or top["confidence"] == "high"):
                ctype, group = "code", label_of(tied)
                why = f"{who(top['id'])} merged in the range: {'; '.join(top['why'])}.{also}{rivals}"
            elif alone:
                ctype, group, why = "machine", f["site"], together
                if top:
                    why += f" Weaker code suspect: {who(top['id'])}."
            elif f.get("flaky"):
                ctype, group = "intermittent", f["norm"]
                why = f"It was last fixed on {f['flaky']} and fails again with no change that explains it."
            elif err.get("class") == "timeout":
                ctype, group = "machine", f["site"]
                why = "It hit a time limit and no merged change explains a slowdown."
            else:
                why = ("No merged change in the range touches what this test exercises." if r
                       else "The commit range for this build could not be determined.")
        why += quote
        if ctype in ("code",):
            action = f["hint"] or hints.get(f["kind"], hints.get("unknown", ""))
        elif ctype != "unknown":
            action = hints.get(f"cause_{ctype}", "")
        f["cause"] = {"type": ctype, "label": CAUSE_LABELS[ctype], "group": group, "why": why, "action": action}

    groups = {}
    for i, f in enumerate(fails):
        c = f.get("cause")
        if not c:
            continue
        g = groups.setdefault((c["type"], c["group"]), {
            "type": c["type"], "label": c["label"], "group": c["group"], "why": c["why"], "action": c["action"],
            "members": [], "sites": set(), "new": 0})
        g["members"].append(i)
        g["sites"].add(f["site"])
        g["new"] += f["category"] == "new"
    # Suspect roll-up: only failures whose cause is a code change count against a change.
    roll = defaultdict(lambda: {"top": 0, "any": 0, "score": 0.0, "sites": set(), "tests": set()})
    for f in fails:
        if f["category"] != "new" or f["cause"]["type"] not in ("code", "expected"):
            continue
        for i, sus in enumerate(f["suspects"]):
            if sus["score"] < medium:
                continue
            e = roll[sus["id"]]
            e["any"] += 1
            e["score"] += sus["score"]
            e["sites"].add(f["site"])
            e["tests"].add(f["test"])
            e["top"] += i == 0
    res["rollup"] = sorted(
        ({"id": k, "top": v["top"], "any": v["any"], "score": round(v["score"], 1), "sites": sorted(v["sites"]),
          "n_tests": len(v["tests"])} for k, v in roll.items()),
        key=lambda x: (-x["top"], -x["score"]),
    )
    order = list(CAUSE_LABELS)
    res["causes"] = sorted(
        ({**g, "sites": sorted(g["sites"]), "n": len(g["members"])} for g in groups.values()),
        key=lambda g: (-g["new"], order.index(g["type"]), -g["n"]),
    )
    res["meta"]["cause_counts"] = dict(Counter(f["cause"]["type"] for f in fails if f.get("cause")))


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


def apply_state(res: dict, path: Path, profile: Profile | None = None) -> None:
    """Carry history across daily runs: when each failure started, the suspects found on
    that day, and which tests were fixed recently (to recognise intermittent ones)."""
    state = json.loads(path.read_text()) if path.exists() else {"date": "", "tests": {}, "fixed": {}}
    date, ref, tests, new_tests = res["meta"]["date"], res["meta"]["ref"], state.get("tests", {}), {}
    fixed = dict(state.get("fixed", {}))
    day = dt.date.fromisoformat(date)
    for f in res["failures"]:
        key = f"{res['builds'][f['build']]['key']} | {f['test']}"
        if f["category"] == "fixed":
            fixed[key] = date
            continue
        old = tests.get(key)
        if f["category"] == "new":
            since, exact = date, True
            onset = [{"id": s["id"], "score": s["score"], "author": res["changes"][s["id"]]["author"],
                      "url": res["changes"][s["id"]]["url"], "title": res["changes"][s["id"]]["title"]}
                     for s in f["suspects"][:3]]
            last_fix = fixed.get(key)
            if last_fix and last_fix < date and (day - dt.date.fromisoformat(last_fix)).days <= 14:
                f["flaky"] = last_fix
        elif old and old["last_seen"] >= ref:  # an unbroken failing streak we have been watching
            since, exact, onset = old["first_seen"], old.get("exact", False), old.get("onset", [])
        else:  # already failing when tracking started
            since, exact, onset = ref, False, []
        f["since"], f["since_exact"] = since, exact
        if f["category"] != "new" and onset:
            f["onset_suspects"] = onset
        new_tests[key] = {"first_seen": since, "exact": exact, "last_seen": date, "onset": onset}
    fixed = {k: v for k, v in fixed.items() if (day - dt.date.fromisoformat(v)).days <= 30}
    if date >= state.get("date", ""):  # never let a back-dated run overwrite newer state
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"date": date, "tests": new_tests, "fixed": fixed}, indent=1, sort_keys=True))
    if profile is not None:
        analyze_causes(res, profile)
