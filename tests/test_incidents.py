"""Incidents: one row per machine and error; log order decides the class of a run failure."""
from cdash_tracker.digest import classify_run, run_errors
from cdash_tracker.incidents import build_incidents


def F(test, site, build, kind="build", digest="", cls=None, cause="resource", **kw):
    return {"test": test, "site": site, "buildname": build, "kind": kind, "category": "persist", "digest": digest,
            "digest_class": cls, "cause": {"type": cause, "label": cause}, "attribution": {"status": "none", "ids": []},
            "onset": {"known": True, "day": "2026-12-05"}, **kw}


def test_one_error_on_one_machine_is_one_incident():
    gnu = ("failed phase: MODEL_BUILD; class: compiler-killed\n[bldlog] FAILED [code=1] x/CMakeFiles/eamxx_field.dir/a.cpp.o\n"
           "    g++-14: fatal error: Killed signal terminated program cc1plus")
    nv = gnu.replace("a.cpp.o", "b.cpp.o").replace("g++-14: fatal error: Killed signal terminated program cc1plus",
                                                    "nvc++-Fatal-nvcpfe TERMINATED by signal 9")
    res = {"failures": [
        F("T1", "pm-cpu", "dev_gnu", digest=gnu, cls="compiler-killed", cause="resource"),
        F("T2", "pm-cpu", "dev_nvidia", digest=nv, cls="compiler-killed", cause="preexisting",
          onset={"known": False, "day": ""}),
        F("T3", "pm-cpu", "integ_intel", digest=gnu, cls="compiler-killed", cause="machine", category="new"),
        F("T1", "chrysalis", "dev_gnu", digest=gnu, cls="compiler-killed"),
        F("D1", "pm-cpu", "integ_intel", kind="diff", cause="expected", attribution={"status": "named", "ids": ["#9"]}),
        F("old", "pm-cpu", "integ_intel", category="fixed"),
    ]}
    inc = build_incidents(res)
    assert [(g["site"], g["n"]) for g in inc] == [("pm-cpu", 3), ("chrysalis", 1), ("pm-cpu", 1)]
    g = inc[0]
    assert g["signature"] == "compiler or linker killed during the build" and g["class"] == "compiler-killed"
    assert g["detail"] == {"eamxx_field": 3}
    assert g["new"] == 1 and not g["known"] and g["since"] == "2026-12-05"
    assert g["causes"] == {"resource": 1, "preexisting": 1, "machine": 1} and len(g["builds"]) == 3
    assert inc[2]["signature"] == "answers differ from the baseline, since 2026-12-05" and inc[2]["named"] == {"#9": 1}
    assert res["failures"][0]["incident"] == 0 and "incident" not in res["failures"][5]


def test_follow_on_errors_do_not_name_the_failure():
    log = ("732: ENDRUN:\n732: ERROR in BalanceCheckMod.F90 at line 794\n"
           + "".join(f"{r}: MPIDI_OFI_handle_cq_error(979): OFI poll failed (PTLTE_NOT_FOUND)\n" for r in (532, 458)))
    assert classify_run(run_errors(log)["errors"]) == ("model-abort", "other ranks then reported MPI errors")
    # a crash, then the job sat until its time limit: the crash is the failure
    log = ("12: forrtl: severe (174): SIGSEGV, segmentation fault occurred\n"
           "slurmstepd: error: *** STEP 1.0 CANCELLED AT 2026 DUE TO TIME LIMIT ***\n")
    assert classify_run(run_errors(log)["errors"]) == ("segfault", "the job then ran into its time limit")
    # nothing before the cancel line: a time limit
    assert classify_run(run_errors("slurmstepd: error: *** JOB 5 CANCELLED DUE TO TIME LIMIT ***\n")["errors"])[0] == "time-limit"
    # a generic abort refined by a later specific error
    log = "0: ERROR: aborting\n0: forrtl: error (73): floating divide by zero\n"
    assert classify_run(run_errors(log)["errors"])[0] == "floating-point"


def test_rank_context_before_the_first_error():
    log = ("7: nstep = 12\n8: unrelated\n7: errh2o = 1.2e-3\n7: column index = 3253188\n7: ENDRUN:\n7: ERROR in X.F90 at line 5\n")
    r = run_errors(log)
    assert r["before"] == ["nstep = 12", "errh2o = 1.2e-3", "column index = 3253188"]


def test_one_full_disk_is_one_incident():
    res = {"failures": [F(f"T{i}", "aurora", "dev", kind="run", cls="missing-input", cause="input",
                          digest=f"failed phase: RUN; class: missing-input\n[TestStatus.log] Model mpaso missing file mesh = "
                                 f"'/data/ocn/ocean.{i}.nc'\n[TestStatus.log] Cannot write to '/data/ocn/ocean.{i}.nc.tmp' "
                                 "(Disk quota exceeded).") for i in range(3)]}
    inc = build_incidents(res)
    assert len(inc) == 1 and inc[0]["n"] == 3 and inc[0]["signature"].startswith("input data download failed")
    assert len(inc[0]["detail"]) == 3
