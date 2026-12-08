#!/usr/bin/env python3
"""Probe what CDash says about baseline DIFFs and namelist failures on one testing day.

Writes OUT/probe.json (detail strings and their counts by status, sample queries)
and OUT/outputs/<status>-<n>.txt (the CDash output of sample tests), for offline
study of bless lines, field-list diffs, NLCOMP sections and model-version lines.
"""
import argparse
import collections
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from cdash_tracker.cdash import CDash  # noqa: E402
from cdash_tracker.http import Http  # noqa: E402


def query(cd, date, filters):
    args = {"project": cd.project, "date": date, "filtercount": len(filters), "showfilters": 1, "limit": 200000}
    if len(filters) > 1:
        args["filtercombine"] = "and"
    for i, (field, compare, value) in enumerate(filters, 1):
        args.update({f"field{i}": field, f"compare{i}": compare, f"value{i}": value})
    return cd.http.get_json(cd.url("queryTests.php", **args)).get("builds", [])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdash", default="https://my.cdash.org")
    ap.add_argument("--project", default="E3SM")
    ap.add_argument("--date", required=True)
    ap.add_argument("--out", default="probe-out")
    ap.add_argument("--ctest", default=r"scream_unit_tests|standalone", help="build names of standalone (ctest) builds")
    a = ap.parse_args()
    out = Path(a.out)
    (out / "outputs").mkdir(parents=True, exist_ok=True)
    cd = CDash(Http(cache_dir=None), a.cdash, a.project)
    res = {"date": a.date, "queries": {}, "details": {}}
    # the day index: which fields say when the testing day starts, and which builds are older than it
    idx = cd.index(a.date)
    res["index_scalars"] = {k: v for k, v in idx.items() if not isinstance(v, (list, dict))}
    res["index_keys"] = sorted(idx)
    res["groups"] = []
    for g in idx.get("buildgroups", []):
        bs = g.get("builds", [])
        res["groups"].append({**{k: v for k, v in g.items() if not isinstance(v, (list, dict))}, "n": len(bs),
                              "builds": [{k: b.get(k) for k in ("id", "site", "buildname", "builddate", "builddatefull",
                                                                "builddateelapsed", "expected", "label", "uploadfilecount")}
                                         | {"test": {k: (b.get("test") or {}).get(k) for k in ("pass", "fail", "notrun")}
                                            if isinstance(b.get("test"), dict) else b.get("test"),
                                            "keys": sorted(b)} for b in bs]})
    rows = {}
    for name, filters in {
        "failed": [("status", 61, "Failed")],
        "passed_nlfail": [("status", 61, "Passed"), ("details", 63, "NLFAIL")],
        "any_nlfail": [("details", 63, "NLFAIL")],
        "passed_nml": [("status", 61, "Passed"), ("details", 63, "NML")],
        "any_diff": [("details", 63, "DIFF")],
    }.items():
        try:
            r = query(cd, a.date, filters)
            rows[name] = r
            res["queries"][name] = {"n": len(r), "sample": r[:3]}
            res["details"][name] = collections.Counter(f"{t.get('status')} | {t.get('details')}" for t in r).most_common(30)
        except Exception as e:  # noqa: BLE001
            res["queries"][name] = {"error": str(e)[:300]}
        print(name, res["queries"][name].get("n", res["queries"][name].get("error")), file=sys.stderr)
    picks = []
    for name, want in (("failed", r"DIFF"), ("any_nlfail", r"NLFAIL"), ("passed_nml", r"."), ("failed", r"FIELDLIST|field")):
        for t in rows.get(name, []):
            if re.search(want, str(t.get("details", ""))) and len([p for p in picks if p[0] == name + want]) < 4:
                picks.append((name + want, t))
    seen = set()
    for k, (label, t) in enumerate(picks):
        m = re.search(r"tests?/(\d+)", str(t.get("testDetailsLink", "")))
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        text = cd.test_output(int(m.group(1)))
        head = json.dumps({k2: t.get(k2) for k2 in ("testname", "site", "buildName", "status", "details", "testDetailsLink")})
        (out / "outputs" / f"{k:02d}-{re.sub(r'[^A-Za-z]', '', label)[:20]}.txt").write_text(head + "\n\n" + text)
        for pat in ("Most recent bless", "FIELDLIST", "NLCOMP", "model version found", "BFAIL", "did NOT match",
                    "seem to be DIFFERENT", "namelist"):
            if pat in text:
                res.setdefault("patterns", collections.Counter())[pat] += 1
    # standalone (ctest) builds: tests that fail with no CIME phase in their details.  What does the output
    # hold, and where is the source revision of such a build?
    ct = [t for t in rows.get("failed", []) if not re.search(r"\(\w*(DIFF|FAIL|BUILD|RUN|NLCOMP|TPUT|MEM)", str(t.get("details", "")))
          or re.search(a.ctest, str(t.get("buildName", "")))]
    res["ctest"] = {"n": len(ct), "details": collections.Counter(str(t.get("details")) for t in ct).most_common(10),
                    "builds": collections.Counter(f"{t.get('site')} | {t.get('buildName')}" for t in ct).most_common(30),
                    "names": collections.Counter(re.sub(r"\d+", "N", str(t.get("testname"))) for t in ct).most_common(60)}
    (out / "ctest").mkdir(exist_ok=True)
    picked, per_name = [], collections.Counter()
    ct.sort(key=lambda t: "baseline_cmp" in str(t.get("testname")))  # unit tests first: fewer of them are sampled
    for t in ct:  # a few of each kind of test name, from different builds
        kind = re.sub(r"\d+", "N", str(t.get("testname")))
        if per_name[kind] < (1 if "baseline_cmp" in kind else 4) and len(picked) < 24:
            per_name[kind] += 1
            picked.append(t)
    builds_seen = {}
    for k, t in enumerate(picked):
        m = re.search(r"tests?/(\d+)", str(t.get("testDetailsLink", "")))
        mb = re.search(r"(\d+)", str(t.get("buildSummaryLink", "")))
        if not m:
            continue
        text = cd.test_output(int(m.group(1)))
        full = cd.gql('{ test(id: "%s") { name status details runningTime command startTime '
                      'testMeasurements(first: 40) { edges { node { name type value } } } } }' % m.group(1))
        head = json.dumps({**{k2: t.get(k2) for k2 in ("testname", "site", "buildName", "status", "details", "testDetailsLink",
                                                         "buildSummaryLink", "time", "procTime")}, "gql": full}, default=str)
        (out / "ctest" / f"{k:02d}-{re.sub(r'[^A-Za-z0-9_]', '', str(t.get('testname')))[:60]}.txt").write_text(
            head + "\n\n" + (text if len(text) < 400000 else text[:200000] + "\n...[cut]...\n" + text[-200000:]))
        if mb and mb.group(1) not in builds_seen and len(builds_seen) < 6:
            bid = int(mb.group(1))
            info = {"site": t.get("site"), "buildName": t.get("buildName")}
            info["gql"] = cd.gql('{ build(id: "%d") { name stamp startTime endTime generator command sourceDirectory binaryDirectory '
                                 'buildType osName compilerName compilerVersion configureErrorsCount buildErrorsCount '
                                 'buildWarningsCount failedTestsCount notRunTestsCount passedTestsCount '
                                 'updateStep { revision priorRevision command type status } '
                                 'notes(first: 10) { edges { node { name text } } } '
                                 'files(first: 20) { edges { node { id name size } } } '
                                 'labels(first: 20) { edges { node { text } } } } }' % bid)
            if info["gql"] is None:  # one unknown field fails the whole query: ask for the safe ones
                info["gql"] = cd.gql('{ build(id: "%d") { name stamp startTime updateStep { revision } '
                                     'notes(first: 10) { edges { node { name text } } } '
                                     'files(first: 20) { edges { node { id name size } } } } }' % bid)
            for page in ("buildSummary.php", "viewUpdate.php", "viewNotes.php", "viewConfigure.php"):
                try:
                    d = cd.http.get_json(cd.url(page, buildid=bid))
                    info[page] = json.loads(json.dumps(d, default=str)[:6000]) if len(json.dumps(d, default=str)) <= 6000 \
                        else json.dumps(d, default=str)[:6000]
                except Exception as e:  # noqa: BLE001
                    info[page] = f"error: {str(e)[:200]}"
            for e in (((info.get("gql") or {}).get("build") or {}).get("notes") or {}).get("edges", []):
                if e.get("node", {}).get("text"):
                    e["node"]["text"] = e["node"]["text"][:3000]
            builds_seen[mb.group(1)] = info
    res["ctest"]["build_info"] = builds_seen
    # what CDash keeps of a test that passed (ctest truncates passed output): can the revision be read there?
    res["ctest"]["passed"] = []
    for bid in list(builds_seen)[:2]:
        d = cd.gql('{ build(id: "%s") { tests(first: 400) { edges { node { id name status } } } } }' % bid) or {}
        nodes = [e["node"] for e in ((d.get("build") or {}).get("tests") or {}).get("edges", [])]
        res["ctest"].setdefault("statuses", {})[bid] = collections.Counter(n.get("status") for n in nodes).most_common()
        ok = [n for n in nodes if str(n.get("status")).upper().startswith("PASS")]
        for n in [x for x in ok if "baseline_cmp" in x["name"]][:2] + [x for x in ok if "baseline_cmp" not in x["name"]][:2]:
            text = cd.test_output(int(n["id"]))
            res["ctest"]["passed"].append({"build": bid, "name": n["name"], "len": len(text), "head": text[:2500]})
    (out / "probe.json").write_text(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
