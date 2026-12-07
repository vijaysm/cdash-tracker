"""Dashboard health: the matrix, stale builds, streaks, and how resolved DIFFs went away."""
import mock_server

from cdash_tracker.health import streak_of


def test_streaks():
    assert streak_of("..PPFFF") == {"streak": 3, "open": False, "seen": 3, "of": 5}
    assert streak_of("FFFFFFFFF")["open"] and streak_of("FFFFFFFFF")["seen"] == 7
    assert streak_of("PFNF.F")["streak"] == 3      # not-run reports do not break a streak
    assert streak_of("FFFP")["streak"] == 0


def test_health_block(run_cli, monkeypatch):
    # the DIFF that was failing on 2026-12-02 passes on 2026-12-03 with freshly blessed baselines
    name = "ERS.f09_g16.I1850ELM.chrysalis_intel.elm-fan"
    monkeypatch.setitem(mock_server.OUTPUT, 9001, "  Most recent bless: sha:%s date:2026-12-02_23:00:00\n" % ("7" * 40))
    monkeypatch.setitem(mock_server.PASSED_IDS, (301, name), 9001)
    res, _, _ = run_cli()
    h = res["health"]
    assert h["matrix"]["DIFF"]["fixed"] == 1 and h["matrix"]["BUILD"]["new"] == 1
    assert sum(sum(v.values()) for v in h["matrix"].values()) == len(res["failures"])
    f = next(f for f in res["failures"] if f["test"] == name)
    assert f["category"] == "fixed" and f["resolution"] == {"how": "blessed", "date": "2026-12-02", "sha": "7" * 40}
    assert h["resolved_diffs"] == {"blessed": 1}
    # anvil reported on 2026-12-02 but not on the report day
    assert [(s["site"], s["last"], s["days"]) for s in h["stale"]] == [("anvil", "2026-12-02", 1)]
    cur = [f for f in res["failures"] if f["category"] != "fixed"]
    assert all("streak" in f and f["streak"] >= 1 for f in cur)


def test_unexplained_resolution(run_cli):
    res, _, _ = run_cli()
    assert res["health"]["resolved_diffs"] == {"unexplained": 1}
    assert res["health"]["unexplained"][0]["site"] == "chrysalis"


def test_bless_status_of_current_diffs(run_cli, monkeypatch):
    tid = next(i for i, o in mock_server.OUTPUT.items() if "BASELINE master FAILED for test 'ERS_Ld5'" in o)
    # blessed in the afternoon after the failing night: it should pass on its next run
    monkeypatch.setitem(mock_server.OUTPUT, tid, mock_server.OUTPUT[tid] +
                        "\n  Most recent bless: sha:%s date:2026-12-03_15:00:00\n" % mock_server.B)
    res, _, _ = run_cli()
    f = next(f for f in res["failures"] if f["test"].startswith("ERS_Ld5.T62_oQU240.GMPAS-IAF"))
    assert f["bless_state"] == {"state": "blessed", "date": "2026-12-03", "age": 0}
    assert res["health"]["bless"]["blessed"] == 1
    # last blessed long before the difference appeared: not blessed yet
    monkeypatch.setitem(mock_server.OUTPUT, tid, mock_server.OUTPUT[tid].rsplit("\n  Most recent", 1)[0] +
                        "\n  Most recent bless: sha:%s date:2026-11-20_15:00:00\n" % mock_server.D_)
    res, _, _ = run_cli()
    f = next(f for f in res["failures"] if f["test"].startswith("ERS_Ld5.T62_oQU240.GMPAS-IAF"))
    assert f["bless_state"]["state"] == "not-blessed"
