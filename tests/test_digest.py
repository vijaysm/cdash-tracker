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


# Failure forms found in the E3SM archives of Dec 4-6 2026 that earlier digests missed.
from cdash_tracker.digest import python_exception, status_findings, run_errors, classify, last_init


def test_python_traceback_reports_the_exception_and_raising_frame():
    log = ('2026-12-03 21:25:01: MODEL_BUILD FAILED for test \'X\'.\nTraceback (most recent call last):\n'
           '  File "/p/E3SM/cime/CIME/build.py", line 979, in _create_build_metadata_for_component\n'
           '    cmake_args = buildlib.buildlib(bldroot, libroot, case)\n'
           '  File "/p/E3SM/components/omega/cime_config/buildlib_cmake", line 25, in buildlib\n'
           '    metis_root = os.environ["METIS_ROOT"]\n  File "<frozen os>", line 717, in __getitem__\n'
           "KeyError: 'METIS_ROOT'\n")
    assert python_exception(log) == "KeyError: 'METIS_ROOT' (raised in buildlib at buildlib_cmake:25)"
    assert classify([python_exception(log)], build=True) == "python-error"


def test_statistical_memleak_and_testmod_findings():
    ks = ("Statistical Test: Kolmogorov-Smirnov\nMax Failed Variables: 0\nVariables to Test: 81\n"
          "TEST RESULTS SUMMARY\nVariables Passed: 57 (77.0%)\nVariables Failed: 17 (23.0%)\nFAILED VARIABLES (detailed)\n\n"
          "qc_vert_avg:\n  Result: p=8.2e-07 < alpha=0.01\n")
    phase, lines, cls = status_findings(ks)
    assert (phase, cls) == ("STATISTICAL COMPARE", "statistical-diff")
    assert lines[0].startswith("ensemble statistical test (Kolmogorov-Smirnov) failed: 17 of 81 variables differ")
    assert "qc_vert_avg" in lines[0]
    assert status_findings(ks.replace("Variables Failed: 17", "Variables Failed: 0"))[2] == ""
    leak = "2026-12-05 09:12:54: memleak detected, memory went from 497.780000 to 628.160000 in 4 years, 11 months, 29 days\n"
    assert status_findings(leak)[0::2] == ("MEMLEAK", "memory-leak")
    assert status_findings("2026-12-01 19:10:52: Could not locate testmod 'condidiag_dcape'\n")[0::2] == \
        ("CREATE_NEWCASE", "test-config")
    run = "2026-12-04 10:11:26: ERROR: RUN FAIL: Command 'mpiexec --label -np 51 /x/e3sm.exe >> e3sm.log 2>&1 ' failed\n"
    assert status_findings(run) == ("RUN", ["ERROR: RUN FAIL: command 'mpiexec ...' failed"], "")


def test_silent_failure_names_quiet_ranks_and_where_the_others_waited():
    frames = ("Image              PC                Routine            Line        Source\n"
              "libc.so.6          000014CF835C9A57  __sched_yield         Unknown  Unknown\n"
              "e3sm.exe           00000000004F9FDE  component_exch_mo        1489  cplcomp_exchange_mod.F90\n"
              "e3sm.exe           00000000004BAF7C  cime_run_atm_recv        4223  cime_comp_mod.F90\n")
    log = "".join(f"host {r}: starting\n" for r in range(6)) + \
          "".join(f"host {r}: forrtl: error (78): process killed (SIGTERM)\n" + frames for r in range(4, 8))
    r = run_errors(log)
    (e,) = r["errors"]
    assert e["text"][0] == ("no rank reported an error: 4 ranks were killed (SIGTERM) while in component_exch_mo "
                            "(cplcomp_exchange_mod.F90:1489) < cime_run_atm_recv (cime_comp_mod.F90:4223); "
                            "ranks 0-3 stopped without a message")
    assert classify(e["text"]) == "silent-failure"


def test_mpirun_signal_9_and_init_stage():
    log = ("Primary job  terminated normally, but 1 process returned\n"
           "mpirun noticed that process rank 0 with PID 0 on node i001 exited on signal 9 (Killed).\n")
    r = run_errors(log)
    assert classify([t for e in r["errors"] for t in e["text"]]) == "process-killed"
    assert last_init("(component_init_cc:mct) : Initialize component ocn\n(component_init_cc:mct) : Initialize component ice\n") == "ice"
    assert last_init("tStamp_write: model date =   00010102\n") == ""


