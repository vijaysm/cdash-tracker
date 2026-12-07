"""The cause rules tightened after reviewing Claude's disagreements (Dec 7 2026)."""
import copy

from cdash_tracker.core import analyze_causes
from cdash_tracker.digest import classify
from cdash_tracker.profile import Profile

PROFILE = Profile.load("e3sm")
DAYS = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06", "2026-12-07"]


def change(cid, author="a"):
    return {"id": cid, "author": author, "branch": "", "title": f"change {cid}", "labels": [], "url": ""}


def fail(test, kind="run", day="2026-12-05", good="2026-12-04", timeline="PPPPPFFF", recur=0, build=0,
         site="chrysalis", suspects=(), att=None, error=None, rng="r1", known=True, diff_models=()):
    return {"test": test, "norm": test, "site": site, "buildname": "e3sm_next_intel", "build": build, "kind": kind,
            "category": "persistent", "timeline": timeline, "range": rng, "hint": "", "log_path": "", "missing": [],
            "diff_models": list(diff_models), "error": error,
            "onset": {"known": known, "day": day if known else "", "good_day": good if known else "",
                      "recurrences": recur, "reported_before": True},
            "suspects": [dict({"score": 3.0, "why": ["touches the component"], "against": [], "tags": set(),
                               "declared": False, "contradicted": False}, **s) for s in suspects],
            "attribution": att or {"status": "none", "ids": [], "confidence": "", "reason": ""}}


def report(fails, n_tests=10, changes=("#1", "#2")):
    return {"builds": [{"cur": {"fail": len(fails), "pass": n_tests - len(fails), "notrun": 0}}],
            "changes": {c: change(c) for c in changes}, "failures": fails,
            "ranges": {"r1": {"id": "r1", "changes": list(changes), "method": "revisions"}},
            "meta": {"days": DAYS}}


def causes(res):
    analyze_causes(res, PROFILE)
    return {f["test"]: f["cause"] for f in res["failures"]}


def test_whole_build_of_baseline_diffs_points_to_declared_changes_not_the_machine():
    sus = [{"id": "#1", "declared": True}]
    fs = [fail(f"T{i}", kind="diff", suspects=sus, diff_models=["cpl", "scream"],
               att={"status": "candidates", "ids": ["#1", "#2"], "confidence": "", "reason": ""}) for i in range(6)]
    c = causes(report(fs))
    assert {x["type"] for x in c.values()} == {"expected"}
    assert c["T0"]["ids"] == ["#1"] and "baseline differences (in cpl, scream)" in c["T0"]["why"]
    # without a declared change: a suspected code change, still not the machine
    c = causes(report([fail(f"T{i}", kind="diff") for i in range(6)]))
    assert {x["type"] for x in c.values()} == {"suspected"} and "regenerated" in c["T0"]["why"]
    # whole-build crashes on one site stay a machine problem
    c = causes(report([fail(f"T{i}", kind="run") for i in range(6)]))
    assert {x["type"] for x in c.values()} == {"machine"}


def test_missing_header_is_a_build_dependency_not_input_data():
    line = "auto_file.h:48:10: fatal error: 'boost/iostreams/filtering_stream.hpp' file not found"
    assert classify([line], build=True) == "missing-dependency"
    assert classify(["ERROR: missing file ocean.nc"], build=False) == "missing-input"
    err = {"class": "dependency", "line": line, "others": {"input": line}}
    c = causes(report([fail("GCAM", kind="build", error=err, known=False, timeline="FFFFFFFF")]))
    assert c["GCAM"]["type"] == "machine" and "dependency" in c["GCAM"]["why"]
    # a candidate in the range (e.g. a change that adds the include) keeps the normal attribution path
    att = {"status": "candidates", "ids": ["#1"], "confidence": "", "reason": ""}
    c = causes(report([fail("GCAM", kind="build", error=err, suspects=[{"id": "#1"}], att=att)]))
    assert c["GCAM"]["type"] == "suspected"


def test_one_pass_inside_a_long_failure_is_not_intermittent():
    c = causes(report([fail("ELM", timeline="FFPFFFFF", day="2026-12-03", good="2026-12-02", recur=1)]))
    assert c["ELM"]["type"] == "preexisting" and "does not make it flaky" in c["ELM"]["why"]
    c = causes(report([fail("FLAKY", timeline="PPFPPPPF", day="2026-12-07", good="2026-12-06", recur=1)]))
    assert c["FLAKY"]["type"] == "intermittent"
    # a three-day failure after an earlier blip is a new failure, attributed normally
    att = {"status": "candidates", "ids": ["#1"], "confidence": "", "reason": ""}
    c = causes(report([fail("OCN", timeline="FFPPPFFF", recur=1, suspects=[{"id": "#1"}], att=att)]))
    assert c["OCN"]["type"] == "suspected"
    # build failures and diffs are deterministic: never intermittent
    c = causes(report([fail("BLD", kind="build", timeline="PPPPPFPF", day="2026-12-07", good="2026-12-06", recur=1)]))
    assert c["BLD"]["type"] != "intermittent"


def test_failing_elsewhere_before_the_window_does_not_hide_a_new_onset_here():
    old = [fail("PEM", site=s, known=False, timeline="FFFFFFFF") for s in ("mappy", "pm-cpu")]
    att = {"status": "candidates", "ids": ["#1"], "confidence": "", "reason": ""}
    new = fail("PEM", site="aurora", suspects=[{"id": "#1"}], att=att)
    c = {f["site"]: f["cause"] for f in (lambda r: (analyze_causes(r, PROFILE), r)[1])(report(old + [new]))["failures"]}
    assert c["aurora"]["type"] == "suspected" and "already failing before the window on mappy, pm-cpu" in c["aurora"]["why"]
    # with no candidate in its own range, it is still the known failure
    new2 = fail("PEM", site="aurora")
    c = {f["site"]: f["cause"] for f in (lambda r: (analyze_causes(r, PROFILE), r)[1])(report(copy.deepcopy(old) + [new2]))["failures"]}
    assert c["aurora"]["type"] == "preexisting"


def test_a_killed_compiler_is_a_resource_problem_even_when_a_change_edits_the_file():
    assert classify(["nvcc error : '\"$CICC_PATH/cicc\"' died due to signal 9 (Kill signal)"], build=True) == "compiler-killed"
    err = {"class": "resource", "line": "gfortran-14: fatal error: Killed signal terminated program f951", "others": {}}
    att = {"status": "named", "ids": ["#1"], "confidence": "high", "reason": ""}
    c = causes(report([fail("OCN", kind="build", error=err, suspects=[{"id": "#1", "tags": {"log"}}], att=att)]))
    assert c["OCN"]["type"] == "resource" and "could have made it heavier: #1" in c["OCN"]["why"]
