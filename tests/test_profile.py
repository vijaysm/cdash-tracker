from cdash_tracker.profile import Profile

E = Profile.load("e3sm")


def comps(name, **kw):
    return E.parse_test(name, **kw)["comps"]


def test_cime_names():
    t = E.parse_test("ERS.ne4pg2_oQU480.F2010.chrysalis_intel.eam-thetahy_sl")
    assert t["structured"] and t["machine"] == "chrysalis" and t["compiler"] == "intel"
    assert t["comps"] == {"eam", "elm"}
    assert E.parse_test("SMS.ne4pg2_oQU480.F2010.pm-cpu_gnu")["machine"] == "pm-cpu"


def test_compset_components():
    assert comps("SMS_D.T62_oQU120.CMPASO-NYF.anvil_gnu") == {"mpas-ocean", "mpas-seaice"}
    assert comps("SMS_Ld5.T62_u03-oi240.COMEGA-IAF.pm-cpu_gnu") == {"omega"}
    assert comps("SMS.r05_r05.RMOSGPCC.chrysalis_intel") == {"mosart"}
    assert "eamxx" in comps("SMS.ne4pg2_oQU480.F2010-SCREAMv1.frontier_craygnu-hipgpu")
    assert "driver" in comps("ERP_Ld3.ne4pg2_oQU480.WCYCL1850.pm-cpu_gnu")
    assert comps("HOMME_P24.f19_g16_rx1.A.chrysalis_intel") >= {"homme"}


def test_standalone_suite_uses_build_context():
    assert comps("shoc_tests_ut_np1", buildgroup="E3SM_SCREAM") == {"eamxx"}


def test_paths():
    assert E.classify_path("components/elm/src/main/elm_varcon.F90")[:2] == ("component", {"elm"})
    assert E.classify_path("components/homme/src/share/x.F90")[1] == {"homme", "eam", "eamxx"}
    assert E.classify_path("cime_config/machines/config_machines.xml")[0] == "machine"
    assert E.classify_path("docs/index.md")[0] == "ignore"
    assert E.classify_path("driver-mct/main/cime_comp_mod.F90")[0] == "shared"


def test_branches_and_kinds():
    assert E.branch_for("e3sm_integration_next_intel") == "next"
    assert E.branch_for("e3sm_developer_maint-3.0_gnu") == "maint-3.0"
    assert E.branch_for("e3sm_developer_master_gnu") == "master"
    assert E.failure_kind("Completed (DIFF)", "Failed") == "diff"
    assert E.failure_kind("Failed during MODEL_BUILD", "Failed") == "build"
    assert E.failure_kind("", "Not Run") == "notrun"


def test_docs_only_change_scores_zero():
    ch = {"title": "typos", "labels": [], "branch": "dan/docs", "fsum": E.summarize_files(["docs/a.md", "README.md"])}
    assert E.score(ch, E.parse_test("SMS.ne4pg2_oQU480.F2010.chrysalis_intel"), "run")[0] == 0


def test_generic_profile_ranks_by_name_overlap():
    g = Profile.load("generic")
    t = g.parse_test("io_hdf5_restart", site="node1")
    hit = {"title": "x", "labels": [], "branch": "", "fsum": g.summarize_files(["src/io/hdf5/writer.cpp"])}
    miss = {"title": "x", "labels": [], "branch": "", "fsum": g.summarize_files(["src/solver/gmres.cpp"])}
    assert g.score(hit, t, "unknown")[0] > g.score(miss, t, "unknown")[0]


def test_error_signature_prefers_system_errors():
    out = "ERROR: model failed\nsrun: error: node failure on nid0001\n"
    assert E.error_signature(out)["class"] == "machine"
    assert E.error_signature("all good") is None


def test_decide_names_only_a_clear_winner():
    from cdash_tracker.attribution import decide

    one = {"id": "#1", "score": 6.0, "tags": {"component", "patch"}, "contradicted": False}
    close = {"id": "#2", "score": 5.0, "tags": {"component"}, "contradicted": False}
    far = {"id": "#3", "score": 3.1, "tags": {"component"}, "contradicted": False}
    assert decide([one, far], "diff", E)["status"] == "named"
    assert decide([one, close], "diff", E)["status"] == "candidates"
    weak_crash = {"id": "#4", "score": 5.5, "tags": {"component"}, "contradicted": False}
    d = decide([weak_crash], "run", E)
    assert d["status"] == "candidates" and "crash" in d["reason"]
    assert decide([{**one, "contradicted": True}], "diff", E)["status"] == "candidates"
    assert decide([far], "diff", E)["status"] == "candidates" and decide([], "diff", E)["status"] == "none"


def test_diff_evidence():
    from cdash_tracker.attribution import diff_evidence, missing_files

    info = E.parse_test("ERS.ne30pg2_r05_IcoswISC30E3r5.WCYCL1850.aurora_intel.allactive-pioroot1")
    ch = {"title": "x", "files": ["components/mpas-ocean/cime_config/buildnml"],
          "patches": {"components/mpas-ocean/cime_config/buildnml": "-ic_date = '20240829'\n+ic_date = '20261118'  # IcoswISC30E3r5"}}
    out = "Model mpaso missing file mesh = '/data/ocn/mpaso.IcoswISC30E3r5.rstFromG-chrysalis.20261118.nc'"
    miss = missing_files(out)
    assert miss == ["mpaso.IcoswISC30E3r5.rstFromG-chrysalis.20261118.nc"]
    d, why, against, tags = diff_evidence(ch, info, miss, E)
    assert "input-file" in tags and d >= 3
    gnu_only = {"title": "Update Albany", "files": ["cime_config/machines/config_machines.xml"],
                "patches": {"cime_config/machines/config_machines.xml": '<modules compiler="gnu">\n+  <command name="load">albany</command>'}}
    d, why, against, tags = diff_evidence(gnu_only, E.parse_test("SMS.ne4pg2_oQU480.F2010.chrysalis_intel"), [], E)
    assert d < 0 and "gnu" in against[0]


def test_label_conflict_lowers_confidence():
    from cdash_tracker.attribution import decide

    top = {"id": "#1", "score": 6.0, "tags": {"component", "patch", "label-conflict"}, "contradicted": False}
    d = decide([top], "diff", E)
    assert d["status"] == "named" and d["confidence"] == "medium" and "labels" in d["reason"]


def test_preprocessed_fortran_names_match_the_edited_source():
    from cdash_tracker.profile import Profile, src_key
    assert src_key("components/mpas-ocean/driver/ocn_comp_mct.F") == src_key("ocn_comp_mct.f90") == "ocn_comp_mct.f"
    assert src_key("a/b/Field.cpp") == "field.cpp"
    p = Profile.load("e3sm")
    assert "ocn_comp_mct.f" in p.summarize_files(["components/mpas-ocean/driver/ocn_comp_mct.F"])["names"]