def test_missing_baselines_and_killed_jobs():
    nodir = "master: ERROR BFAIL baseline directory '/b/master/ERS.T62' does not exist\n"
    assert status_findings(nodir)[0::2] == ("BASELINE", "no-baseline")
    files = ("  comparing model 'elm'\n    no hist files found for model elm\n  comparing model 'cpl'\n"
             "    File 'x.cpl.hi.nc' had no compare counterpart in '/b'\nmaster: ERROR BFAIL some baseline files were missing\n")
    ph, lines, cls = status_findings(files)
    assert cls == "no-baseline" and lines[0].startswith("baseline files are missing for: cpl ")
    ph, lines, cls = status_findings("2026-12-03 15:45:09: ERROR: Job killed due to receiving signal 15 (SIGTERM)\n")
    assert (ph, cls) == ("RUN", "time-limit") and "SIGTERM" in lines[0]
    r = run_errors("145/179 Test #145: theta-f1 ....   Passed   22.58 sec\n"
                   "146/179 Test #146: theta-f2 ....***Failed   78.76 sec\n")
    assert r["errors"] and "***Failed" in r["errors"][0]["text"][0]


# Triage rules learned from E3SM-Project/automation's EAMxx report.
from cdash_tracker.digest import abort_reason, warning_flood, compare_failure, earlier_error, atm_progress


def test_abort_reason_is_the_aborting_ranks_last_error_line():
    log = ("3: step 10 ok\n5: Error! Negative layer thickness in column 12\n3: step 11 ok\n5: Backtrace:\n"
           "5: application called MPI_Abort(MPI_COMM_WORLD, 1) - process 5\n3: forrtl: error (78): process killed (SIGTERM)\n")
    r = run_errors(log)
    assert r["errors"][0]["text"][0].startswith("Error! Negative layer thickness in column 12")
    assert "aborting rank" in r["errors"][0]["text"][0]
    assert abort_reason("0: fine\n0: application called MPI_Abort(c, 1) - process 0".splitlines()) is None


def test_warning_flood_and_progress():
    lines = [f"7: WARNING: negative qv at column {i}, clipping" for i in range(150)] + ["7: step done"]
    n, example = warning_flood(lines)
    assert n == 150 and example.startswith("WARNING: negative qv")
    assert warning_flood(lines[:20]) is None
    assert atm_progress("Atmosphere step = 3\n  model end-of-step timestamp: 0001-01-01 01:30:00\nAtmosphere step = 4\n") \
        == "atmosphere step 4 (model time 0001-01-01 01:30:00)"


def test_in_test_comparison_failures_say_what_they_mean():
    text = "x\n          of which     12 had non-zero differences\n          of which      0 had non-zero differences\n"
    assert compare_failure("ERS_Ld3.ne30.WCYCL1850.m_c", "COMPARE_base_rest", text) == \
        "the restarted run does not match the continuous run (COMPARE_base_rest): 12 fields differ"
    assert compare_failure("PEM_Ln5.T62.G.m_c", "COMPARE_base_modpes", "") == \
        "results change with the MPI task count (COMPARE_base_modpes)"
    assert classify(["results change with OpenMP threading (COMPARE_base_single_thread)"]) == "compare-fail"


def test_machine_problem_classes_and_earlier_errors():
    assert classify(["OSError: [Errno 122] Disk quota exceeded"]) == "disk-full"
    assert classify(["cp: cannot stat x: Stale file handle"]) == "filesystem"
    assert classify(["Lmod has detected the following error: These module(s) exist but cannot be loaded"]) == "module-error"
    assert classify(["MPIDI_OFI_handle_cq_error(1067): OFI poll failed"]) == "mpi-network"
    assert classify(["Model mpaso missing file mesh = '/d/ocean.nc'", "Disk quota exceeded"]) == "missing-input"
    st = ("2026: ERROR: Could not download file ocean.nc from server\n2026: ERROR: Could not find all inputdata on any server\n"
          "2026: ERROR: RUN FAIL: Command 'x' failed\n")
    assert earlier_error(st) == "Could not download file ocean.nc from server"
    assert status_findings("2026: SETUP failed in phase 'SETUP' with exception 'No such machine: foo'\n")[1][0] == \
        "SETUP raised an exception: No such machine: foo"
