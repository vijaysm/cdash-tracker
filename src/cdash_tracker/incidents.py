"""Incidents: today's failures rolled up by machine and error.

A cause group answers "why and who"; an incident answers "what is broken
where".  One error on one machine is one incident however many builds, tests
and cause groups it touches: a compiler that is killed in every build of a
site is one row, not one per build and history.  The error is the normalized
signature of the log digest (as on the patterns page); without a digest it is
the first error line CDash shows, or the kind of failure.
"""
from __future__ import annotations

import re
from collections import Counter

from .patterns import normalize, signature

KIND_WORDS = {"build": "build failure (no log to read)", "diff": "baseline difference", "nml": "namelist difference",
              "timeout": "time limit", "run": "run failure (no log to read)", "perf": "performance check",
              "unknown": "failure with no error message"}


def incident_key(f: dict, cls: str, sig: str) -> tuple[str, str]:
    """(title, detail) of the incident a failure belongs to.

    Coarser than the signature where the signature carries an accident: a compiler killed for lack of memory
    dies in whichever library it was building, and answers that change on one day change in whichever
    components each test happens to run."""
    m = re.match(r"missing input (.+?) \((download failed: [^)]*)\)", sig)
    if m:  # one full disk or dead server fails every file that had to be fetched
        return f"input data {m.group(2)}", m.group(1)
    if cls == "compiler-killed" or sig.startswith("compiler killed"):
        what = sig.split("building", 1)[1].replace("library", "").strip() if "building" in sig else ""
        return "compiler or linker killed during the build", what
    if cls == "baseline-diff" and f["kind"] in ("diff", "nml"):
        o = f.get("onset") or {}
        day = o.get("day") if o.get("known") else ""
        kind = "namelists differ from the baseline" if f["kind"] == "nml" else "answers differ from the baseline"
        return f"{kind}, {'since ' + day if day else 'since before the history window'}", \
            sig.split(" in ", 1)[1] if " in " in sig else ""
    return sig, ""


def signature_of(f: dict) -> tuple[str, str]:
    """(error class, signature) of one failure."""
    if f.get("digest") and f.get("digest_class") not in (None, "unknown"):
        return f["digest_class"], signature({"class": f["digest_class"], "digest": f["digest"]})
    if f["kind"] in ("diff", "nml"):
        bl = f.get("baseline") or {}
        if bl.get("no_baseline"):
            return "no-baseline", "no baseline for this test"
        if bl.get("fieldlist_only"):
            return "baseline-diff", "only the list of output fields differs from the baseline"
        comps = sorted({w.split(".")[0] for w in (bl.get("files_differing") or [])})
        return "baseline-diff", KIND_WORDS[f["kind"]] + (" in " + ", ".join(comps) if comps else "")
    line = (f.get("error") or {}).get("line") or ""
    if line:
        return (f.get("error") or {}).get("class") or f["kind"], normalize(line)
    return f["kind"], KIND_WORDS.get(f["kind"], f["kind"])


def build_incidents(res: dict) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for i, f in enumerate(res["failures"]):
        if f["category"] == "fixed":
            continue
        cls, sig = signature_of(f)
        f["signature"] = sig
        if cls == "compare-fail" and f["kind"] in ("diff", "nml"):
            cls = "baseline-diff"
        title, detail = incident_key(f, cls, sig)
        g = groups.setdefault((f["site"], title), {
            "site": f["site"], "signature": title, "detail": Counter(), "classes": Counter(), "members": [], "builds": Counter(),
            "tests": set(), "causes": Counter(), "named": Counter(), "candidates": Counter(), "new": 0, "carried": 0,
            "since": "9999", "known": True, "streak": 0})
        g["members"].append(i)
        if detail:
            g["detail"][detail] += 1
        g["classes"][cls] += 1
        g["builds"][f["buildname"]] += 1
        g["tests"].add(f["test"])
        c, a, o = f.get("cause") or {}, f.get("attribution") or {}, f.get("onset") or {}
        g["causes"][c.get("label") or c.get("type") or "unexplained"] += 1
        for cid in (c.get("ids") if c.get("ids") is not None else a.get("ids") or [])[:3]:
            (g["named"] if a.get("status") == "named" or c.get("type") == "expected" else g["candidates"])[cid] += 1
        g["new"] += f["category"] == "new"
        g["carried"] += bool(f.get("stale_days"))
        g["streak"] = max(g["streak"], f.get("streak") or 0)
        if o.get("known") and o.get("day"):
            g["since"] = min(g["since"], o["day"])
        else:
            g["known"] = False  # at least one member was failing before the history window
    out = []
    for g in groups.values():
        out.append({
            "site": g["site"], "signature": g["signature"], "detail": dict(g["detail"].most_common(8)), "class": g["classes"].most_common(1)[0][0],
            "n": len(g["members"]), "n_tests": len(g["tests"]), "builds": dict(g["builds"].most_common()),
            "causes": dict(g["causes"].most_common()), "named": dict(g["named"].most_common(4)),
            "candidates": dict(g["candidates"].most_common(4)), "new": g["new"], "carried": g["carried"],
            "since": g["since"] if g["since"] != "9999" else "", "known": g["known"], "streak": g["streak"],
            "members": g["members"],
        })
    out.sort(key=lambda g: (-g["new"], -g["n"], g["site"]))
    for k, g in enumerate(out):
        for i in g["members"]:
            res["failures"][i]["incident"] = k
    return out
