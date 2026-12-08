"""The state of the dashboard itself, beside the individual failures.

  * a matrix of (test, build) pairs: persisting / new / resolved by BUILD, FAIL, DIFF;
  * stale builds: reported earlier in the window but not on the report day;
  * tests that did not complete, per build, against the reference day;
  * new baseline DIFFs on builds whose onset range has no merged change at all
    (nothing merged, so a flaky test or a machine that reported late);
  * how DIFFs that are gone went away: the baselines were blessed, a revert was
    merged, or neither (flaky, or fixed by a later change);
  * for every failure, its streak of consecutive failing reports and how often
    it failed in the last seven.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import baseline

CATS = {"build": "BUILD", "diff": "DIFF", "nml": "DIFF"}


def streak_of(tl: str) -> dict:
    """Consecutive failing reports up to the report day, and failures among the last seven reports."""
    rep = tl.replace(".", "")
    run = len(rep) - len(rep.rstrip("FN")) if rep.endswith("F") else 0
    fails = rep[-run:].count("F") if run else 0
    last7 = rep[-7:]
    return {"streak": fails, "open": bool(run) and run == len(rep), "seen": last7.count("F"), "of": len(last7)}


def build_health(res_builds, failures, ranges, days, by_ident, ident_of, cur, old, cdash, changes, opts) -> dict:
    date = days[-1]
    matrix = {c: {"persist": 0, "new": 0, "fixed": 0, "noref": 0} for c in ("BUILD", "FAIL", "DIFF")}
    for f in failures:
        kind = f["kind"] if f["category"] != "fixed" else f.get("kind0", f["kind"])
        matrix[CATS.get(kind, "FAIL")][f["category"]] += 1
        if f["category"] != "fixed":
            f.update(streak_of(f["timeline"]))

    # Bless status of every current baseline DIFF, from the bless date CIME prints (no ticket system needed):
    #   blessed      baselines regenerated after this build started: it should pass on its next run
    #   still-diffs  regenerated since the difference appeared, and builds started after that still differ
    #   not-blessed  not regenerated since the difference appeared (overdue after two working days)
    bless = Counter()
    for f in failures:
        bl = f.get("baseline") or {}
        if f["category"] == "fixed" or f["kind"] not in ("diff", "nml"):
            continue
        b = cur.get(res_builds[f["build"]]["key"]) or {}
        be, o = baseline.bless_epoch(bl), f.get("onset") or {}
        age = (date - dt.date.fromisoformat(o["day"])).days if o.get("day") else None
        # nobody blesses at the weekend: count working days since the difference appeared
        work = sum((dt.date.fromisoformat(o["day"]) + dt.timedelta(days=i)).weekday() < 5 for i in range(1, (age or 0) + 1))
        if be and b.get("start") and be > b["start"]:
            state = "blessed"
        elif o.get("from_bless") or (be and o.get("known") and not o.get("from_bless") and bl["bless_date"] > o["day"]):
            state = "still-diffs"
        elif not bl.get("bless_date") and not bl:
            state = "unknown"
        else:
            state = "overdue" if work >= 2 or not o.get("known") else "not-blessed"
        f["bless_state"] = {"state": state, "date": bl.get("bless_date", ""), "age": age}
        bless[state] += 1

    # Stale builds: listed today with an older submission (carried forward), or seen earlier in the window
    # and not listed at all today.
    today = {ident_of(b) for b in cur.values()}
    last_seen = {}
    for d in days[:-1]:
        for idn, b in by_ident[d].items():
            last_seen[idn] = (d.isoformat(), b)
    stale = [{"site": b["site"], "buildname": b["buildname"], "last": b["ran_on"], "url": b.get("url", ""),
              "days": b["stale_days"], "fail": b["fail"], "notrun": b["notrun"], "listed": True}
             for b in cur.values() if b.get("stale_days")]
    stale += [{"site": b["site"], "buildname": b["buildname"], "last": day, "url": b.get("url", ""),
               "days": (date - dt.date.fromisoformat(day)).days, "fail": b["fail"], "notrun": b["notrun"], "listed": False}
              for idn, (day, b) in last_seen.items() if idn not in today]
    stale.sort(key=lambda x: (-x["fail"], x["days"], x["site"]))
    partial = [{"site": b["site"], "buildname": b["buildname"], "url": b.get("url", ""),
                "total": b["pass"] + b["fail"] + b["notrun"]} for b in cur.values() if b.get("partial")]

    not_completed = []
    for key, b in cur.items():
        prev = (old.get(key) or {}).get("notrun")
        if b.get("notrun") and not b.get("stale_days"):
            not_completed.append({"site": b["site"], "buildname": b["buildname"], "n": b["notrun"],
                                  "prev": prev, "url": b.get("url", "")})
    not_completed.sort(key=lambda x: -x["n"])

    # new DIFFs although nothing merged between the last passing build and this one
    no_merge = Counter()
    for f in failures:
        r = ranges.get(f.get("range") or "")
        if f["category"] == "new" and f["kind"] == "diff" and r and not r.get("approximate") \
                and r.get("method") != "same-revision" and not r.get("changes") and not r.get("n_commits"):
            no_merge[(f["site"], f["buildname"])] += 1
        elif f["category"] == "new" and f["kind"] == "diff" and r and r.get("method") == "same-revision":
            no_merge[(f["site"], f["buildname"])] += 1
    suspicious = [{"site": s, "buildname": b, "n": n} for (s, b), n in no_merge.most_common()]

    # DIFFs that are gone: blessed, reverted, or neither
    gone = [f for f in failures if f["category"] == "fixed" and f.get("kind0", f["kind"]) in ("diff", "nml")]
    limit = max(0, getattr(opts, "max_resolved_checks", 60))

    def resolve(f):
        b = cur.get(res_builds[f["build"]]["key"])
        if not b:
            return
        tid = cdash.test_id(b["id"], f["test"])
        bl = baseline.parse(cdash.test_output(tid)) if tid else {}
        ob = old.get(res_builds[f["build"]]["key"])
        ref_day = ob["day"].isoformat() if ob else days[0].isoformat()
        if bl.get("bless_date") and bl["bless_date"] >= ref_day:
            f["resolution"] = {"how": "blessed", "date": bl["bless_date"], "sha": bl.get("bless_sha", "")}
        else:
            f["resolution"] = {"how": "unexplained"}

    if gone[:limit]:
        with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
            list(ex.map(resolve, gone[:limit]))
    reverts = [c for c in changes.values() if str(c.get("title", "")).startswith("Revert")]
    for f in gone[:limit]:
        if (f.get("resolution") or {}).get("how") == "unexplained" and reverts:
            f["resolution"] = {"how": "reverted", "ids": [c["id"] for c in reverts[:3]]}
    how = Counter((f.get("resolution") or {}).get("how", "not checked") for f in gone)
    unexplained = Counter((f["site"], f["buildname"]) for f in gone if (f.get("resolution") or {}).get("how") == "unexplained")
    return {
        "matrix": matrix, "stale": stale[:60], "partial": partial,
        "carried_failures": sum(1 for f in failures if f.get("stale_days") and f["category"] != "fixed"), "not_completed": not_completed[:40], "no_merge_diffs": suspicious,
        "resolved_diffs": dict(how), "bless": dict(bless),
        "unexplained": [{"site": s, "buildname": b, "n": n,
                         "tests": sorted(f["test"] for f in gone if (f["site"], f["buildname"]) == (s, b)
                                         and (f.get("resolution") or {}).get("how") == "unexplained")[:6]}
                        for (s, b), n in unexplained.most_common(10)],
        "weekday": date.strftime("%A"),
    }
