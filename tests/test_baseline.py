"""Baseline facts from CDash test output: bless commit, namelist differences, cprnc results."""
import mock_server

from cdash_tracker import baseline

DIFF = """e3sm model version found: 3c87c4fa99
  comparing model 'scream'
 RMS horiz_winds                      4.6377E-01            NORMALIZED  5.5814E-02
          of which     10 had non-zero differences
  diff_test: the two files seem to be DIFFERENT
 RMS tracers                          2.0435E+05            NORMALIZED  2.3411E+00
          of which      6 had non-zero differences
          of which      0 had non-zero differences
FAIL
  Most recent bless: sha:87a98836ef6c89550f8857d0e2e1478a30e37b4d date:2026-12-04_15:46:04
"""


def test_parse_diff_output():
    b = baseline.parse(DIFF)
    assert b["model_version"] == "3c87c4fa99"
    assert (b["bless_sha"], b["bless_date"]) == ("87a98836ef6c89550f8857d0e2e1478a30e37b4d", "2026-12-04")
    assert (b["fields_differing"], b["files_differing"]) == (16, 2)
    assert [w["var"] for w in b["worst_fields"]] == ["tracers", "horiz_winds"]
    assert "16 fields differ from the baseline in 2 files" in baseline.describe(b)[0]


def test_parse_namelist_section_stops_at_the_next_phase():
    b = baseline.parse(mock_server.NLOUT + "  BASE: not_a_namelist = 1\n")
    assert b["namelists"] == {"mpaso_in": [{"var": "config_old_knob", "how": "removed"}, {"var": "config_gm", "how": "changed"}]}
    assert baseline.parse("master: FIELDLIST field lists differ (otherwise bit-for-bit)")["fieldlist_only"]
    assert baseline.parse("master: ERROR BFAIL baseline directory '/b/x' does not exist")["no_baseline"]
    assert baseline.parse("")["namelists"] == {} and baseline.parse("")["bless_sha"] is None


def test_namelist_differences_are_tracked_and_attributed(run_cli):
    res, _, _ = run_cli()
    nl = res["namelists"]
    assert nl["tests"] == 3 and nl["new"] == 2
    g = next(g for g in nl["groups"] if g["site"] == "chrysalis")
    assert g["file"] == "mpaso_in" and g["n_tests"] == 2 and g["since"] == "2026-12-03"
    assert [v["var"] for v in g["variables"]] == ["config_old_knob", "config_gm"]
    # #7001's diff edits config_gm in the MPAS-Ocean namelist defaults
    assert g["candidates"][0]["id"] == "#7001" and "config_gm" in g["candidates"][0]["why"][0]
    old = next(g for g in nl["groups"] if g["site"] == "pm-cpu")
    assert not old["known"] and old["tests"][0]["timeline"].endswith("LLL") and not old["candidates"]


def test_bless_commit_bounds_the_range_of_a_diff(run_cli, monkeypatch):
    """Baselines regenerated after #7001 merged: #7001 can no longer explain the DIFF."""
    import cdash_tracker.core as core
    S, A, B = "e" * 40, mock_server.A, mock_server.B
    order = [mock_server.D_, A, S, B]

    class FakeGit:
        def __init__(self, *a, **k):
            self.ok = True

        def fetch(self, branches, since):
            return True

        def has(self, sha):
            return True

        def is_ancestor(self, a, b):
            if a in order and b in order:
                return order.index(a) <= order.index(b)
            return False  # merged branch tips are not in the base

        def commits_between(self, base, head):
            return mock_server.COMMITS[3:] if base == S else mock_server.COMMITS

    monkeypatch.setattr(core, "LocalGit", FakeGit)
    tid = next(i for i, o in mock_server.OUTPUT.items() if "BASELINE master FAILED for test 'ERS_Ld5'" in o)
    monkeypatch.setitem(mock_server.OUTPUT, tid, mock_server.OUTPUT[tid] +
                        f"\n  Most recent bless: sha:{S} date:2026-12-02_18:00:00\n")
    res, _, _ = run_cli(clone=True)
    f = next(f for f in res["failures"] if f["test"].startswith("ERS_Ld5.T62_oQU240.GMPAS-IAF"))
    assert f["onset"]["from_bless"] and f["onset"]["good_day"] == "2026-12-02"
    r = res["ranges"][f["range"]]
    assert r["base"] == S and "#7001" not in r["changes"]
    assert all(s["id"] != "#7001" for s in f["suspects"])
    assert "baselines regenerated on 2026-12-02" in f["cause"]["why"]


def test_a_build_that_started_before_the_bless_is_not_its_first_failure(run_cli, monkeypatch):
    """Blessed from the failing night's own commit, in the afternoon after it: that build ran against the old baselines."""
    import cdash_tracker.core as core
    B = mock_server.B

    class FakeGit:
        def __init__(self, *a, **k):
            self.ok = True

        def fetch(self, branches, since):
            return True

        def has(self, sha):
            return True

        def is_ancestor(self, a, b):
            order = [mock_server.D_, mock_server.A, B]
            return a in order and b in order and order.index(a) <= order.index(b)

        def commits_between(self, base, head):
            return mock_server.COMMITS

        head = first_parent = lambda self, *a: None

    monkeypatch.setattr(core, "LocalGit", FakeGit)
    tid = next(i for i, o in mock_server.OUTPUT.items() if "BASELINE master FAILED for test 'ERS_Ld5'" in o)
    monkeypatch.setitem(mock_server.OUTPUT, tid, mock_server.OUTPUT[tid] +
                        f"\n  Most recent bless: sha:{B} date:2026-12-03_15:00:00\n")
    res, _, _ = run_cli(clone=True)
    f = next(f for f in res["failures"] if f["test"].startswith("ERS_Ld5.T62_oQU240.GMPAS-IAF"))
    assert not f["onset"].get("from_bless") and f["cause"]["type"] == "expected"   # the usual range and verdict stand
    assert f["baseline"]["bless_date"] == "2026-12-03"
