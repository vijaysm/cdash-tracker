import json

from cdash_tracker.cli import main
from cdash_tracker.report import to_html, to_markdown


def by_test(res, cat="new"):
    return {f["test"]: f for f in res["failures"] if f["category"] == cat}


def test_failure_diff(run_cli):
    res, _, _ = run_cli()
    assert res["meta"]["counts"] == {"new": 13, "persist": 2, "fixed": 1, "noref": 1}
    assert res["meta"]["builds"]["missing_today"] == 1
    assert "ERS.f09_g16.I1850ELM.chrysalis_intel.elm-fan" in by_test(res, "fixed")


def test_filters_and_no_github(run_cli):
    res, _, _ = run_cli("--site", "chrysalis", "--no-github")
    assert {f["site"] for f in res["failures"]} == {"chrysalis"}
    assert not res["changes"] and res["meta"]["counts"]["new"] == 5
    assert {f["cause"]["type"] for f in res["failures"] if f["category"] == "new"} <= {"unknown", "machine", "intermittent"}


def test_reports_render(run_cli):
    res, _, _ = run_cli()
    md, page = to_markdown(res), to_html(res)
    assert "## Summary" in md and "## Changes named or listed as candidates" in md and "#7001" in md and "## Failures attributed to code changes" in md
    assert "__DATA__" not in page and "ERS_Ld5.T62_oQU240" in page
    assert all(ord(c) < 128 for c in md)


def test_probe_runs(mock_url, capsys):
    assert main(["--date", "2026-12-03", "--cdash-url", mock_url, "--probe"]) == 0
    out = capsys.readouterr().out
    assert "parsed 5 builds" in out and "16 failed tests in 5 builds" in out
    assert "GraphQL: available" in out and "source revision: " + "b" * 40 in out


def test_generic_profile_end_to_end(run_cli):
    res, _, _ = run_cli("--project", "E3SM", "--repo", "E3SM-Project/E3SM", "--branch", "next", profile="generic")
    assert res["meta"]["counts"]["new"] == 13 and res["changes"]


def test_addresses_select_profile_and_project(mock_url):
    from cdash_tracker.cli import build_parser, load_profile

    args = build_parser().parse_args([f"{mock_url}/index.php?project=E3SM", "git@github.com:E3SM-Project/E3SM.git"])
    p = load_profile(args)
    assert (p.cdash_url, p.cdash_project, p.repo, p.source) == (mock_url, "E3SM", "E3SM-Project/E3SM", "builtin:e3sm")
    args = build_parser().parse_args([f"{mock_url}/index.php?project=Other", "https://github.com/owner/name",
                                      "--branch", "develop"])
    p = load_profile(args)
    assert (p.cdash_project, p.repo, p.source, p.default_branch) == ("Other", "owner/name", "builtin:generic", "develop")


def test_legacy_server_gives_the_same_answer(run_cli):
    import mock_server

    new, _, _ = run_cli("--no-digest")  # old servers have no uploaded files to read
    mock_server.LEGACY_ONLY[0] = True
    try:
        old, _, _ = run_cli("--no-digest")
    finally:
        mock_server.LEGACY_ONLY[0] = False
    assert old["meta"]["counts"] == new["meta"]["counts"]
    assert {f["test"]: f["cause"]["type"] for f in old["failures"] if f["cause"]} == \
        {f["test"]: f["cause"]["type"] for f in new["failures"] if f["cause"]}


def test_revision_from_build_note_and_phase_log(run_cli):
    res, _, _ = run_cli()
    b = next(b for b in res["builds"] if b["site"] == "chrysalis")
    assert b["cur"]["revision"] == "b" * 40 and b["ref"]["revision"] == "a" * 40
    f = by_test(res)["ERS.ne4pg2_oQU480.F2010.chrysalis_intel.eam-thetahy_sl"]
    assert f["error"]["phase"] == "MODEL_BUILD" and "error #6404" in f["error"]["line"]
    assert f["error"]["from"] == "log archive"


def test_history_finds_onset_and_last_good_build(run_cli):
    res, _, _ = run_cli()
    assert res["meta"]["days"][-3:] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    f = by_test(res, "persist")["SMS.ne4pg2_oQU480.F2010.chrysalis_intel"]
    assert f["timeline"].endswith("PFF") and f["onset"] == {
        "known": True, "day": "2026-12-02", "good_day": "2026-12-01", "recurrences": 0, "reported_before": True}
    assert f["range"] == "dddddddddddd..aaaaaaaaaaaa" and f["suspects"]  # a failing-since test is attributed too
    old = by_test(res, "persist")["ERP_Ld3.ne4pg2_oQU480.WCYCL1850.pm-cpu_gnu"]
    assert not old["onset"]["known"] and old["cause"]["type"] == "preexisting"


