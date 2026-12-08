"""Tests run directly by ctest (unit tests, baseline comparisons): read from their CDash output."""
import mock_server
from cdash_tracker import baseline, ctest

S = "e" * 40
CPRNC = f"""Command
  '/ci/build/externals/cprnc/cprnc /ci/build/tests/p3/p3_out.nc /baselines/ghci-gnu/release/data/p3_out.nc'
reported differences between the files. Here's the output from cprnc:

 file 1=/ci/build/tests/p3/p3_out.nc
 file 2=/baselines/ghci-gnu/release/data/p3_out.nc
 Attribute git_version from file1: {mock_server.B}
  does not match that found on file2: {S}
 Attribute history from file1: created on Thu Dec  3 06:05:00 2026
  does not match that found on file2: created on Wed Dec  2 18:00:00 2026
 RMS qv                               1.1076E-02            NORMALIZED  5.1700E-01
 RMS T_mid                            5.9094E+00            NORMALIZED  1.7573E-02
SUMMARY of cprnc:
 A total number of    128 fields were compared
          of which     53 had non-zero differences
  diff_test: the two files seem to be DIFFERENT
CMake Error at /ci/build/bin/CprncTest.cmake:47 (message):
  Aborting.
"""
CATCH = """RUN: OMP_PLACES=threads ./shoc_new_tests --args -c -b /baselines/ghci-gnu/release/data
FROM: /ci/E3SM/components/eamxx/ctest-build/ghci-gnu/release/src/physics/shoc/tests
Starting catch session on rank 0 out of 1
-------------------------------------------------------------------------------
\x1b[0mshoc_new_bfb
-------------------------------------------------------------------------------
\x1b[0;37m/ci/E3SM/components/eamxx/src/physics/shoc/tests/shoc_new_tests.cpp:143: \x1b[0m\x1b[1;31mFAILED:
\x1b[0mdue to unexpected exception with message:
  Missing baselines: /baselines/ghci-gnu/release/
  data/shoc_new_bfb

FAILED CONDITION: 'm_ifile.good()'

BACKTRACE:
  /ci/E3SM/components/eamxx/src/share/physics/physics_test_data.hpp:509

===============================================================================
test cases:     4 |     3 passed | 1 failed
assertions: 15909 | 15908 passed | 1 failed
"""


def test_file_comparison_gives_both_revisions_and_the_differing_fields():
    b = baseline.parse(CPRNC)
    assert b["model_version"] == mock_server.B and b["bless_sha"] == S
    assert (b["bless_date"], b["bless_time"]) == ("2026-12-02", "18:00:00")
    assert b["fields_differing"] == 53 and b["worst_fields"][0]["var"] == "qv"
    d = ctest.digest(CPRNC)
    assert d["class"] == "baseline-diff" and "53 of 128 fields differ" in d["lines"][0]
    assert "tested revision bbbbbbbbbb, baseline written at revision eeeeeeeeee" in ctest.render(d)


def test_unit_test_report_names_the_assertion_the_missing_baseline_and_the_code_under_test():
    d = ctest.digest(CATCH)
    assert d["class"] == "no-baseline" and d["missing_baselines"] == ["shoc_new_bfb"]
    assert d["lines"][0].startswith("shoc_new_tests.cpp:143: exception: Missing baselines: /baselines/ghci-gnu/release/data/shoc_new_bfb")
    assert d["test_dirs"] == ["src/physics/shoc"] and "physics_test_data.hpp" in d["sources"]
    assert "1 of 4 test cases failed" in d["lines"]
    crash = ctest.digest("terminate called after throwing an instance of 'std::runtime_error'\n  what():  FPE Intercepted\n"
                         "/ci/x/tests/core/debug_tools_tests.cpp:176: FAILED:\n  {Unknown expression after the reported line}\n"
                         "due to a fatal error condition:\n  SIGABRT - Abort (abnormal termination) signal\n")
    assert crash["class"] == "floating-point" and "uncaught std::runtime_error: FPE Intercepted" in crash["lines"]
    assert ctest.digest("Calling initialize_kokkos\nAll good\n") is None


