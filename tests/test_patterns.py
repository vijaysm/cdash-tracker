"""Error signatures group the same error across machines, compilers, ranks and days."""
from cdash_tracker.patterns import build_patterns, normalize, signature


def row(digest, cls, date="2026-12-05", site="m1", test="T1", **kw):
    return {"date": date, "site": site, "build": "b", "test": test, "class": cls, "digest": digest, **kw}


def test_compiler_killed_groups_by_library_across_compilers():
    gnu = ("failed phase: MODEL_BUILD; class: compiler-killed\n"
           "[e3sm.bldlog.261203-031505] FAILED [code=1] eamxx/src/share/field/CMakeFiles/eamxx_field.dir/field_sync.cpp.o\n"
           "    g++-14: fatal error: Killed signal terminated program cc1plus")
    nv = ("failed phase: MODEL_BUILD; class: compiler-killed\n"
          "[e3sm.bldlog.261130-122254] FAILED [code=2] eamxx/src/share/field/CMakeFiles/eamxx_field.dir/field.cpp.o\n"
          "    nvc++-Fatal-/opt/nvidia/hpc_sdk/Linux_x86_64/25.9/compilers/bin/tools/nvcpfe TERMINATED by signal 9")
    assert signature(row(gnu, "compiler-killed")) == signature(row(nv, "compiler-killed")) \
        == "compiler killed building library eamxx_field"


def test_missing_header_is_one_error_whatever_includes_it():
    def dg(src, path):
        return ("failed phase: MODEL_BUILD; class: compile-error\n"
                f"[e3sm.bldlog.1] FAILED gmake[2]: *** [cmake/iac/CMakeFiles/iac.dir/build.make:657: cmake/iac/CMakeFiles/iac.dir/{src}.o] Error 1\n"
                f"    {path}/util/base/include/auto_file.h:48:10: fatal error: 'boost/iostreams/filtering_stream.hpp' file not found")
    a = signature(row(dg("x/GCAM_E3SM_interface.cpp", "/lus/flare/E3SM"), "compile-error"))
    b = signature(row(dg("y/aspatial_data.cpp", "/lus/eagle/other/E3SM"), "compile-error"))
    assert a == b == "auto_file.h:48: fatal error: boost/iostreams/filtering_stream.hpp not found"


def test_run_abort_skips_abort_machinery_and_merges_variants():
    intel = ("failed phase: RUN; class: model-abort\n"
             "[e3sm.log.62470074.261203-033232:16876] ENDRUN: | ERROR in BalanceCheckMod.F90 at line 794\n"
             "[e3sm.log.62470074.261203-033232:16884] ERROR: Unknown error submitted to shr_abort_abort. | x\n"
             "  traceback:\n    e3sm.exe 00000000042842C5 shr_abort_backtra 114 shr_abort_mod.F90\n"
             "    e3sm.exe 00000000015F3012 colwaterbalancech 794 BalanceCheckMod.F90\n")
    gnu = ("failed phase: RUN; class: model-abort\n"
           "[e3sm.log.7892341.261127-075132:1296] ENDRUN:ERROR in /lus/eagle/E3SM/components/elm/src/biogeophys/BalanceCheckMod.F90 at line 794 | ERROR: Unknown error submitted to shr_abort_abort.\n"
           "  traceback:\n    #0 0x148df4ae725e in ???\n")
    assert signature(row(intel, "model-abort")) == signature(row(gnu, "floating-point")) \
        == "ERROR in BalanceCheckMod.F90 at line 794"


def test_crash_signature_names_top_real_frame():
    dg = ("failed phase: RUN; class: floating-point\n"
          "[e3sm.log.1:5] forrtl: error (73): floating divide by zero | Image PC Routine Line Source\n"
          "  traceback:\n    e3sm.exe 00000000041F88C5 mpas_sphere_angle 74 mpas_geometry_utils.f90\n")
    assert signature(row(dg, "floating-point")) == \
        "forrtl: error (73): floating divide by zero in mpas_sphere_angle (mpas_geometry_utils.f90:74)"


def test_diff_time_limit_and_missing_input():
    assert signature(row("failed phase: BASELINE COMPARE; class: baseline-diff\nbaseline mismatch in: mali, cpl",
                         "baseline-diff")) == "baseline mismatch in cpl, mali"
    tl = ("failed phase: RUN; class: time-limit\n[e3sm.log.1:5] slurmstepd: error: *** STEP 1.0 CANCELLED DUE TO TIME LIMIT ***\n"
          "[e3sm.log.1:9] (x7) forrtl: severe (174): SIGSEGV, segmentation fault occurred")
    assert signature(row(tl, "time-limit")) == "job hit its time limit after segfault"
    mi = ("failed phase: RUN; class: missing-input\n[TestStatus.log] Model mpaso missing file ic = "
          "'/lus/flare/data/ocn/mpas-o/EC30/ocean.EC30to60E2r2.20261118.nc'")
    assert signature(row(mi, "missing-input")) == "missing input ocean.EC30to60E2r2.20261118.nc"


def test_normalize_strips_varying_parts():
    assert normalize("MPICH ERROR [Rank 532] [job id 62470074.0] at 0xdab79d0 on nid005420") == \
        "MPICH ERROR [rank N] [job id N] at 0x? on NODE"


def test_build_patterns_counts_days_and_labels():
    diff = "failed phase: BASELINE COMPARE; class: baseline-diff\nbaseline mismatch in: cpl"
    rows = [row(diff, "baseline-diff", date="2026-12-04", site="a", attribution={"status": "named", "ids": ["#1"]}),
            row(diff, "baseline-diff", date="2026-12-05", site="b", test="T2",
                attribution={"status": "candidates", "ids": ["#2", "#3"]})]
    (p,) = build_patterns(["2026-12-04", "2026-12-05"], rows)
    assert p["days_seen"] == 2 and p["in_latest"] and not p["new"] and p["n_tests"] == 2
    assert p["labelled"] == 1 and p["named"] == {"#1": 1} and set(p["candidates"]) == {"#2", "#3"}


def test_signatures_of_newer_classes():
    py = "failed phase: TEST SCRIPT; class: python-error\n[TestStatus.log] FileNotFoundError: Missing scream output in ...045350/run or ...perturb (raised in run_stats_comparison at rcs_stats.py:784)"
    assert signature(row(py, "python-error")) == \
        "FileNotFoundError: Missing scream output (raised in run_stats_comparison at rcs_stats.py:784)"
    silent = ("failed phase: RUN; class: silent-failure\n[TestStatus.log] ERROR: RUN FAIL: command 'mpiexec ...' failed\n"
              "[e3sm.log.1:490] no rank reported an error: 39 ranks were killed (SIGTERM) while in component_exch_mo "
              "(cplcomp_exchange_mod.F90:1489); ranks 0-11 stopped without a message")
    assert signature(row(silent, "silent-failure")) == ("ranks stopped without an error message; the others were killed "
                                                       "while in component_exch_mo (cplcomp_exchange_mod.F90:1489)")
    killed = ("failed phase: RUN; class: process-killed\n[e3sm.log.1:112] mpirun noticed that process rank 0 exited on "
              "signal 9 (Killed).\nstopped while the coupler was initializing: ice")
    assert signature(row(killed, "process-killed")) == "a process was killed (signal 9) while initializing ice"
