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
    (out / "probe.json").write_text(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