def test_standalone_suite_end_to_end(run_cli, monkeypatch):
    """A CI suite with no revision on CDash: kinds, revisions, ranges and causes come from the test output."""
    import cdash_tracker.core as core
    A, B = mock_server.A, mock_server.B
    order = [mock_server.D_, A, S, B]
    asked = []

    class FakeGit:
        def __init__(self, *a, **k):
            self.ok = True

        def fetch(self, branches, since):
            return True

        def has(self, sha):
            return True

        def is_ancestor(self, a, b):
            return a in order and b in order and order.index(a) <= order.index(b)

        def commits_between(self, base, head):
            return mock_server.COMMITS[3:] if base == S else mock_server.COMMITS

        def rev_at(self, branch, epoch):
            asked.append((branch, epoch))
            return A  # the branch head on the evening of Dec 2

        head = first_parent = lambda self, *a: None

    monkeypatch.setattr(core, "LocalGit", FakeGit)
    bld = lambda i, name, fail: mock_server.build(i, "ghci-gnu", name, fail, "E3SM_SCREAM")  # noqa: E731
    monkeypatch.setitem(mock_server.DAYS, "2026-12-02", mock_server.DAYS["2026-12-02"] + [
        bld(208, "scream_unit_tests_release", 0), bld(209, "scream_unit_tests_full_debug", 0)])
    monkeypatch.setitem(mock_server.DAYS, "2026-12-03", mock_server.DAYS["2026-12-03"] + [
        bld(308, "scream_unit_tests_release", 2), bld(309, "scream_unit_tests_full_debug", 1)])
    monkeypatch.setitem(mock_server.TESTS, 308, [mock_server.T("p3_standalone_baseline_cmp", "Completed (Failed)", CPRNC),
                                                 mock_server.T("shoc_new_tests_omp1", "Completed (Failed)", CATCH)])
    monkeypatch.setitem(mock_server.TESTS, 309, [mock_server.T("shoc_new_tests_omp1", "Completed (Failed)", CATCH)])
    res, _, _ = run_cli(clone=True)
    fs = {(f["buildname"], f["test"]): f for f in res["failures"] if f["site"] == "ghci-gnu"}
    cmp_ = fs[("scream_unit_tests_release", "p3_standalone_baseline_cmp")]
    unit = fs[("scream_unit_tests_release", "shoc_new_tests_omp1")]
    other = fs[("scream_unit_tests_full_debug", "shoc_new_tests_omp1")]
    # kinds and digests from the output alone
    assert (cmp_["kind"], cmp_["digest_class"]) == ("diff", "baseline-diff") and cmp_["standalone"]
    assert (unit["kind"], unit["digest_class"]) == ("diff", "no-baseline") and unit["missing_baselines"] == ["shoc_new_bfb"]
    # the comparison names the baseline's revision: only what merged after it can explain the difference
    r = res["ranges"][cmp_["range"]]
    assert cmp_["onset"]["from_bless"] and r["base"] == S and r["head"] == B and "#7001" not in r["changes"]
    # the unit test's range: the last good build has no revision anywhere, so the branch head when it started
    r = res["ranges"][unit["range"]]
    assert (r["base"], r["head"]) == (A, B) and unit["revision_estimated"] == ["last good"]
    assert "taken as the head of the branch when the build started" in unit["cause"]["why"]
    assert asked and asked[0][0] == "master"
    # the other configuration of the same checkout borrows the revision that the comparison printed
    b309 = next(b for b in res["builds"] if b["buildname"] == "scream_unit_tests_full_debug")
    assert b309["cur"]["revision"] == B and res["ranges"][other["range"]]["head"] == B
    # cause: no baseline yet, and the change that edits the code under test is the one to ask
    assert unit["cause"]["type"] == "expected" and unit["cause"]["group"].startswith("no baselines yet: #7005")
    assert unit["cause"]["ids"] == ["#7005"] and "Generate baselines" in unit["cause"]["action"]
    assert any("src/physics/shoc, the code this unit test checks" in w for s in unit["suspects"] if s["id"] == "#7005" for w in s["why"])
    inc = [g for g in res["incidents"] if g["site"] == "ghci-gnu"]
    assert any(g["class"] == "no-baseline" and g["n"] == 2 for g in inc)
