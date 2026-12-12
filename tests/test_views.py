"""Views asked for at the E3SM IG meeting of 2026-12-10: less clutter, a component filter, a view per change."""
import copy

import mock_server

from cdash_tracker.core import fresh_counts, suspect_rollup
from cdash_tracker.report import to_html, to_markdown


def _with_carried_build(monkeypatch):
    # anvil last ran on 2026-12-02; a "Latest" group still lists that same build on 2026-12-03
    days = copy.deepcopy(mock_server.DAYS)
    days["2026-12-03"].append(next(b for b in days["2026-12-02"] if b["site"] == "anvil"))
    monkeypatch.setattr(mock_server, "DAYS", days)


def test_headline_counts_carried_failures_apart(run_cli, monkeypatch):
    _with_carried_build(monkeypatch)
    res, _, _ = run_cli()
    fr, c = res["meta"]["fresh"], res["meta"]["counts"]
    assert fr["carried"] == 1 and fr["carried_builds"] == 1 and res["meta"]["builds"]["carried"] == 1
    assert fr["ran_today"]["persist"] == c["persist"] - 1
    assert {k: fr["ran_today"][k] for k in ("new", "fixed", "noref")} == {k: c[k] for k in ("new", "fixed", "noref")}
    md = to_markdown(res)
    assert f"**{c['new']} new**, {c['persist'] - 1} still failing" in md
    assert "Last known state of the 1 builds that did not run that day: 1 failures, not counted above." in md


def test_headline_unchanged_when_every_build_ran(run_cli):
    res, _, _ = run_cli()
    assert res["meta"]["fresh"]["carried"] == 0
    c = res["meta"]["counts"]
    assert f"**{c['new']} new**, {c['persist']} still failing, {c['fixed']} fixed" in to_markdown(res)


def test_fresh_counts_ignore_fixed_in_carried_builds():
    fs = [{"category": "persist", "stale_days": 2, "build": 0}, {"category": "new", "stale_days": 0, "build": 1},
          {"category": "fixed", "stale_days": 0, "build": 1}]
    assert fresh_counts(fs) == {"ran_today": {"new": 1, "persist": 0, "fixed": 1, "noref": 0},
                                "carried": 1, "carried_builds": 1}


def test_rollup_lists_the_failures_behind_its_counts(run_cli):
    res, _, _ = run_cli()
    assert res["rollup"], "the mock range should implicate at least one change"
    for r in res["rollup"]:
        assert len(r["named"]) == r["top"] and len(r["named"]) + len(r["candidate"]) == r["any"]
        for i in r["named"] + r["candidate"]:
            assert r["id"] in (res["failures"][i].get("attribution") or {}).get("ids", [])
    assert suspect_rollup(res["failures"]) == res["rollup"]


def test_component_sets_reach_the_page(run_cli):
    res, _, _ = run_cli()
    assert {"name": "v4", "components": ["eamxx", "omega"]} in res["meta"]["component_sets"]
    page = to_html(res)
    for hook in ('id="fcomp"', 'id="fstale"', "function renderChanges", "function compHit", "location.hash"):
        assert hook in page


def test_generic_profile_has_no_component_sets():
    from cdash_tracker.profile import Profile

    assert Profile.load("generic").d["component_sets"] == []
    assert Profile.load("e3sm-eamxx").d["component_sets"] == Profile.load("e3sm").d["component_sets"]