def test_causes_and_naming(run_cli):
    res, _, _ = run_cli()
    current = [f for f in res["failures"] if f["category"] != "fixed"]
    assert all(f["cause"] and f["cause"]["why"] and f["cause"]["action"] for f in current)
    by = {f["test"]: f for f in current}
    c = lambda t: by[t]["cause"]["type"]  # noqa: E731
    # one declared, component-matching change: named, as an expected change
    f = by["ERS_Ld5.T62_oQU240.GMPAS-IAF.chrysalis_intel"]
    assert c(f["test"]) == "expected" and f["attribution"]["status"] == "named" and f["attribution"]["ids"] == ["#7001"]
    assert "patch" in f["suspects"][0]["tags"]          # the diff mentions the oQU240 grid
    assert c("SMS.r05_r05.RMOSGPCC.chrysalis_intel") == "expected"
    # the build log archive names the file that failed to compile, which only #7002 edits: named
    f = by["ERS.ne4pg2_oQU480.F2010.chrysalis_intel.eam-thetahy_sl"]
    assert "error #6404" in f["digest"] and f["digest_class"] == "compile-error"
    assert f["attribution"]["status"] == "named" and f["attribution"]["ids"] == ["#7002"] and c(f["test"]) == "code"
    assert "log" in f["suspects"][0]["tags"]
    # a crash where touching the component is the only evidence: not named
    assert by["shoc_tests_ut_np1"]["attribution"]["status"] == "candidates"
    # failed, passed, failed again: intermittent
    assert c("SMS_P4.ne4pg2_oQU480.F2010.chrysalis_intel") == "intermittent"
    # machine evidence
    assert c("SMS.ne4pg2_oQU480.F2010.bebop_gnu") == "machine" and c("ERP.ne4pg2_oQU480.F2010.bebop_gnu") == "machine"
    assert c("SMS.ne30_ne30.F2010.pm-cpu_gnu") == "machine" and "same source revision" in by["SMS.ne30_ne30.F2010.pm-cpu_gnu"]["cause"]["why"]
    assert c("ERP_Ld3.ne4pg2_oQU480.WCYCL1850.pm-cpu_gnu") == "preexisting"
    assert c("SMS.ne4pg2_oQU480.F2010-SCREAMv1.frontier_craygnu-hipgpu") == "noref"
    assert sum(g["n"] for g in res["causes"]) == len(current)
    assert all(s["id"] != "#7004" for f in current for s in f["suspects"])  # docs-only change never a suspect


def test_without_digests_the_build_failure_stays_unresolved(run_cli):
    res, _, _ = run_cli("--no-digest")
    f = by_test(res)["ERS.ne4pg2_oQU480.F2010.chrysalis_intel.eam-thetahy_sl"]
    assert "digest" not in f and f["attribution"]["status"] == "candidates"
    assert set(f["attribution"]["ids"]) >= {"#7002", "#7003"} and "Not named because" in f["cause"]["why"]


def test_cli_writes_site(mock_url, tmp_path):
    site = tmp_path / "site"
    rc = main(["--date", "2026-12-03", "--ref", "2026-12-02", "--cdash-url", mock_url, "--github-api", mock_url,
               "--no-cache", "--no-clone", "--out", str(site / "reports"), "--site-dir", str(site),
               "--summary", str(tmp_path / "summary.md"),
               "--rerun-url", "https://github.com/o/r/actions/workflows/daily.yml"])
    assert rc == 0
    assert (site / "index.html").exists()
    assert "report-2026-12-03-vs-2026-12-02.html" in (site / "archive.html").read_text()
    summary = (site / "summary.html").read_text()
    assert "#7001" in summary and "__DATA__" not in summary
    assert (tmp_path / "summary.md").read_text().startswith("# E3SM CDash failures")
    rows = (site / "reports" / "digests-2026-12-03.jsonl").read_text().splitlines()
    assert any("error #6404" in json.loads(r)["digest"] for r in rows)
    assert all(json.loads(r)["signature"] for r in rows)
    pats = json.loads((site / "patterns.json").read_text())
    assert pats["patterns"] and "__DATA__" not in (site / "patterns.html").read_text()
    assert any("error #6404" in p["signature"] for p in pats["patterns"])
    assert all(json.loads(r)["url"].startswith(mock_url) for r in rows)
    assert all(t["url"] for p in pats["patterns"] for t in p["tests"])
    assert 'target="_blank"' in (site / "patterns.html").read_text() and "S.urls" in summary
    for page in ("index.html", "summary.html", "patterns.html"):
        text = (site / page).read_text()
        assert "rerunWidget(" in text and "https://github.com/o/r/actions/workflows/daily.yml" in text
        assert "__RERUN" not in text
