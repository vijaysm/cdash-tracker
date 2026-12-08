"""Builds the dashboard carries forward are last known state, not today's results; a pass needs a build that ran."""
import copy

import mock_server


def test_carried_forward_build_counts_once(run_cli, monkeypatch):
    # anvil last ran on 2026-12-02; a "Latest" group still lists that same build on 2026-12-03
    days = copy.deepcopy(mock_server.DAYS)
    days["2026-12-03"].append(next(b for b in days["2026-12-02"] if b["site"] == "anvil"))
    monkeypatch.setattr(mock_server, "DAYS", days)
    res, _, _ = run_cli()
    f = next(f for f in res["failures"] if f["site"] == "anvil")
    assert f["category"] == "persist" and f["stale_days"] == 1 and f["ran_on"] == "2026-12-02"
    assert f["timeline"].endswith("F.")          # failed the day it ran; no report on the report day
    assert f["streak"] == 1                      # one failing report, not two
    b = next(b for b in res["builds"] if b["site"] == "anvil")
    assert b["cur"]["stale_days"] == 1 and b["cur"]["id"] == b["ref"]["id"]
    stale = res["health"]["stale"]
    assert [(s["site"], s["last"], s["days"], s["listed"], s["fail"]) for s in stale] == [("anvil", "2026-12-02", 1, True, 1)]
    assert res["health"]["carried_failures"] == 1
    assert any("did not run that day" in n for n in res["meta"]["notes"])


def test_a_build_that_ran_nothing_is_not_a_pass(run_cli, monkeypatch):
    """The reference build has no passing test: tests missing from its failed list did not pass there."""
    days = copy.deepcopy(mock_server.DAYS)
    ref = next(b for b in days["2026-12-02"] if b["site"] == "chrysalis")
    ref["test"] = {"fail": ref["test"]["fail"], "notrun": 3, "pass": 0}
    monkeypatch.setattr(mock_server, "DAYS", days)
    res, _, _ = run_cli()
    new = [f for f in res["failures"] if f["site"] == "chrysalis" and f["category"] == "new"]
    for f in [f for f in res["failures"] if f["site"] == "chrysalis" and f["category"] != "fixed"]:
        assert f["timeline"][-2] in ".F", f["timeline"]            # never "P" on the blind day
    assert new
    # a test that passed two days before is still new (the last report that says anything is a pass) ...
    assert all(f["timeline"].replace(".", "")[-2:] == "PF" for f in new)
    # ... and nothing is called fixed against a build that ran nothing either way round
    days["2026-12-03"] = [dict(b, test={"fail": 0, "notrun": 5, "pass": 0}) if b["site"] == "chrysalis" else b
                          for b in days["2026-12-03"]]
    res, _, _ = run_cli()
    assert not [f for f in res["failures"] if f["site"] == "chrysalis" and f["category"] == "fixed"]


def test_one_build_per_site_and_name(run_cli, monkeypatch):
    """The same build listed under a second group on the same day is one build with one history."""
    days = copy.deepcopy(mock_server.DAYS)
    twin = dict(next(b for b in days["2026-12-03"] if b["site"] == "chrysalis"), id=399)
    twin["test"] = {"fail": 0, "notrun": 0, "pass": 2}          # a small re-run that landed in another group
    twin["g"] = "Experimental"
    days["2026-12-03"].append(twin)
    monkeypatch.setattr(mock_server, "DAYS", days)
    res, _, _ = run_cli()
    assert sum(1 for b in res["builds"] if b["site"] == "chrysalis") == 1
    b = next(b for b in res["builds"] if b["site"] == "chrysalis")
    assert b["cur"]["id"] == 301 and b["status"] == "matched" and b["cur"]["group"] == "E3SM_Baselines"
    assert not [f for f in res["failures"] if f["category"] == "noref" and f["site"] == "chrysalis"]
