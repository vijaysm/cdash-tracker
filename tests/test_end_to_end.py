import json

from cdash_tracker.cli import main
from cdash_tracker.core import apply_state
from cdash_tracker.report import to_html, to_markdown


def by_test(res, cat="new"):
    return {f["test"]: f for f in res["failures"] if f["category"] == cat}


def test_failure_diff(run_cli):
    res, _, _ = run_cli()
    assert res["meta"]["counts"] == {"new": 5, "persist": 2, "fixed": 1, "noref": 1}
    assert res["meta"]["builds"]["missing_today"] == 1
    assert "ERS.f09_g16.I1850ELM.chrysalis_intel.elm-fan" in by_test(res, "fixed")


def test_attribution(run_cli):
    res, _, _ = run_cli()
    new = by_test(res)
    top = lambda name: new[name]["suspects"][0]["id"]  # noqa: E731
    assert top("ERS_Ld5.T62_oQU240.GMPAS-IAF.chrysalis_intel") == "#7001"          # ocean change, non-BFB, DIFF
    assert new["ERS_Ld5.T62_oQU240.GMPAS-IAF.chrysalis_intel"]["suspects"][0]["confidence"] == "high"
    assert top("ERS.ne4pg2_oQU480.F2010.chrysalis_intel.eam-thetahy_sl") == "#7003"  # machine files, build failure
    assert top("shoc_tests_ut_np1") == "#7005"                                       # EAMxx standalone
    assert top("SMS.r05_r05.RMOSGPCC.chrysalis_intel") == "888888888"                # merge with no PR number
    assert all(s["id"] != "#7004" for f in new.values() for s in f["suspects"])      # docs-only change
    assert "nml" in [l.lower() for l in res["changes"]["888888888"]["labels"]]       # tag from merge message
    assert all(f["hint"] for f in new.values())
    assert res["rollup"][0]["id"] == "#7001"


def test_filters_and_no_github(run_cli):
    res, _, _ = run_cli("--site", "chrysalis", "--no-github")
    assert {f["site"] for f in res["failures"]} == {"chrysalis"}
    assert not res["changes"] and res["meta"]["counts"]["new"] == 4


def test_state_tracks_streaks(run_cli, tmp_path):
    res, _, _ = run_cli()
    state = tmp_path / "state.json"
    apply_state(res, state)
    saved = json.loads(state.read_text())
    assert saved["date"] == "2026-12-03"
    new = [v for v in saved["tests"].values() if v["exact"]]
    assert len(new) == 5 and any(v["onset"] for v in new)
    persist = by_test(res, "persist")
    assert all(f["since"] == "2026-12-02" and not f["since_exact"] for f in persist.values())
    # the next day, a still-failing test keeps its start date and its first-day suspects
    res2, _, _ = run_cli()
    res2["meta"].update(date="2026-12-04", ref="2026-12-03")
    for f in res2["failures"]:
        if f["category"] == "new":
            f["category"] = "persist"
    apply_state(res2, state)
    f = by_test(res2, "persist")["ERS_Ld5.T62_oQU240.GMPAS-IAF.chrysalis_intel"]
    assert f["since"] == "2026-12-03" and f["since_exact"] and f["onset_suspects"][0]["id"] == "#7001"


def test_reports_render(run_cli):
    res, _, _ = run_cli()
    md, page = to_markdown(res), to_html(res)
    assert "## Top suspects" in md and "#7001" in md and "next step:" in md
    assert "__DATA__" not in page and "ERS_Ld5.T62_oQU240" in page
    assert all(ord(c) < 128 for c in md)


def test_cli_writes_site(mock_url, tmp_path):
    site = tmp_path / "site"
    rc = main(["--date", "2026-12-03", "--ref", "2026-12-02", "--cdash-url", mock_url, "--github-api", mock_url,
               "--no-cache", "--out", str(site / "reports"), "--site-dir", str(site),
               "--state", str(site / "state.json"), "--summary", str(tmp_path / "summary.md")])
    assert rc == 0
    assert (site / "index.html").exists()
    assert "report-2026-12-03-vs-2026-12-02.html" in (site / "archive.html").read_text()
    assert (tmp_path / "summary.md").read_text().startswith("# E3SM CDash failures")


def test_probe_runs(mock_url, capsys):
    assert main(["--date", "2026-12-03", "--cdash-url", mock_url, "--probe"]) == 0
    out = capsys.readouterr().out
    assert "parsed 4 builds" in out and "revision: " in out


def test_generic_profile_end_to_end(run_cli):
    res, _, _ = run_cli("--project", "E3SM", "--repo", "E3SM-Project/E3SM", "--branch", "next", profile="generic")
    assert res["meta"]["counts"]["new"] == 5 and res["changes"]
