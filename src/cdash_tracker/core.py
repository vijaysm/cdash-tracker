"""Diff failures between two CDash testing days and rank suspect changes."""
from __future__ import annotations

import datetime as dt
import os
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
from . import attribution, baseline, ctest, digest
import json
import threading
from .gitlocal import LocalGit
from .profile import Profile

BUILD_FIELDS = ("id", "url", "fail", "notrun", "pass", "revision", "builddate", "start", "stale_days", "ran_on",
                "partial", "group")
DAY = 86400


def resolve_date(s: str, today: dt.date, anchor: dt.date | None = None) -> dt.date:
    s = s.strip().lower()
    if s == "today":
        return today
    if s == "yesterday":
        return today - dt.timedelta(days=1)
    if re.fullmatch(r"-\d+", s):
        return (anchor or today) - dt.timedelta(days=int(s[1:]))
    return dt.date.fromisoformat(s)


def collect_day(cdash: CDash, date: dt.date, today: dt.date, opts, only_keys=None, profile=None) -> dict:
    """-> {key: build with 'tests' and 'notrun_tests'} for one testing day (latest build per key).

    `only_keys` limits the slow per-build fallback (used when the day query
    misses tests) to the builds that matter for history days.
    """
    cache = date < today - dt.timedelta(days=1) and not opts.no_cache  # old days no longer change
    keep = {}
    t0 = cdash.day_start(date.isoformat(), cache)
    for b in cdash.builds(date.isoformat(), cache):
        if opts.group and not re.search(opts.group, b["group"], re.I):
            continue
        if opts.site and not re.search(opts.site, b["site"], re.I):
            continue
        if opts.build and not re.search(opts.build, b["buildname"], re.I):
            continue
        ok, b["test_rx"] = profile.in_scope(b["group"], b["buildname"]) if profile else (True, None)
        if not ok:
            continue
        if getattr(opts, "test", None):  # a test-name filter from the command line narrows every build
            b["test_rx"] = re.compile(opts.test if not b["test_rx"] else f"(?={b['test_rx'].pattern})(?=.*(?:{opts.test}))")
        # One build per site and build name per day.  A dashboard lists a build under several groups, and
        # "Latest" groups list a build's last submission however old it is: such a build did not run today.
        key = f"{b['site']} | {b['buildname']}"
        b["key"], b["day"] = key, date
        fresh = not (t0 and b.get("start")) or t0 <= b["start"] < t0 + DAY
        b["stale_days"] = 0 if fresh else max(1, -((b["start"] - t0) // DAY)) if b["start"] < t0 else 0
        b["ran_on"] = (date - dt.timedelta(days=b["stale_days"])).isoformat()
        o = keep.get(key)
        # prefer a build that ran today, then the one with more tests, then a named group, then the later one
        rank = (b["stale_days"] == 0, b["pass"] + b["fail"] + b["notrun"], not re.search("experimental", b["group"], re.I),
                b["id"])
        if o is None or rank > o["_rank"]:
            b["_rank"] = rank
            keep[key] = b

    day = cdash.day_failures(date.isoformat(), opts.include_notrun, cache)
    nl = cdash.day_namelists(date.isoformat(), cache) if getattr(opts, "namelists", True) else {}

    def fill(b):
        b["nl_tests"] = nl.get(b["id"], {})
        got = (day or {}).get(b["id"], {})
        rx = b.get("test_rx")
        if rx:  # only part of this build is in scope: its totals no longer say how many tests to expect
            got = {n: t for n, t in got.items() if rx.search(n)}
            b["nl_tests"] = {n: t for n, t in b["nl_tests"].items() if rx.search(n)}
        notrun = {n for n, t in got.items() if re.sub(r"[\s_]", "", str(t["status"]).lower()) == "notrun"}
        tests = {n: t for n, t in got.items() if n not in notrun or opts.include_notrun}
        want = b["fail"] + (b["notrun"] if opts.include_notrun else 0)
        if want and len(tests) < want and not rx and (only_keys is None or b["key"] in only_keys):
            tests = cdash.build_failures(b, opts.include_notrun, cache) or tests
        b["tests"], b["notrun_tests"] = tests, notrun
        # Nothing can be said of a test that is not listed as failed when the failures could not be read at
        # all, or when the build has no passing test (it never got to run them).
        b["blind"] = (day is None and not tests and bool(want)) or (b["pass"] == 0 and not rx)
        return b

    with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
        list(ex.map(fill, keep.values()))
    return keep


def _streaks(tl: str, kinds: list):
    """Failing streaks in a timeline (oldest -> today; F fail, P pass, N not run, . no report).

    -> list of {start, end, good, kind}: start/end are indices of the first and last
    failing report, good is the index of the last passing report before it (None when
    the streak runs back to the start of the window), kind is the failure kind at start.
    """
    out, cur, last_p = [], None, None
    for i, c in enumerate(tl):
        if c == "F":
            if cur is None:
                cur = {"start": i, "end": i, "good": last_p, "kind": kinds[i], "n": 1}
            else:
                cur["end"], cur["n"] = i, cur["n"] + 1
        elif c == "P":
            if cur is not None:
                out.append(cur)
                cur = None
            last_p = i
    if cur is not None:
        out.append(cur)
    return out


DIGEST_CLASS = {  # digest class -> error class used by the cause rules
    "time-limit": "timeout", "compiler-killed": "resource", "out-of-memory": "memory", "node-failure": "machine",
    "missing-input": "input", "missing-dependency": "dependency", "link-error": "build", "build-config": "build", "compile-error": "build",
    "segfault": "run", "floating-point": "run", "assertion": "run", "model-abort": "run", "baseline-diff": "diff",
    "statistical-diff": "diff", "no-baseline": "diff",
    "disk-full": "machine", "filesystem": "machine", "module-error": "machine", "mpi-network": "machine",
    "post-run-kill": "timeout", "compare-fail": "run", "memory-leak": "perf", "silent-failure": "run", "python-error": "run",
    "test-config": "build",  # a test that cannot be set up (e.g. a removed testmod) fails before it builds
    "process-killed": "memory",  # signal 9 from the launcher: usually the node's out-of-memory killer
}


def digest_logs(cdash, profile, failures, builds, opts, notes, info_of) -> None:
    """Read the log archive uploaded with each failing build and attach a digest to each failed test.

    The archive is streamed once and never stored; only the failed tests' logs are
    read, and the digests are cached by the archive's checksum, so a build is
    downloaded at most once.  Builds with the most failures that started inside
    the history window go first, within --digest-builds and --digest-mb.
    """
    rx = re.compile(profile.d["log_archive_pattern"])
    cache_dir = Path(opts.cache_dir).expanduser() / "digests"
    cache_dir.mkdir(parents=True, exist_ok=True)
    want, prio = defaultdict(set), Counter()
    for f in failures:
        b = builds[f["build"]]["cur"]
        if f["category"] == "fixed" or not b:
            continue
        want[b["id"]].add(f["test"])
        prio[b["id"]] += 3 if (f["onset"] or {}).get("known") else 1
    order = [bid for bid, _ in prio.most_common()][: max(0, opts.digest_builds)]
    budget, lock, stats = [opts.digest_mb * 1e6], threading.Lock(), Counter()

    def one(bid):
        try:
            arch = next((x for x in cdash.build_files(bid) if rx.search(x.get("name", ""))), None)
            if not arch:
                stats["no archive"] += 1
                return bid, None
            cp = cache_dir / f"v{digest.DIGEST_VERSION}-{arch.get('sha1sum') or bid}.json"
            if cp.exists() and not opts.no_cache:
                cached = json.loads(cp.read_text())
                if want[bid] <= set(cached):
                    stats["cached"] += 1
                    return bid, cached
            size = int(arch.get("size") or 0)
            with lock:
                if size > opts.digest_file_mb * 1e6 or size > budget[0]:
                    stats["skipped (size)"] += 1
                    return bid, None
                budget[0] -= size
            resp = cdash.open_file(bid, arch["id"])
            try:
                d = digest.digest_tarball(resp, want[bid])
            finally:
                resp.close()
            if not opts.no_cache:
                cp.write_text(json.dumps(d))
            stats["downloaded"] += 1
            stats["MB"] += round(size / 1e6)
            return bid, d
        except Exception as e:  # noqa: BLE001 - digests are extra evidence
            stats["errors"] += 1
            if opts.verbose:
                print(f"  digest of build {bid} failed: {e}", file=sys.stderr)
            return bid, None

    with ThreadPoolExecutor(max_workers=min(4, opts.jobs)) as ex:
        got = dict(ex.map(one, order))
    print(f"log digests: {dict(stats)}", file=sys.stderr)
    if order and not any(got.values()):
        notes.append("No build log archives could be read, so build and run failures rest on CDash's test output only.")
    model_comp = profile.d["model_components"]
    for f in failures:
        b = builds[f["build"]]["cur"]
        dg = (got.get(b["id"]) or {}).get(f["test"]) if b and f["category"] != "fixed" else None
        if not dg or not dg.get("found"):
            continue
        f["digest"] = digest.render(dg)
        f["digest_class"] = dg["class"]
        cls = DIGEST_CLASS.get(dg["class"])
        info = info_of[id(f)]
        info["log_files"] = set(info.get("log_files", set())) | set(dg.get("sources", []))
        info["diff_comps"] = {model_comp[m] for m in dg.get("diff_models", []) if m in model_comp}
        f["missing"] = sorted(set(f["missing"]) | set(dg.get("missing", [])))
        f["diff_models"] = dg.get("diff_models", [])
        first = next((m for bl in dg["build"] for fl in bl["failures"] for m in fl["messages"] if m), None) or \
            next((" | ".join(e["text"][:2]) for r in dg["run"].values() for e in r["errors"]), None) or \
            next((t for e in (dg.get("status") or {}).get("errors", []) for t in e["text"][:1]), "")
        if cls:
            old = f.get("error") or {}
            others = dict(old.get("others") or {})
            if old.get("class") and old.get("class") != cls:
                others[old["class"]] = old.get("line", "")
            f["error"] = {"class": cls, "line": first, "phase": dg.get("phase", ""), "others": others,
                          "from": "log archive"}
            if cls == "input" and "input" not in others:
                f["error"]["others"]["input"] = first
            if dg.get("phase", "").startswith("MODEL_BUILD") or cls in ("build", "resource", "dependency"):
                f["kind"] = "build"
            elif cls in ("timeout", "diff") or (cls == "run" and f["kind"] in ("unknown", "run")):
                f["kind"] = cls if cls != "diff" or f["kind"] in ("unknown", "diff") else f["kind"]


def run(profile: Profile, opts, http: Http | None = None) -> dict:
    today = opts.today or dt.datetime.now(dt.timezone.utc).date()
    date = resolve_date(opts.date, today)
    ref = resolve_date(opts.ref, today, anchor=date)
    if ref >= date:
        raise SystemExit("--ref must be earlier than --date")
    lookback = max(int(opts.lookback), (date - ref).days)
    days = [date - dt.timedelta(days=k) for k in range(lookback, -1, -1)]
    http = http or Http(None if opts.no_cache else Path(opts.cache_dir).expanduser(), opts.verbose)
    cdash = CDash(http, profile.cdash_url, profile.cdash_project, profile.d["project"].get("revision_note_pattern", ""))
    notes = []

    print(f"CDash {profile.cdash_project}: {date} vs {ref}, history from {days[0]}", file=sys.stderr)
    data = {date: collect_day(cdash, date, today, opts, profile=profile)}
    data[ref] = collect_day(cdash, ref, today, opts, profile=profile)
    focus = {k for k, b in data[date].items() if b["tests"]}
    for d in days:
        if d not in data:
            data[d] = collect_day(cdash, d, today, opts, only_keys=focus, profile=profile)
    # What the dashboard shows on a day (state) is not what ran that day: carried-forward builds are the last
    # known state of their build, and count once in history, on the day they ran.
    cur, old = data[date], data[ref]
    for d in days:
        data[d] = {k: b for k, b in data[d].items() if not b["stale_days"]}
    totals = defaultdict(list)
    for d in days:
        for k, b in data[d].items():
            totals[k].append(b["pass"] + b["fail"] + b["notrun"])
    for d in list(days) + ["cur", "old"]:
        for k, b in (cur if d == "cur" else old if d == "old" else data[d]).items():
            usual = sorted(totals[k])[len(totals[k]) // 2] if len(totals[k]) >= 3 else 0
            # a build with far fewer tests than usual is still submitting, or died part-way
            b["partial"] = bool(usual) and b["pass"] + b["fail"] + b["notrun"] < 0.5 * usual
    n_carried = sum(1 for b in cur.values() if b["stale_days"])
    if n_carried:
        notes.append(f"{n_carried} of the {len(cur)} builds listed for {date} did not run that day: the dashboard carries "
                     "their last submission forward. Their failures are shown as last known state, not as today's.")
    if not cur:
        notes.append(f"No builds found on {date}: nothing submitted yet, or the filters are too narrow.")
    if not old:
        notes.append(f"No builds found on the reference day {ref}, so nothing can be classified as new or fixed.")

    # The same build (site and build name) can appear under different groups on different days;
    # history follows the build, preferring the same group.
    ident = lambda b: f"{b['site']} | {b['buildname']}"  # noqa: E731
    by_ident = {d: {} for d in days}
    for d in days:
        for b in data[d].values():
            o = by_ident[d].get(ident(b))
            if o is None or b["id"] > o["id"]:
                by_ident[d][ident(b)] = b

    def build_on(d, key, idn, state=False):
        """The build that ran on day d; with state=True, on the report day, the last known build instead."""
        if state and d == date:
            return cur.get(key) or cur.get(idn)
        return data[d].get(key) or by_ident[d].get(idn)

    def history(key, idn, name):
        tl, kinds = [], []
        for d in days:
            b = build_on(d, key, idn, state=True) if key else by_ident[d].get(idn)
            if not b:
                tl.append(".")
                kinds.append("")
            elif name in b["tests"]:
                t = b["tests"][name]
                tl.append("F")
                kinds.append(profile.failure_kind(t["details"], t["status"]))
            elif name in b["notrun_tests"]:
                tl.append("N")
                kinds.append("")
            else:  # not among the failures: a pass only if the build ran its tests and reported them all
                tl.append("." if b.get("blind") or b.get("partial") else "P")
                kinds.append("")
        return "".join(tl), kinds

    norm_cache = {}

    def norm_of(name, b):
        k = (name, b["group"], b["buildname"])
        if k not in norm_cache:
            info = profile.parse_test(name, b["group"], b["buildname"], b["site"])
            fl = info["fields"]
            norm_cache[k] = (".".join(x for x in (fl.get("type"), fl.get("grid"), fl.get("compset"), fl.get("mods")) if x)
                             if info["structured"] and fl.get("compset") else name), info
        return norm_cache[k]

    # ---- diff failures build by build (today vs reference), with each test's history
    builds, failures, infos = [], [], []
    for key in sorted(set(cur) | set(old)):
        c, o = cur.get(key), old.get(key)
        b = c or o
        bi = len(builds)
        builds.append({
            "key": key, "group": b["group"], "site": b["site"], "buildname": b["buildname"],
            "branch": profile.branch_for(b["buildname"]),
            "cur": c and {k: c.get(k) for k in BUILD_FIELDS}, "ref": o and {k: o.get(k) for k in BUILD_FIELDS},
            "status": "matched" if c and o else "no-reference" if c else "missing-today", "range": None,
        })
        ct, ot = (c or {}).get("tests", {}), (o or {}).get("tests", {})
        for name in sorted(set(ct) | set(ot)):
            if name in ct:
                cat, t = (("persist" if name in ot else "new") if o else "noref"), ct[name]
            elif c and not (c.get("blind") or c.get("partial") or c["stale_days"]):
                cat, t = "fixed", ot[name]
            else:
                continue  # no complete build today, so the test cannot be called fixed
            norm, info = norm_of(name, b)
            info = {**info, "comps": set(info["comps"])}
            infos.append(info)
            tl, kinds = history(key, ident(b), name)
            kind0 = profile.failure_kind(t["details"], t["status"])
            f = {
                "test": name, "category": cat, "status": t["status"], "details": t["details"], "url": t["url"],
                "kind": kind0, "kind0": kind0, "build": bi, "group": b["group"],
                "site": b["site"], "buildname": b["buildname"], "ident": ident(b), "comps": sorted(info["comps"]),
                "machine": info["machine"], "compiler": info["compiler"], "suspects": [], "hint": "",
                "norm": norm, "btid": t.get("btid", 0), "error": None, "timeline": tl,
                "onset": None, "range": None, "attribution": None, "log_path": "", "missing": [],
            }
            if cat == "new" and (o.get("blind") or o.get("partial")):
                # the reference build says nothing about this test: go by the last report that does
                prev = tl[:-1].replace(".", "").replace("N", "")[-1:]
                cat = "persist" if prev == "F" else "new" if prev == "P" else "noref"
                f["category"] = cat
            if c and c["stale_days"]:
                f["stale_days"], f["ran_on"] = c["stale_days"], c["ran_on"]
            if cat != "fixed":
                st = _streaks(tl, kinds)
                last = st[-1] if st and st[-1]["end"] == len(tl) - 1 else None
                # earlier failures of the same kind that lasted at most two reports and then passed
                blips = [x for x in st[:-1] if x["kind"] == kind0 and x["n"] <= 2]
                f["onset"] = {"known": bool(last and last["good"] is not None),
                              "day": days[last["start"]].isoformat() if last else date.isoformat(),
                              "good_day": days[last["good"]].isoformat() if last and last["good"] is not None else "",
                              "recurrences": len(blips), "reported_before": tl[:-1].strip(".") != ""}
                if f.get("stale_days"):  # the report-day entry is the carried build: it did not run that day
                    f["timeline"] = tl[:-1] + "."
            failures.append(f)

    # ---- error signatures from the test output (onset failures first, bounded)
    order = {"new": 0, "noref": 1, "persist": 2}
    want = sorted((f for f in failures if f["category"] in order and f["btid"]),
                  key=lambda f: (order[f["category"]], not (f["onset"] or {}).get("known")))
    want = want[: max(0, opts.max_logs)]
    got_output, saved, per_slot = [0], [0], Counter()
    hint_rev = {}  # build index -> revision printed in a test's output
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
        f["log_path"], f["missing"] = attribution.log_path(out), attribution.missing_files(out)
        bl = baseline.parse(out)
        if bl["model_version"] and not hint_rev.get(f["build"]):
            hint_rev[f["build"]] = bl["model_version"]
        f["baseline"] = {k: v for k, v in bl.items() if v and k != "model_version"}
        f["baseline_notes"] = baseline.describe(bl)
        e = f["error"]
        if e:
            info_of[id(f)]["log_files"] = e.pop("tokens", set())
        if e and e.get("phase") and f["kind"] in ("unknown", "run"):
            k = profile.failure_kind(e["phase"], f["status"])
            f["kind"] = k if k != "unknown" else f["kind"]
        if e and f["kind"] == "unknown" and e["class"] in ("timeout", "build", "diff", "run", "nml", "perf"):
            f["kind"] = e["class"]
        if f["kind0"] == "unknown" and not (e and e.get("phase")):
            # not a case-framework test (no phase in its details or output): a unit test or a file comparison
            cd = ctest.digest(out)
            if cd:
                cls = DIGEST_CLASS.get(cd["class"], "run")
                f["digest"], f["digest_class"], f["standalone"] = ctest.render(cd), cd["class"], True
                f["kind"] = "diff" if cls == "diff" else "run"
                keep = {} if not e or e.get("class") in (None, "run", "diff") else {e["class"]: e.get("line", "")}
                f["error"] = {"class": cls, "line": cd["lines"][0], "phase": "TEST", "others": keep, "from": "test output"}
                info = info_of[id(f)]
                info["log_files"] = set(info.get("log_files", set())) | set(cd["sources"])
                info["test_dirs"] = cd["test_dirs"]
                if cd["missing_baselines"]:
                    f["missing_baselines"] = cd["missing_baselines"]

    if want:
        with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
            list(ex.map(read_log, want))
        if not got_output[0]:
            notes.append("No test output could be read from CDash, so causes rest on the failure phase and code changes only.")

    if not opts.no_digest:
        digest_logs(cdash, profile, failures, builds, opts, notes, info_of)

    gh = None
    if not opts.no_github and profile.repo:
        token = github_token()
        if not token:
            notes.append("No GitHub token found: using the unauthenticated API (60 requests/hour). Set GITHUB_TOKEN.")
        gh = GitHub(http, profile, token)
    elif not profile.repo:
        notes.append("No repository configured, so failures are diffed but not attributed.")

    # ---- onset build pairs: each current failure's, and every onset of the same test on other builds
    pair_override = {}  # id(failure) -> (pseudo build at the bless commit, first failing build that contains it)

    def pair_of(f):
        if id(f) in pair_override:
            return pair_override[id(f)]
        o = f["onset"]
        if not o or not o["known"]:
            return None
        key = builds[f["build"]]["key"]
        return (build_on(dt.date.fromisoformat(o["good_day"]), key, f["ident"]),
                build_on(dt.date.fromisoformat(o["day"]), key, f["ident"]))

    focus_norms = {f["norm"] for f in failures if f["category"] != "fixed" and f["onset"]["known"]}
    seen_names = defaultdict(set)  # norm -> {(ident, name)} of every failing report in the window
    for d in days:
        for b in by_ident[d].values():
            for name in b["tests"]:
                nm, _ = norm_of(name, b)
                if nm in focus_norms:
                    seen_names[nm].add((ident(b), name))
    peer_onsets = defaultdict(list)
    for nm, members in seen_names.items():
        for idn, name in members:
            tl, kinds = history(None, idn, name)
            for x in _streaks(tl, kinds):
                if x["good"] is None:
                    continue
                peer_onsets[nm].append({"ident": idn, "site": idn.split(" | ")[0], "day": days[x["start"]].isoformat(),
                                        "kind": x["kind"], "pair": (by_ident[days[x["good"]]][idn],
                                                                    by_ident[days[x["start"]]][idn])})

    main_pairs, peer_pairs = {}, {}
    for f in failures:
        pr = pair_of(f)
        if pr:
            main_pairs[(pr[0]["id"], pr[1]["id"])] = pr

    # ---- namelist differences (NLFAIL: the test passes, so it is not among the failures)
    nl_items = []
    for key, c in cur.items():
        for name, t in c.get("nl_tests", {}).items():
            tl = ""
            for d in days:
                b = build_on(d, key, ident(c))
                tl += "." if not b else "L" if name in b.get("nl_tests", {}) else "F" if name in b["tests"] else \
                    "N" if name in b["notrun_tests"] else "P"
            i = len(tl) - 1
            while i > 0 and tl[i - 1] in "LFN.":  # the current run of differing (or unknown) reports
                i -= 1
            first = next((k for k in range(i, len(tl)) if tl[k] == "L"), len(tl) - 1)
            good = next((k for k in range(first - 1, -1, -1) if tl[k] == "P"), None)
            pair = None
            if good is not None:
                pair = (build_on(days[good], key, ident(c)), build_on(days[first], key, ident(c)))
                main_pairs.setdefault((pair[0]["id"], pair[1]["id"]), pair)
            nl_items.append({"key": key, "test": name, "site": c["site"], "buildname": c["buildname"], "url": t["url"],
                             "btid": t["btid"], "timeline": tl, "since": days[first].isoformat(),
                             "known": good is not None, "new": first == len(tl) - 1 and good is not None,
                             "streak": sum(1 for ch in tl[first:] if ch == "L"), "pair": pair, "files": {}})
    o_nl = {(k, n) for k, b in old.items() for n in b.get("nl_tests", {})}
    c_nl = {(k, n) for k, b in cur.items() for n in b.get("nl_tests", {})}
    nl_gone = sorted(f"{k} :: {n}" for k, n in o_nl - c_nl if k in cur and not cur[k]["stale_days"])

    def read_nl(it):
        if it["btid"]:
            bl = baseline.parse(cdash.test_output(it["btid"]))
            it["files"], it["bless"] = bl["namelists"], (bl["bless_sha"], bl["bless_date"])
            c = cur[it["key"]]
            if bl["model_version"] and not c.get("revision"):
                c["revision"], c["revision_from"] = bl["model_version"], "test output"

    if nl_items:
        with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
            list(ex.map(read_nl, nl_items[: max(0, getattr(opts, "max_nl_logs", 120))]))
    for lst in peer_onsets.values():
        for p in lst:
            k = (p["pair"][0]["id"], p["pair"][1]["id"])
            if k not in main_pairs:
                peer_pairs[k] = p["pair"]

    # ---- source revisions; a build without one borrows it from a sibling (same site and name, same day)
    need = {b["id"]: b for pr in list(main_pairs.values()) + list(peer_pairs.values()) for b in pr if "start_iso" not in b}
    with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
        list(ex.map(cdash.build_info, need.values()))
    for b in need.values():
        if b.get("revision"):
            continue
        sibs = [x for x in data[b["day"]].values() if ident(x) == ident(b) and x["id"] != b["id"]]
        for x in sibs:
            if "start_iso" not in x:
                cdash.build_info(x)
            if x.get("revision") and abs((x.get("start") or 0) - (b.get("start") or 0)) <= 6 * 3600:
                b["revision"], b["revision_from"] = x["revision"], x["id"]
                break
    def checkout_of(b):
        m = shared_rx.search(b["buildname"]) if shared_rx else None
        return (b["site"], m.group(1) if m.groups() else m.group(0)) if m else None

    def borrow_from_checkout(pool):
        """Builds of one checkout (one CI job, several configurations) ran the revision any of them reports."""
        n = 0
        for b in pool:
            co = checkout_of(b)
            if b.get("revision") or not co:
                continue
            for x in data[b["day"]].values():
                if x["id"] != b["id"] and checkout_of(x) == co and not x.get("revision") and x.get("tests") \
                        and not x.get("rev_tried"):
                    x["rev_tried"], x["revision"] = True, cdash.revision_from_tests(x)
                if x.get("revision") and x["id"] != b["id"] and checkout_of(x) == co and \
                        abs((x.get("start") or 0) - (b.get("start") or 0)) <= 3 * 3600:
                    b["revision"], b["revision_from"] = x["revision"], f"build {x['id']} of the same checkout"
                    n += 1
                    break
        return n

    shared_rx = re.compile(profile.d["project"]["shared_checkout_pattern"]) if profile.d["project"].get("shared_checkout_pattern") else None
    # still none: the revision CIME prints in every test's output (one small request per build)
    for bi, rv in hint_rev.items():
        c = cur.get(builds[bi]["key"])
        if c is not None and not c.get("revision"):
            c["revision"], c["revision_from"] = rv, "test output"
    lacking = [b for b in need.values() if not b.get("revision") and (b.get("tests") or b.get("nl_tests"))]
    if lacking:
        with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
            revs = list(ex.map(cdash.revision_from_tests, lacking))
        for b, rv in zip(lacking, revs):
            if rv:
                b["revision"], b["revision_from"] = rv, "test output"
        print(f"revisions from test output: {sum(1 for r in revs if r)} of {len(lacking)}", file=sys.stderr)
    if shared_rx:
        n = borrow_from_checkout(need.values())
        if n:
            print(f"revisions from a build of the same checkout: {n}", file=sys.stderr)
    # then the start of the build's uploaded log archive (CIME logs record model_version)
    lacking = [b for b in need.values() if not b.get("revision")][: max(0, opts.max_archive_revisions)]
    if lacking and not opts.no_digest:
        with ThreadPoolExecutor(max_workers=min(4, opts.jobs)) as ex:
            revs = list(ex.map(lambda b: cdash.revision_from_archive(b["id"], profile.d["log_archive_pattern"]), lacking))
        for b, rv in zip(lacking, revs):
            if rv:
                b["revision"], b["revision_from"] = rv, "log archive"
        print(f"revisions from log archives: {sum(1 for r in revs if r)} of {len(lacking)}", file=sys.stderr)
    for b in builds:  # today's and the reference day's revisions, where known
        for side, d in (("cur", cur), ("ref", old)):
            if b[side] and b["key"] in d:
                b[side]["revision"] = d[b["key"]].get("revision")

    # ---- commit ranges (local commit graph when possible, else the GitHub API)
    lg = None
    if gh and not opts.no_clone:
        lg = LocalGit(Path(opts.cache_dir).expanduser() / "git" / profile.repo.replace("/", "__"),
                      f"https://github.com/{profile.repo}.git", opts.verbose)
        branches = set(profile.integration_branches) | {b["branch"] for b in builds}
        if not lg.fetch(branches, (days[0] - dt.timedelta(days=60)).isoformat()):
            lg = None
            notes.append("Could not fetch the commit graph locally; ranges come from the GitHub API and the "
                         "'passes on another machine' check is skipped.")

    # ---- baselines regenerated after the last passing build bound the changes that can explain a DIFF:
    #      everything up to the bless commit is already in the baselines.
    n_bless = 0
    if lg:
        def rev_of(b):
            if "start_iso" not in b:
                cdash.build_info(b)
            if not b.get("revision"):
                b["revision"] = cdash.revision_from_tests(b)
            return b.get("revision")

        for f in failures:
            bl = f.get("baseline") or {}
            S = bl.get("bless_sha")
            if f["category"] == "fixed" or f["kind"] != "diff" or not S or not lg.has(S):
                continue
            o, key = f["onset"], builds[f["build"]]["key"]
            pr = pair_of(f)
            if pr and pr[0].get("revision") and lg.is_ancestor(S, pr[0]["revision"]):
                continue  # blessed before the last passing build: the usual range already starts later
            start = dt.date.fromisoformat(o["day"]) if o["known"] else days[0]
            # Baselines are usually regenerated after the nightly run that showed the difference, from the same
            # commit.  Only a build that started after the bless compares with the new baselines.  The bless time
            # is the machine's local time with no zone: allow 9 hours, so that a build is never taken for later
            # than the bless when it was not (a later head only widens the range, which stays correct).
            blessed_at = baseline.bless_epoch(bl)
            head = None
            for d in days:
                b = build_on(d, key, f["ident"]) if d >= start else None
                if not (b and f["test"] in b["tests"]):
                    continue
                if blessed_at is None or not b.get("start") or b["start"] < blessed_at + 9 * 3600:
                    continue
                if rev_of(b) and lg.is_ancestor(S, b["revision"]):
                    head = b
                    break
            if not head:
                continue
            between = lg.commits_between(S, head["revision"])
            if between is None or len(between) > 400:
                continue  # blessed long ago: too many changes to examine one by one
            pseudo = {"id": f"bless-{S[:10]}", "revision": S, "builddate": bl.get("bless_date", ""), "start": None,
                      "buildname": head["buildname"], "site": head["site"], "group": head["group"], "start_iso": ""}
            pair_override[id(f)] = (pseudo, head)
            main_pairs[(pseudo["id"], head["id"])] = (pseudo, head)
            f["onset"] = {**o, "known": True, "day": head["day"].isoformat(), "good_day": bl.get("bless_date", ""),
                          "from_bless": True, "bless_sha": S, "was_known": o["known"]}
            n_bless += 1
        if n_bless:
            print(f"DIFF ranges bounded by the last bless: {n_bless}", file=sys.stderr)

    ranges, raw = {}, {}

    def range_key(gb, ob, branch):
        base, head = gb.get("revision"), ob.get("revision")
        return f"{base[:12]}..{head[:12]}" if base and head else f"{branch}@{gb['builddate']}..{ob['builddate']}"

    ci_rx = re.compile(profile.d["project"]["ci_build_pattern"]) if profile.d["project"].get("ci_build_pattern") else None

    def resolve(gb, ob, exact_only):
        branch = profile.branch_for(ob["buildname"])
        estimated = []
        if lg and ci_rx and ci_rx.search(ob["buildname"]):
            # a CI job without a recorded revision: the branch head when it started.  Half an hour earlier
            # for the last good build, so a merge during its checkout stays inside the range.
            for b, slack in ((gb, 1800), (ob, 0)):
                if not b.get("revision") and b.get("start"):
                    rv = lg.rev_at(branch, b["start"] - slack)
                    if rv:
                        b["revision"], b["revision_from"] = rv, "branch head when the build started"
                        estimated.append("last good" if b is gb else "first failing")
        rk = range_key(gb, ob, branch)
        if rk in ranges or gh is None:
            return rk if rk in ranges else None
        base, head = gb.get("revision"), ob.get("revision")
        if exact_only and not (base and head):
            return None
        r = {"id": rk, "branch": branch, "base": base, "head": head, "method": "revision", "approximate": False,
             "n_commits": 0, "changes": [], "url": "", "note": "", "good_build": gb["id"], "onset_build": ob["id"]}
        try:
            if base and head and base == head:
                r["method"], r["note"] = "same-revision", "Same source revision in the last good and the first failing build."
                ranges[rk] = r
                return rk
            commits = None
            if base and head:
                commits = lg.commits_between(base, head) if lg else None
                if commits is not None:
                    r.update(n_commits=len(commits), url=f"{gh.web}/compare/{base}...{head}")
                else:
                    try:
                        commits, status, total = gh.commits_between(base, head)
                        r.update(n_commits=total, url=f"{gh.web}/compare/{base}...{head}")
                        if status in ("behind", "diverged"):
                            r["note"] = (f"History is '{status}' between the two builds (branch reset or rebuilt?); "
                                         "showing commits only reachable from the failing build.")
                    except urllib.error.HTTPError as e:
                        if exact_only:
                            return None
                        r["note"] = (f"GitHub returned {e.code} for the recorded revisions (a local test merge that "
                                     "was never pushed?). ")
            if commits is None:
                if exact_only:
                    return None
                # No revision: take a generous window, since a build may test code checked out well before it starts.
                t0, t1 = gb.get("start"), ob.get("start")
                iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
                since = iso(t0 - 86400) if t0 else f"{days[0].isoformat()}T00:00:00Z"
                until = iso(t1) if t1 else f"{date.isoformat()}T23:59:59Z"
                commits = gh.commits_in_window(branch, since, until)
                r.update(method="time-window", approximate=True, n_commits=len(commits), url=f"{gh.web}/commits/{branch}",
                         note=r["note"] + f"CDash has no source revision for one of the two builds, so this range is "
                                          f"every commit on '{branch}' from a day before the last good build started "
                                          "until the failing build started. It is approximate: nobody is named from it, "
                                          "and it is not used to argue against changes elsewhere.")
            if lg and base:
                # A merge whose branch tip is already in the last good build brings nothing new: this happens when
                # an integration branch is merged into another and re-lists pull requests merged long before.
                before = len(commits)
                commits = [c for c in commits if len(c.get("parents") or []) < 2
                           or not lg.is_ancestor(c["parents"][-1].get("sha", ""), base)]
                r["already_present"] = before - len(commits)
            for chg in gh.changes_from_commits(commits, branch):
                k = f"#{chg['pr']}" if chg["pr"] else chg["sha"][:9]
                if not exact_only:
                    raw.setdefault(k, chg)
                r["changes"].append(k)
            ranges[rk] = r
            return rk
        except RuntimeError as e:
            notes.append(str(e))
            return None
        except urllib.error.HTTPError:
            return None

    main_rk = {k: resolve(gb, ob, False) for k, (gb, ob) in main_pairs.items()}
    peer_rk = {k: resolve(gb, ob, True) for k, (gb, ob) in list(peer_pairs.items())[: opts.max_peer_ranges]}
    for f in failures:
        pr = pair_of(f)
        if pr:
            f["range"] = main_rk.get((pr[0]["id"], pr[1]["id"]))
            est = [w for w, b in zip(("last good", "first failing"), pr)
                   if b.get("revision_from") == "branch head when the build started"]
            if est:  # a property of this pair of builds: other builds may share the same range with recorded revisions
                f["revision_estimated"] = est

    changes, alias = {}, {}
    if gh and raw:
        with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
            described = dict(zip(raw, ex.map(gh.describe, raw.values())))
        for k, d in described.items():
            d["fsum"] = profile.summarize_files(d["files"])
            changes[d["id"]] = d
            alias[k] = d["id"]
    for r in ranges.values():
        r["changes"] = list(dict.fromkeys(alias.get(k, k) for k in r["changes"]))
    used = {k for k in alias.values()}

    # ---- namelist differences: group by build, file and variables; candidates are the changes in the onset
    #      range whose diff mentions a variable, or that declare a namelist change
    for f in failures:  # failing tests whose output also shows a namelist difference
        nlf = (f.get("baseline") or {}).get("namelists")
        if nlf and f["category"] != "fixed":
            pr = pair_of(f)
            nl_items.append({"key": builds[f["build"]]["key"], "test": f["test"], "site": f["site"],
                             "buildname": f["buildname"], "url": f["url"], "timeline": f["timeline"],
                             "since": f["onset"]["day"], "known": f["onset"]["known"], "new": f["category"] == "new",
                             "streak": 0, "pair": pr, "files": nlf, "failing": True})
    nl_groups = {}
    for it in nl_items:
        rk = main_rk.get((it["pair"][0]["id"], it["pair"][1]["id"])) if it.get("pair") else None
        rng = ranges.get(rk or "") or {}
        for fname, vs in (it["files"] or {"(not read)": []}).items():
            g = nl_groups.setdefault((it["site"], it["buildname"], fname), {
                "site": it["site"], "buildname": it["buildname"], "file": fname, "variables": [], "tests": [],
                "since": it["since"], "known": it["known"], "new": 0, "failing": 0, "range": rk, "candidates": []})
            g["variables"] += [v for v in vs if v["var"] not in {x["var"] for x in g["variables"]}]
            names = tuple(v["var"] for v in g["variables"])
            g["tests"].append({"test": it["test"], "url": it["url"], "timeline": it["timeline"], "since": it["since"],
                               "known": it["known"]})
            g["new"] += bool(it["new"])
            g["failing"] += bool(it.get("failing"))
            if (it["known"], it["since"]) < (g["known"], g["since"]):  # the earliest start; unknown is earlier still
                g["since"], g["known"] = it["since"], it["known"]
            g["range"] = g["range"] or rk
            if rng and not g["candidates"]:
                cands = []
                for cid in rng.get("changes", []):
                    chg = changes.get(alias.get(cid, cid))
                    if not chg:
                        continue
                    text = "\n".join((chg.get("patches") or {}).values())
                    hit = [n for n in names if re.search(r"\b" + re.escape(n) + r"\b", text)]
                    lab = " ".join(chg.get("labels") or []).lower()
                    why = ([f"its diff mentions {', '.join(hit[:3])}"] if hit else []) + \
                        (["declares a namelist change"] if re.search(r"\bnml\b|namelist|\bnl\b", lab) else [])
                    if why:
                        cands.append({"id": chg["id"], "why": why, "score": 3 * bool(hit) + 1 * (len(why) > bool(hit))})
                g["candidates"] = sorted(cands, key=lambda c: -c["score"])[:4]
    namelists = {"groups": sorted(nl_groups.values(), key=lambda g: (-g["new"], g["site"], g["buildname"], g["file"])),
                 "tests": len({(i["key"], i["test"]) for i in nl_items}), "new": sum(1 for i in nl_items if i["new"]),
                 "gone": nl_gone}
    for g in namelists["groups"]:
        g["n_tests"] = len(g["tests"])
        used.update(c["id"] for c in g["candidates"])

    # ---- score every change in each failure's onset range
    scored = {}
    for i, (f, info) in enumerate(zip(failures, infos)):
        r = ranges.get(f["range"] or "")
        if not r or r["method"] == "same-revision":
            continue
        ranked = []
        for cid in r["changes"]:
            if cid not in changes:
                continue
            ch = changes[cid]
            sc, why, declared, tags = profile.score(ch, info, f["kind"])
            d2, why2, against, tags2 = attribution.diff_evidence(ch, info, f["missing"], profile)
            hitd = sorted(c for c in info.get("diff_comps", ()) if ch["fsum"]["comp_n"].get(c))
            if hitd:
                d2 += 1.5
                why2 = why2 + [f"the baseline mismatch is in {', '.join(hitd)}, which this change edits"]
                tags2 = tags2 | {"log"}
            ranked.append({"id": cid, "score": round(sc + d2, 2), "why": why + why2, "against": against,
                           "tags": tags | tags2, "declared": declared, "contradicted": False,
                           "hits_diff": bool(hitd)})
        scored[i] = ranked

    # ---- cross-build evidence: every onset of the same test, of the same kind, on another build
    bad_peer = {(f["ident"], f["onset"]["day"]) for f in failures if f["category"] != "fixed" and
                ((f.get("error") or {}).get("class") in ("machine", "memory") or f["missing"])}
    for i, f in enumerate(failures):
        r = ranges.get(f["range"] or "")
        if i not in scored or not r or r["approximate"]:
            continue
        peers = []
        for p in peer_onsets.get(f["norm"], []):
            k = (p["pair"][0]["id"], p["pair"][1]["id"])
            prk = main_rk.get(k) or peer_rk.get(k)
            pr_ = ranges.get(prk or "")
            if (p["ident"] == f["ident"] or p["kind"] != f["kind0"] or not pr_ or pr_["approximate"]
                    or pr_["method"] == "same-revision" or (p["ident"], p["day"]) in bad_peer):
                continue
            if lg and pr_["head"] != r["head"] and lg.is_ancestor(pr_["head"], r["base"]):
                continue  # this build passed (or was blessed) with that onset's changes already in: another event
            peers.append((p, pr_))
        f["peers"] = [{"site": p["site"], "day": p["day"], "range": pr_["id"]} for p, pr_ in peers]
        for s in scored[i]:
            if s["score"] <= 0:
                continue
            inside = sorted({f"{p['site']} ({p['day']})" for p, pr_ in peers if s["id"] in pr_["changes"]})
            outside = sorted({f"{p['site']} ({p['day']})" for p, pr_ in peers if s["id"] not in pr_["changes"]})
            if inside and not outside:
                s["score"] = round(s["score"] + min(2.0, 1.0 * len(inside)), 2)
                s["why"].append(f"also merged just before the same test started failing on {', '.join(inside[:4])}")
                s["tags"].add("cross-build")
            elif outside and "machine" not in s["tags"] and f["kind0"] not in ("diff", "nml"):
                s["score"] = round(s["score"] - 3.0, 2)
                s["against"].append(f"the same test started failing on {', '.join(outside[:4])} without this change "
                                    "(it was not in that build's onset range)")
                s["contradicted"] = True

    # ---- 'passes elsewhere' check for crashes: does the test pass on another machine whose code has the change?
    if lg:
        budget = [opts.max_status_checks]
        suite = lambda bn: bn.rsplit("_", 1)[0]  # noqa: E731  build name without the compiler
        for i, f in enumerate(failures):
            info = infos[i]
            r = ranges.get(f["range"] or "")
            # only when the failure's own log was read and shows neither missing input nor a machine error
            if (i not in scored or f["kind"] not in attribution.CRASH_KINDS or not info["structured"]
                    or f.get("error") is None or f["missing"]
                    or (f.get("error") or {}).get("class") in ("input", "machine", "memory")):
                continue
            fl = info["fields"]
            for b2 in cur.values():
                if budget[0] <= 0:
                    break
                if b2["site"] == f["site"] or suite(b2["buildname"]) != suite(f["buildname"]):
                    continue
                name2 = ".".join(x for x in (fl.get("type"), fl.get("grid"), fl.get("compset")) if x) + \
                    f".{b2['site']}_{b2['buildname'].rsplit('_', 1)[-1]}" + (f".{fl['mods']}" if fl.get("mods") else "")
                if name2 in b2["tests"]:
                    continue
                budget[0] -= 1
                if cdash.test_status(b2["id"], name2) != "PASSED":
                    continue
                if "start_iso" not in b2:
                    cdash.build_info(b2)
                rev2 = b2.get("revision")
                for s in scored[i]:
                    sha = changes[s["id"]].get("head_sha") or changes[s["id"]].get("merge_sha")
                    if s["score"] <= 0 or "machine" in s["tags"] or not rev2 or not lg.is_ancestor(sha, rev2):
                        continue
                    s["score"] = round(s["score"] - 2.0, 2)
                    s["against"].append(f"the same test passes on {b2['site']} with this change included")

    # ---- decide
    for i, f in enumerate(failures):
        if i not in scored:
            continue
        ranked = sorted(scored[i], key=lambda x: -x["score"])
        r = ranges.get(f["range"] or "")
        a = attribution.decide(ranked, f["kind"], profile)
        if f["kind"] == "diff":
            a = attribution.decide_diff(a, ranked, sorted(infos[i].get("diff_comps", ())), profile)
        if a["status"] == "named" and f.get("revision_estimated") and a["confidence"] == "high":
            a = {**a, "confidence": "medium", "reason": (a.get("reason") or "") + " Confidence lowered: a build's "
                 "revision was estimated from its start time."}
        if a["status"] in ("named", "set") and r and r["approximate"]:
            a = {**a, "status": "candidates", "confidence": "low",
                 "reason": "Not named because the onset range is approximate (CDash has no source revision for one "
                           "of the two builds)."}
        f["attribution"] = a
        f["suspects"] = [{**s, "tags": sorted(s["tags"]), "confidence": profile.confidence(s["score"])}
                         for s in ranked if s["score"] > 0][: opts.top]
        f["hint"] = profile.hints.get(f["kind"], profile.hints.get("unknown", ""))

    patches = {cid: ch.get("patches") or {} for cid, ch in changes.items()}  # kept for the model review
    files_all = {cid: list(ch.get("files") or []) for cid, ch in changes.items()}  # kept for the release view
    for ch in changes.values():  # slim down for output
        files, fs = ch.pop("files"), ch.pop("fsum")
        ch.pop("patches", None)
        ch["n_files"] = len(files)
        ch["areas"] = sorted(fs["comp_n"], key=lambda c: -fs["comp_n"][c])[:6] + sorted(fs["shared"]) + (
            ["machine files"] if fs["machine_files"] else [])
        ch["sample_files"] = files[:12]
    for r in ranges.values():  # peer-only ranges keep their PR numbers; the report only needs described ones
        r["changes"] = [c for c in r["changes"] if c in used] if gh else r["changes"]

    counts = Counter(f["category"] for f in failures)
    res = {
        "meta": {
            "project": profile.name, "date": date.isoformat(), "ref": ref.isoformat(), "repo": profile.repo,
            "cdash_url": profile.cdash_url, "cdash_project": profile.cdash_project, "profile": profile.source,
            "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "version": __version__,
            "notes": sorted(set(notes)), "api_calls": http.calls, "days": [d.isoformat() for d in days],
            "local_git": bool(lg),
            "counts": {k: counts.get(k, 0) for k in ("new", "persist", "fixed", "noref")},
            "fresh": fresh_counts(failures),
            "builds": {"today": len(cur), "ref": len(old), "carried": sum(1 for b in cur.values() if b.get("stale_days")),
                       "missing_today": sum(b["status"] == "missing-today" for b in builds)},
        },
        "builds": builds, "ranges": ranges, "changes": changes, "failures": failures, "rollup": [],
        "namelists": namelists,
    }
    from .health import build_health
    res["health"] = build_health(builds, failures, ranges, days, by_ident, ident, cur, old, cdash, changes, opts)
    cov_cfg = profile.d.get("coverage") or {}
    try:
        cov = cdash.coverage(date.isoformat())
    except Exception:  # noqa: BLE001 - optional
        cov = []
    if cov_cfg.get("build"):
        cov = [c for c in cov if re.search(cov_cfg["build"], c["buildname"])]
    res["health"]["coverage"] = {"target": cov_cfg.get("target"), "builds": cov}
    res["meta"]["scope"] = (profile.d.get("scope") or {}).get("title", "")
    res["meta"]["component_sets"] = [
        {"name": str(c.get("name", "")), "components": [str(x).lower() for x in c.get("components", [])]}
        for c in profile.d.get("component_sets", []) if c.get("name") and c.get("components")
    ]
    analyze_causes(res, profile)
    from .incidents import build_incidents
    res["incidents"] = build_incidents(res)
    if getattr(opts, "release", True):
        from .release import build_release
        try:
            res["release"] = build_release(
                profile, lg, gh, days, data, lambda d: list(data[d].values()),
                {r["id"]: {"named": r["top"], "candidate": r["any"] - r["top"]} for r in res["rollup"]},
                {cid: {**ch, "files_all": files_all.get(cid)} for cid, ch in changes.items()}, cdash)
        except Exception as e:  # noqa: BLE001 - an extra view must never cost the report
            res["release"] = None
            res["meta"]["notes"].append(f"The release view could not be built: {e}")
    mode = getattr(opts, "review", "off")
    if mode == "on" or (mode == "auto" and any(os.environ.get(k) for k in ("LLM_KEY", "LLM_ENDPOINT", "ANTHROPIC_API_KEY"))):
        from .review import review_causes
        review_causes(res, patches, opts)
    return res


CAUSE_LABELS = {
    "code": "Code change",
    "expected": "Expected change (declared by its author)",
    "suspected": "Probably a code change (not pinned to one change)",
    "machine": "Machine or environment",
    "input": "Missing input data",
    "intermittent": "Intermittent",
    "resource": "Build ran out of memory",
    "preexisting": "Started before the history window",
    "noref": "No earlier build to compare with",
    "unknown": "Unexplained",
}


def fresh_counts(failures: list[dict]) -> dict:
    """Failure counts from builds that ran on the testing day, and how many failures are only carried forward.

    CDash's "Latest" groups list every build's last submission, so most of a day's failures can come from
    builds that did not run that day (stale_days > 0). Those never yield a new or fixed verdict, but they
    inflate "still failing"; the headline reports them apart.
    """
    fresh = Counter(f["category"] for f in failures if not f.get("stale_days"))
    stale = [f for f in failures if f.get("stale_days") and f["category"] != "fixed"]
    return {
        "ran_today": {k: fresh.get(k, 0) for k in ("new", "persist", "fixed", "noref")},
        "carried": len(stale),
        "carried_builds": len({f["build"] for f in stale}),
    }


def suspect_rollup(fails: list[dict]) -> list[dict]:
    """One row per change: the failures it was named for and those where it is one of the candidates.

    A change counts only where it was named, or is a candidate for a code-caused failure. `named` and
    `candidate` are indices into the report's failure list, so the page can filter them like any failure.
    """
    roll = defaultdict(lambda: {"top": 0, "any": 0, "score": 0.0, "sites": set(), "tests": set(),
                                "named": [], "candidate": []})
    for i, f in enumerate(fails):
        c, att = f.get("cause"), f.get("attribution") or {}
        if not c or c["type"] not in ("code", "expected", "suspected"):
            continue
        for cid in att.get("ids", []):
            e = roll[cid]
            e["any"] += 1
            e["score"] += next((s["score"] for s in f["suspects"] if s["id"] == cid), 0)
            e["sites"].add(f["site"])
            e["tests"].add(f["test"])
            top = att.get("status") in ("named", "set")
            e["top"] += top
            e["named" if top else "candidate"].append(i)
    return sorted(
        ({"id": k, "top": v["top"], "any": v["any"], "score": round(v["score"], 1), "sites": sorted(v["sites"]),
          "n_tests": len(v["tests"]), "named": v["named"], "candidate": v["candidate"]} for k, v in roll.items()),
        key=lambda x: (-x["top"], -x["any"], -x["score"]),
    )


def analyze_causes(res: dict, profile: Profile) -> None:
    """Give every current failure one most-likely cause, and group failures that share it.

    Order of evidence, strongest first:
      1. the test output itself (missing input, system errors);
      2. the history: no earlier report, failing since before the window,
         failing on and off, no code change between the last good and the
         first failing build;
      3. many tests of one build breaking at once on one site only, or with
         system errors (a machine incident);
      4. the attribution decision over the changes in the onset range
         (see attribution.decide): one change named, or a set of candidates;
      5. nothing found.
    """
    builds, ch, fails, hints, ranges = res["builds"], res["changes"], res["failures"], profile.hints, res["ranges"]
    days = res["meta"]["days"]
    input_labels = [x.lower() for x in profile.d["input_labels"]]
    cur_fail = lambda f: f["category"] != "fixed"  # noqa: E731

    # failures that started together on one build (same onset day)
    start = Counter((f["build"], f["onset"]["day"]) for f in fails if cur_fail(f) and f["onset"]["known"])
    sys_err = Counter((f["build"], f["onset"]["day"]) for f in fails if cur_fail(f) and f["onset"]["known"]
                      and (f.get("error") or {}).get("class") in ("machine", "memory"))
    # baseline differences that started together on one build, and the changes declared answer-changing for them
    n_diff = Counter((f["build"], f["onset"]["day"]) for f in fails if cur_fail(f) and f["onset"]["known"]
                     and f["kind"] == "diff")
    decl = defaultdict(Counter)
    diff_models = defaultdict(Counter)
    for f in fails:
        if cur_fail(f) and f["onset"]["known"] and f["kind"] == "diff":
            k = (f["build"], f["onset"]["day"])
            decl[k].update(s["id"] for s in f["suspects"] if s.get("declared") and not s.get("contradicted"))
            diff_models[k].update(f.get("diff_models") or [])
    onset_sites = defaultdict(set)
    for f in fails:
        if cur_fail(f) and f["onset"]["known"]:
            onset_sites[(f["norm"], f["onset"]["day"])].add(f["site"])
    old_sites = defaultdict(set)  # sites where the test was failing before the window
    for f in fails:
        if cur_fail(f) and not f["onset"]["known"] and f["onset"]["reported_before"]:
            old_sites[f["norm"]].add(f["site"])

    def info_files(f):
        return {x for x in re.findall(r"\b([\w\-]+\.(?:cpp|cxx|cc|c|F90|f90|F|hpp|h|cu))\b", f.get("digest", "") or "")
                if "e3sm_compile_wrap" not in x}

    def who(cid):
        c = ch[cid]
        return f"{c['id']} by {c['author']}" + (f" ({c['branch']})" if c["branch"] else "")

    def label_ids(ids, together=False):
        if together:
            return "together: " + ", ".join(f"{ch[i]['id']} {ch[i]['author']}" for i in sorted(ids)[:6])
        if len(ids) == 1:
            c = ch[ids[0]]
            return f"{c['id']} {c['author']}: {c['title'][:70]}"
        return "one of " + ", ".join(f"{ch[i]['id']} {ch[i]['author']}" for i in ids[:5])

    for f in fails:
        f["cause"] = None
        if not cur_fail(f):
            continue
        o, err = f["onset"], f.get("error") or {}
        r = ranges.get(f["range"] or "")
        att = f.get("attribution") or {"status": "none", "ids": []}
        sus = {s["id"]: s for s in f["suspects"]}
        lines_by = {err.get("class"): err.get("line"), **(err.get("others") or {})}
        quote = f" Test output: \"{err['line']}\"" if err.get("line") else ""
        logp = f" The full error is in {f['log_path']} on {f['site']}." if f.get("log_path") else ""
        since = f"Failing since {o['day']} (last passed {o['good_day']})" if o["known"] else ""
        if o.get("from_bless"):  # the range starts at the bless commit, not at a passing build
            since = (f"Differs since {o['day']} from the baselines regenerated on {o['good_day']} (at "
                     f"{o['bless_sha'][:10]}), so only changes merged after that commit can explain it")
        bnotes = [n for n in f.get("baseline_notes") or [] if not n.startswith("baselines last blessed")]
        ctype, group, why, action = "unknown", f"{f['site']}: {err.get('line') or f['kind']}", "", hints.get("cause_unknown", "")
        key = (f["build"], o["day"])
        n_start = start.get(key, 0)
        cb = builds[f["build"]]["cur"] or {}
        total = (cb.get("fail") or 0) + (cb.get("pass") or 0) + (cb.get("notrun") or 0)
        alone = o["known"] and n_start >= 5 and total and n_start / total >= 0.5 and len(onset_sites[(f["norm"], o["day"])]) == 1
        together = att["status"] == "set"  # several declared answer changes, not separable
        named = att["status"] == "named" or together
        declared = bool(att["ids"]) and all(sus.get(i, {}).get("declared") for i in att["ids"])
        cause_ids = None  # set when the cause names changes other than the failure's own attribution
        own_action = ""   # set when the rule knows the next step better than the cause type's general hint
        tl = f.get("timeline") or ""
        rep = tl.replace(".", "").replace("N", "")  # reported pass/fail outcomes, oldest first
        streak = len(rep) - len(rep.rstrip("F"))
        # Flaky: it already failed and recovered in the window and the current failure is short. One pass inside
        # a long failure that was there from the start of the window is not flakiness: the failure is older.
        flaky = bool(o["recurrences"]) and streak <= 2 and f["kind"] not in ("build", "diff")
        broken_before = (bool(o["recurrences"]) and len(rep) >= 5 and streak >= 3 and rep[:1] == "F"
                         and rep.count("P") <= 1 and rep.count("F") >= 0.6 * len(rep))
        elsewhere_old = sorted(old_sites[f["norm"]] - {f["site"]})
        dep = err.get("class") == "dependency"

        if err.get("class") == "resource":  # what the log shows decides; the history only words it
            ctype, group = "resource", f"{f['site']}: compiler or linker killed during the build"
            why = ((f"{since}. " if o["known"] else f"Failing on every report since {days[0]} (history: {f['timeline']}). ")
                   + "The compiler or linker was killed while building" + (f" {', '.join(sorted(info_files(f))[:3])}"
                   if info_files(f) else "") + ", usually because the build node ran out of memory.")
            if att["ids"]:  # a change that edits the file being compiled can make it heavier, but did not break it
                why += " Changes in the onset range that could have made it heavier: " + ", ".join(who(i) for i in att["ids"]) + "."
        elif f.get("missing_baselines") or f.get("digest_class") == "no-baseline" or (f.get("baseline") or {}).get("no_baseline"):
            # nothing to compare with: the test is new on this machine, or its baselines were removed
            adds = [s["id"] for s in f["suspects"] if any("unit test checks" in w or "testmods" in w for w in s["why"])]
            ids = adds[:2] or (att["ids"][:1] if named else [])
            ctype, cause_ids = "expected", ids
            group = ("no baselines yet: " + (label_ids(ids) if ids else f["norm"]))
            names = ", ".join((f.get("missing_baselines") or [])[:3])
            why = ((f"{since}. " if o["known"] else "") + "The test has no baseline to compare with on this machine"
                   + (f" ({names})" if names else "") + ": it is new, or its baseline files were removed. "
                   + (f"{who(ids[0])} edits the code this test checks and is in the onset range, so it probably added "
                      "the test." if adds else "Nothing is wrong with the answers until baselines exist."))
            own_action = ("Generate baselines for this test on this machine and configuration (a scheduled bless "
                          "does it if the test is in its list).")
        elif dep and not named and att["status"] != "candidates":
            ctype, group = "machine", f"{f['site']}: missing build dependency"
            why = ((f"{since}. " if o["known"] else f"Failing on every report since {days[0]} (history: {f['timeline']}). ")
                   + "The build cannot find a header, module or library it needs, and no change in the onset range "
                   "singles itself out, so the dependency is probably missing from this machine's environment "
                   "(modules, spack or the machine's config).")
        elif "input" in lines_by and f["kind"] != "build":
            ctype, group = "input", f["site"]
            why = "The test output shows that a required input file is missing on this machine."
            if "machine" in lines_by:
                why += f" Fetching it failed with a system error: \"{lines_by['machine']}\"."
            refs = [s["id"] for s in f["suspects"] if "input-file" in s["tags"]]
            labelled = [cid for cid in (r["changes"] if r else [])
                        if any(any(x in l.lower() for x in input_labels) for l in ch[cid]["labels"])]
            if refs:
                why += f" {who(refs[0])} introduced the reference to this file ({'; '.join(sus[refs[0]]['why'][-1:])})."
            elif labelled:
                why += " In the onset range, " + ", ".join(who(c) for c in labelled[:3]) + " is labelled as changing input data."
            quote = f" Test output: \"{lines_by['input']}\""
        elif err.get("class") in ("machine", "memory"):
            ctype, group, why = "machine", f["site"], "The test output shows a system error."
        elif not o["known"] or (broken_before and not named):
            if broken_before and o["known"]:
                ctype, group = "preexisting", f"{f['site']} / {f['buildname']}"
                why = (f"Failing in {rep.count('F')} of {len(rep)} reports since the start of the window (history: "
                       f"{f['timeline']}); the single pass does not make it flaky. The failure probably started before "
                       f"{days[0]}, so the onset on {o['day']} is not where it began.")
            elif not o["reported_before"]:
                ctype, group = "noref", f"{f['site']} / {f['buildname']}"
                why = f"This build did not report between {days[0]} and {days[-2]}, so there is nothing to compare with."
            else:
                ctype, group = "preexisting", f"{f['site']} / {f['buildname']}"
                why = (f"Failing on every report of this build since {days[0]} (history: {f['timeline']}), "
                       "so it started before the window and its cause is outside the changes examined.")
        elif r and r["method"] == "same-revision":
            ctype, group = "machine", f["site"]
            why = f"{since}, but the last good and the first failing build ran the same source revision, so no merge can be responsible."
        elif flaky and not named:
            ctype, group = "intermittent", f["norm"]
            why = (f"{since}, and it also failed earlier in the window and then passed again (history: {f['timeline']}), "
                   "with no change that singles itself out.")
        elif sys_err.get(key, 0) >= max(2, 0.3 * n_start) and not (named and declared):
            ctype, group = "machine", f["site"]
            why = (f"{sys_err[key]} of the {n_start} tests that started failing on this build on {o['day']} show system "
                   "errors in their output, so the build as a whole was probably hit by a machine problem.")
        elif len(elsewhere_old) >= 2 and att["status"] == "none":
            elsewhere = elsewhere_old
            ctype, group = "preexisting", f"known failure: {f['norm']}"
            why = (f"{since}, but the same test was already failing on {len(elsewhere)} other sites "
                   f"({', '.join(elsewhere[:4])}) before the window, so its cause is older than these changes.")
        elif together:
            ctype, group, cause_ids = "expected", label_ids(att["ids"], together=True), list(att["ids"])
            why = (f"{since}. {att['reason']} " + "; ".join(
                f"{who(i)} [{', '.join(sus[i]['why'][:3])}]" for i in att["ids"] if i in sus) + ".")
        elif named:
            cid = att["ids"][0]
            ctype = "expected" if declared else "code"
            group = label_ids([cid])
            against = sus[cid]["against"]
            why = (f"{since}. {who(cid)} is the only change in the onset range that the evidence singles out "
                   f"({att['confidence']} confidence): {'; '.join(sus[cid]['why'])}."
                   + (f" Counter-evidence: {'; '.join(against)}." if against else ""))
            also = [x for x in f["suspects"] if x["id"] != cid and x.get("declared") and "component" in x["tags"]]
            if declared and also:
                why += (" Also declared answer-changing for this component in the range: "
                        + "; ".join(f"{who(x['id'])} ({'; '.join(x['against']) or 'not separable'})" for x in also[:3]) + ".")
        elif alone and n_diff.get(key, 0) >= 0.8 * n_start:
            models = ", ".join(m for m, _ in diff_models[key].most_common(4)) or "several components"
            ids = [i for i, _ in decl[key].most_common(3)]
            head = (f"{since}. {n_start} of {total} tests in this build started failing on the same day, and "
                    f"{n_diff[key]} of them are baseline differences (in {models}). Many diffs at once point to a "
                    "merge that changes answers, not to the machine.")
            if ids:
                ctype, group, cause_ids = "expected", label_ids(ids), ids
                why = head + " Changes in the onset range declared answer-changing for these tests: " + \
                    ", ".join(who(i) for i in ids) + "."
            else:
                ctype, group = "suspected", f"{f['site']}: baseline diffs from {o['day']}"
                cause_ids = att["ids"][:5]
                why = head + (" No change in the range declares answer changes; check whether one changes answers "
                              "without saying so, or whether the baselines were regenerated in between.")
        elif alone:
            ctype, group = "machine", f["site"]
            why = (f"{since}. {n_start} of {total} tests in this build started failing on the same day, and none of "
                   "them started failing on another site that day.")
        elif att["status"] == "candidates":
            ctype = "expected" if declared else "suspected"
            group = label_ids(att["ids"])
            why = (f"{since}. Candidates in the onset range: "
                   + "; ".join(f"{who(i)} [{', '.join(sus[i]['why'])}"
                               + (f"; against: {', '.join(sus[i]['against'])}" if sus[i]["against"] else "") + "]"
                               for i in att["ids"]) + f". {att['reason']}")
        elif err.get("class") == "timeout":
            ctype, group = "machine", f["site"]
            why = f"{since}. It hit a time limit and no merged change explains a slowdown."
        else:
            why = (f"{since}. No change in the onset range touches what this test exercises." if r and r["changes"]
                   else f"{since}. The commit range for this failure could not be determined." if o["known"]
                   else "No commit range.")
        if elsewhere_old and ctype in ("code", "expected", "suspected", "unknown"):
            why += (f" The same test was already failing before the window on {', '.join(elsewhere_old[:4])}, "
                    "possibly for another reason.")
        if f.get("revision_estimated"):
            why += (f" CDash records no source revision for the {' and the '.join(f['revision_estimated'])} build of this "
                    "suite; it was taken as the head of the branch when the build started.")
        if bnotes and f["kind"] in ("diff", "nml"):
            why += " CDash output: " + "; ".join(bnotes[:2]) + "."
        why = (why + quote + logp).strip()
        if ctype == "code":
            action = (f["hint"] or hints.get("unknown", "")) + (
                f" To confirm, revert {ch[att['ids'][0]]['id']} on a test branch and rerun this test.")
        elif ctype == "suspected":
            action = (f"Bisect the onset range {r['id']} ({len(r['changes'])} changes) starting with the candidates, "
                      "or rerun with each candidate reverted." if r else hints.get("unknown", ""))
            if f.get("log_path"):
                action += f" Read {f['log_path']} on {f['site']} first: the error message usually settles it."
        elif own_action:
            action = own_action
        elif ctype != "unknown":
            action = hints.get(f"cause_{ctype}", "")
        elif f.get("log_path"):
            action = f"Read {f['log_path']} on {f['site']}. " + action
        f["cause"] = {"type": ctype, "label": CAUSE_LABELS[ctype], "group": group, "why": why, "action": action}
        if cause_ids is not None:
            f["cause"]["ids"] = cause_ids

    groups = {}
    for i, f in enumerate(fails):
        c = f.get("cause")
        if not c:
            continue
        g = groups.setdefault((c["type"], c["group"]), {
            "type": c["type"], "label": c["label"], "group": c["group"], "why": c["why"], "action": c["action"],
            "members": [], "sites": set(), "new": 0, "key": "|".join([c["type"]] + (
                sorted(c.get("ids", (f.get("attribution") or {}).get("ids", [])))
                if c["type"] in ("code", "expected", "suspected") else [c["group"]]))})
        g["members"].append(i)
        g["sites"].add(f["site"])
        g["new"] += f["category"] == "new"
    for g in groups.values():  # consolidated fields for the summary table
        ms = [fails[i] for i in g["members"]]
        atts = [m.get("attribution") or {} for m in ms]
        onsets = sorted(m["onset"]["day"] for m in ms if m["onset"]["known"])
        g["n_tests"] = len({m["norm"] for m in ms})
        g["builds"] = sorted({f"{m['site']} / {m['buildname']}" for m in ms})
        g["kinds"] = dict(Counter(m["kind"] for m in ms))
        g["first_onset"], g["last_onset"] = (onsets[0], onsets[-1]) if onsets else ("", "")
        g["ids"] = (list(ms[0]["cause"].get("ids", atts[0].get("ids", [])))
                    if g["type"] in ("code", "expected", "suspected") else [])
        if g["type"] == "input":
            g["ids"] = sorted({s["id"] for m in ms for s in m["suspects"] if "input-file" in s["tags"]})[:2]
        confs = [a.get("confidence") for a in atts if a.get("status") in ("named", "set")]
        g["together"] = bool(ms[0]["cause"]["group"].startswith("together: "))
        g["confidence"] = (("high" if all(c == "high" for c in confs) else "medium") if confs and g["type"] in ("code", "expected")
                           else "exact file match" if g["type"] == "input" and g["ids"]
                           else "low" if g["type"] == "suspected" else "")
        lead = g["ids"][0] if g["ids"] else None
        ev = Counter(w for m in ms for s in m["suspects"] if s["id"] == lead for w in s["why"])
        g["evidence"] = [w for w, _ in ev.most_common(4)]
        g["against"] = [w for w, _ in Counter(w for m in ms for s in m["suspects"] if s["id"] == lead
                                              for w in s["against"]).most_common(2)]
        g["log_paths"] = sorted({m["log_path"] for m in ms if m.get("log_path")})[:3]
    res["rollup"] = suspect_rollup(fails)
    order = list(CAUSE_LABELS)
    res["causes"] = sorted(
        ({**g, "sites": sorted(g["sites"]), "n": len(g["members"])} for g in groups.values()),
        key=lambda g: (order.index(g["type"]) >= order.index("preexisting"), -g["new"], order.index(g["type"]), -g["n"]),
    )
    res["meta"]["cause_counts"] = dict(Counter(f["cause"]["type"] for f in fails if f.get("cause")))
    res["meta"]["attribution_counts"] = dict(Counter((f.get("attribution") or {}).get("status", "none")
                                                     for f in fails if f.get("cause")))
