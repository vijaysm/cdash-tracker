"""Scoped profiles: a part of the dashboard as its own report, and coverage against a target."""
from cdash_tracker.profile import Profile


def test_eamxx_profile_extends_e3sm():
    p = Profile.load("e3sm-eamxx")
    assert p.name == "E3SM EAMxx" and p.repo == "E3SM-Project/E3SM"            # inherited
    assert p.d["release"]["from"] == "next" and p.d["coverage"]["target"] == 90
    assert p.in_scope("E3SM_EAMXX") == (True, None)
    ok, rx = p.in_scope("E3SM_MustPass_wBaselines")
    assert ok and rx.search("SMS.ne4_ne4.F2010-SCREAMv1.m_c.eamxx-output") and not rx.search("SMS.T62_oQU240.GMPAS-NYF.m_c")
    assert p.in_scope("E3SM_Experimental") == (False, None)
    assert Profile.load("e3sm").in_scope("anything") == (True, None)


def test_scope_rules_limit_builds_and_tests(run_cli, tmp_path):
    prof = tmp_path / "scoped.toml"
    prof.write_text('extends = "e3sm"\n[scope]\ntitle = "ocean"\n'
                    "rules = [{ group = '^E3SM_Baselines$', test = 'MPAS|CMPASO' }]\n")
    res, _, _ = run_cli(profile=str(prof))
    tests = {f["test"] for f in res["failures"]}
    assert tests and all(("MPAS" in t or "CMPASO" in t) for t in tests)
    assert all(b["group"] == "E3SM_Baselines" for b in res["builds"])        # the E3SM_SCREAM builds are out of scope
    assert res["meta"]["scope"] == "ocean"
    full, _, _ = run_cli()
    assert len(full["failures"]) > len(res["failures"])


def test_test_filter_and_coverage(run_cli):
    res, _, _ = run_cli("--test", "F2010")
    assert res["failures"] and all("F2010" in f["test"] for f in res["failures"])
    cov = res["health"]["coverage"]
    assert cov["target"] is None and len(cov["builds"]) == 1 and cov["builds"][0]["percentage"] == 87.25
