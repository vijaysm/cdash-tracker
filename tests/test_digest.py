import gzip
import io
import tarfile

from cdash_tracker.digest import build_errors, classify, digest_tarball, render, run_errors


def test_make_j_finds_first_error_not_tail():
    log = "\n".join(
        ["[ 10%] Building Fortran object a.F90.o"] * 50
        + ["/src/b.F90(7): error #6404: This name does not have a type.   [X]",
           "make[2]: *** [CMakeFiles/atm.dir/b.F90.o] Error 1"]
        + ["[ 20%] Building Fortran object c.F90.o"] * 500 + ["make: *** [all] Error 2"])
    errs = build_errors(log)
    assert "error #6404" in errs[0]["messages"][0] and "b.F90.o" in errs[0]["target"]


def test_ninja_failed_block_drops_compile_command():
    log = ("[1/9] python3 /t/e3sm_compile_wrap CC -c a.cpp\nFAILED: [code=2] x/field_sync.cpp.o \n"
           "python3 /t/e3sm_compile_wrap /opt/CC -DLOTS -c field_sync.cpp\n"
           "nvc++-Fatal-/opt/nvidia/bin/tools/nvcpfe TERMINATED by signal 9\n[2/9] python3 x\n")
    errs = build_errors(log)
    assert errs[0]["target"].endswith("field_sync.cpp.o") and errs[0]["messages"] == [
        "nvc++-Fatal-/opt/nvidia/bin/tools/nvcpfe TERMINATED by signal 9"]
    assert classify(errs[0]["messages"], build=True) == "compiler-killed"


def test_rank_storm_folds_and_first_error_wins():
    lines = ["   7: ENDRUN: ERROR in BalanceCheckMod.F90 at line 794", "   7: e3sm.exe 0000000000AB12 colwaterbal 794 BalanceCheckMod.F90"]
    lines += [f"{r:4d}: forrtl: error (78): process killed (SIGTERM)" for r in range(500)]
    lines += [f"{r:4d}: forrtl: severe (174): SIGSEGV, segmentation fault occurred" for r in range(300)]
    r = run_errors("\n".join(lines))
    assert "BalanceCheckMod" in r["errors"][0]["text"][0] and r["secondary"] == 500
    assert r["errors"][1]["count"] == 300 and classify([t for e in r["errors"] for t in e["text"]]) == "segfault"


def test_digest_tarball_reads_only_failed_cases_and_plain_logs():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        def add(name, data):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        add("b_logs/T1.ne4_ne4.F2010.m_c_CASEDIR_logs/TestStatus.log",
            b"2026-01-01 00:00:00: RUN FAILED for test 'T1'.\nOutput: Model mpaso missing file ic = '/d/ic.20261118.nc'\nERROR: Could not find all inputdata on any server\n")
        add("b_logs/T2.ne4_ne4.F2010.m_c_RUNDIR_logs/e3sm.log.1", b"   0: ENDRUN: ERROR\n")
        add("b_logs/T1.ne4_ne4.F2010.m_c_EXEROOT_logs/e3sm.bldlog.1.gz", gzip.compress(b"error: ignored, step passed"))
    d = digest_tarball(io.BytesIO(buf.getvalue()), {"T1.ne4_ne4.F2010.m_c"})
    assert set(d) == {"T1.ne4_ne4.F2010.m_c"}
    v = d["T1.ne4_ne4.F2010.m_c"]
    assert v["class"] == "missing-input" and v["missing"] == ["ic.20261118.nc"] and not v["build"]
    assert "missing file" in render(v)


def test_model_version_read_from_first_component_log():
    from cdash_tracker.digest import find_model_version

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in (("b/T_CASEDIR_logs/TestStatus.log", b"x"),
                           ("b/T_RUNDIR_logs/lnd.log.1.gz", gzip.compress(b"  model_version         = 8bfbb6c6bb \n"))):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    assert find_model_version(io.BytesIO(buf.getvalue())) == "8bfbb6c6bb"
