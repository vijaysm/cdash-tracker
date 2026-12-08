"""Mock CDash + GitHub server with synthetic fixtures for end-to-end testing.

Three testing days (2026-12-01 to 2026-12-03), a handful of builds, and a commit
range with five pull requests and one unnumbered integration merge.  Every
commit range returns the same commits.  All data is invented.
"""
import json, re, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs
A,B,C="a"*40,"b"*40,"c"*40
def build(i,site,name,fail,group="E3SM_Baselines"):
    import calendar
    return {"id":i,"site":site,"buildname":name,"builddate":"2026-12-0%d"%(i//100),"test":{"fail":fail,"notrun":0,"pass":50},"compilation":{"error":0},
            "builddatefull":calendar.timegm((2026,12,i//100,6,0,0))}  # every build starts at 06:00 UTC
D_="d"*40
DAYS={"2026-12-01":[build(101,"chrysalis","e3sm_integration_next_intel",1),build(102,"pm-cpu","e3sm_developer_master_gnu",1),build(103,"mappy","scream_unified_next",0,"E3SM_SCREAM")],
      "2026-12-02":[build(201,"chrysalis","e3sm_integration_next_intel",2),build(202,"pm-cpu","e3sm_developer_master_gnu",1),build(203,"mappy","scream_unified_next",0,"E3SM_SCREAM"),build(204,"anvil","e3sm_integration_next_gnu",1),build(206,"bebop","e3sm_integration_next_gnu",0)],
      "2026-12-03":[build(301,"chrysalis","e3sm_integration_next_intel",6),build(302,"pm-cpu","e3sm_developer_master_gnu",2),build(303,"mappy","scream_unified_next",1,"E3SM_SCREAM"),build(305,"frontier","e3sm_gpu_next",1),
                    dict(build(306,"bebop","e3sm_integration_next_gnu",6),test={"fail":6,"notrun":0,"pass":2})]}
OUTPUT={}
def T(n,d="Failed during RUN",out=""):
    i=1000+len(OUTPUT); OUTPUT[i]=out
    return {"name":n,"status":"Failed","details":d,"detailsLink":"test/%d"%i}
NODE="srun: error: nid001234: task 3: Killed\nsrun: error: node failure on nid001234"
TESTS={101:[T("SMS_P4.ne4pg2_oQU480.F2010.chrysalis_intel")],102:[T("ERP_Ld3.ne4pg2_oQU480.WCYCL1850.pm-cpu_gnu")],
 201:[T("SMS.ne4pg2_oQU480.F2010.chrysalis_intel"),T("ERS.f09_g16.I1850ELM.chrysalis_intel.elm-fan","Completed (DIFF)")],
 202:[T("ERP_Ld3.ne4pg2_oQU480.WCYCL1850.pm-cpu_gnu")],204:[T("SMS.T62_oQU120.CMPASO-NYF.anvil_gnu")],
 301:[T("SMS.ne4pg2_oQU480.F2010.chrysalis_intel"),T("ERS_Ld5.T62_oQU240.GMPAS-IAF.chrysalis_intel","Completed (DIFF)","2026-12-03 01:00:00: RUN PASSED for test 'ERS_Ld5'.\n2026-12-03 01:10:00: BASELINE master FAILED for test 'ERS_Ld5'.\nOutput: FAIL ERS_Ld5.T62_oQU240.GMPAS-IAF.chrysalis_intel BASELINE master: DIFF"),T("SMS_D.T62_oQU120.CMPASO-NYF.chrysalis_intel","Completed (DIFF)"),
      T("SMS_P4.ne4pg2_oQU480.F2010.chrysalis_intel"),T("ERS.ne4pg2_oQU480.F2010.chrysalis_intel.eam-thetahy_sl","Failed during MODEL_BUILD","2026-12-03 01:00:00: SETUP PASSED for test 'ERS'.\nwarning: No such file or directory (harmless, phase passed)\n2026-12-03 01:10:00: MODEL_BUILD FAILED for test 'ERS'.\nld: dyn_comp.o: undefined reference to `mkl_blas_dgemm'"),T("SMS.r05_r05.RMOSGPCC.chrysalis_intel","Completed (NLCOMP)")],
 302:[T("ERP_Ld3.ne4pg2_oQU480.WCYCL1850.pm-cpu_gnu"),T("SMS.ne30_ne30.F2010.pm-cpu_gnu")],303:[T("shoc_tests_ut_np1","Failed","shoc_tests: Assertion `npbl > 0' failed")],
 306:[T("SMS.ne4pg2_oQU480.F2010.bebop_gnu","Failed during RUN",NODE),T("ERS.f09_g16.I1850ELM.bebop_gnu","Failed during RUN",NODE),T("SMS.T62_oQU120.CMPASO-NYF.bebop_gnu","Failed during RUN",NODE),
      T("ERP.ne4pg2_oQU480.F2010.bebop_gnu"),T("SMS.r05_r05.RMOSGPCC.bebop_gnu"),T("ERS.ne11_oQU240.WCYCL1850.bebop_gnu")],305:[T("SMS.ne4pg2_oQU480.F2010-SCREAMv1.frontier_craygnu-hipgpu")]}
NLOUT=("2026-12-03 01:00:00: CREATE_NEWCASE PASSED for test 'X'.\ne3sm model version found: bbbbbbbbbb\n ---------------------------------------------------\n"
       "2026-12-03 01:02:18: NLCOMP\nComparison failed between '/scratch/X/CaseDocs/mpaso_in' with '/baselines/master/X/CaseDocs/mpaso_in'\n"
       "  missing variable: 'config_old_knob'\n  BASE: config_gm = 0\n  COMP: config_gm = 1\n\n ---------------------------------------------------\n"
       "2026-12-03 01:05:59: SHAREDLIB_BUILD PASSED for test 'X'.\n  Most recent bless: sha:%s date:2026-11-20_10:14:46\n" % ("9"*40))
def NL(n,out=NLOUT):
    i=5000+len(OUTPUT); OUTPUT[i]=out
    return {"name":n,"id":i}
# namelist differences (CDash: Passed, details "Completed (NLFAIL)"): one new on chrysalis, one long-standing on pm-cpu
NLTESTS={301:[NL("SMS.T62_oQU240.GMPAS-NYF.chrysalis_intel"),NL("ERS.T62_oQU240.GMPAS-NYF.chrysalis_intel")],
         102:[NL("SMS.ne30_oECv3.A_WCYCL1850.pm-cpu_gnu")],202:[NL("SMS.ne30_oECv3.A_WCYCL1850.pm-cpu_gnu")],302:[NL("SMS.ne30_oECv3.A_WCYCL1850.pm-cpu_gnu")]}
REV={101:D_,102:C,103:D_,201:A,301:B,202:C,302:C,203:A,303:B,204:A,305:B,206:A,306:B}
def commit(sha,msg,login,merge=True):
    return {"sha":sha,"parents":[{}]*(2 if merge else 1),"author":{"login":login},"commit":{"message":msg,"author":{"name":login},"committer":{"date":"2026-12-02T20:00:00Z"}}}
COMMITS=[commit("1"*40,"fix a thing","dev1",False),commit("2"*40,"Merge branch 'master' into alice/ocn/redi-fix","alice"),
 commit("3"*40,"Merge branch 'alice/ocn/redi-fix' into next (PR #7001)\n\nFix Redi mixing\n[non-BFB]","integrator1"),
 commit("4"*40,"Merge branch 'bob/atm/sl-transport' into next (PR #7002)","integrator2"),
 commit("5"*40,"Merge branch 'carol/machines/chrysalis-intel-update' into next (PR #7003)","integrator1"),
 commit("6"*40,"Merge branch 'dan/docs/typos' into next (PR #7004)","integrator2"),
 commit("7"*40,"Merge branch 'erin/eamxx/shoc-refactor' into next (PR #7005)","integrator2"),
 commit("8"*40,"Merge branch 'frank/rof/nml-default' into next\n\nChange a MOSART default\n[NML]","integrator1")]
PRS={7001:("Fix Redi mixing in MPAS-Ocean","alice","alice:alice/ocn/redi-fix",["Ocean","non-BFB"],["components/mpas-ocean/src/shared/mpas_ocn_gm.F","components/mpas-ocean/bld/namelist_files/namelist_defaults_mpaso.xml"]),
 7002:("New SL transport option","bob","bob:bob/atm/sl-transport",["Atmosphere","BFB"],["components/homme/src/share/sl_advection.F90","components/eam/src/dynamics/se/dyn_comp.F90"]),
 7003:("Update intel modules on chrysalis","carol","carol:carol/machines/chrysalis-intel-update",["Machine Files"],["cime_config/machines/config_machines.xml","cime_config/machines/cmake_macros/intel_chrysalis.cmake"]),
 7004:("Fix typos in docs","dan","dan:dan/docs/typos",[],["docs/index.md","README.md"]),
 7005:("Refactor SHOC interface","erin","erin:erin/eamxx/shoc-refactor",["EAMxx"],["components/eamxx/src/physics/shoc/shoc_main.cpp"])}
LEGACY_ONLY=[False]   # set True to behave like a CDash 2/3 server (no queryTests, no GraphQL)
def find_build(bid):
    for day,bs in DAYS.items():
        for b in bs:
            if b["id"]==bid: return day,b
    return None,None
def group_of(b): return "E3SM_SCREAM" if "scream" in b["buildname"] else "E3SM_Baselines"
def test_id(t): return int(t["detailsLink"].split("/")[1])
PATCH={(7003,"cime_config/machines/cmake_macros/intel_chrysalis.cmake"):"+set(MKL_LIBS -lmkl_intel)",
       (7001,"components/mpas-ocean/bld/namelist_files/namelist_defaults_mpaso.xml"):"-<config_gm>0</config_gm>\n+<config_gm>1</config_gm> <!-- oQU240 -->"}
import gzip as _gz, io as _io, tarfile as _tar


def _archive():
    """A log archive like E3SM's for build 301 (chrysalis, 2026-12-03)."""
    root = "e3sm_integration_next_intel_logs"
    files = {
        f"{root}/ERS.ne4pg2_oQU480.F2010.chrysalis_intel.eam-thetahy_sl_CASEDIR_logs/TestStatus.log":
            "2026-12-03 01:00:00: SHAREDLIB_BUILD PASSED for test 'ERS'.\n"
            "2026-12-03 01:10:00: MODEL_BUILD FAILED for test 'ERS'.\nOutput: ERROR: BUILD FAIL: build e3sm failed, cat /x/e3sm.bldlog\n",
        f"{root}/ERS.ne4pg2_oQU480.F2010.chrysalis_intel.eam-thetahy_sl_EXEROOT_logs/e3sm.bldlog.261203-011000":
            "[1/900] python3 /x/Tools/e3sm_compile_wrap ifx -c a.F90\n[2/900] python3 /x/Tools/e3sm_compile_wrap ifx -c b.F90\n"
            "FAILED: eam/CMakeFiles/atm.dir/dynamics/se/dyn_comp.F90.o\npython3 /x/Tools/e3sm_compile_wrap ifx -c dyn_comp.F90\n"
            "/src/components/eam/src/dynamics/se/dyn_comp.F90(120): error #6404: This name does not have a type, and must have an explicit type.   [NEWVAR]\n"
            "compilation aborted for dyn_comp.F90 (code 1)\n[3/900] python3 /x/Tools/e3sm_compile_wrap ifx -c c.F90\nninja: build stopped: subcommand failed.\n",
        f"{root}/SMS_P4.ne4pg2_oQU480.F2010.chrysalis_intel_RUNDIR_logs/e3sm.log.1.261203-020000":
            "".join(f"{r:4d}: forrtl: error (78): process killed (SIGTERM)\n" for r in range(1, 60))[:0]
            + "   0: ENDRUN: ERROR in physpkg.F90 at line 12\n"
            + "".join(f"{r:4d}: forrtl: error (78): process killed (SIGTERM)\n" for r in range(1, 60))
            + "".join(f"{r:4d}: MPICH ERROR [Rank {r}] Abort(1)\n" for r in range(1, 60)),
    }
    buf = _io.BytesIO()
    with _tar.open(fileobj=buf, mode="w:gz") as t:
        for name, text in files.items():
            data = text.encode()
            ti = _tar.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, _io.BytesIO(data))
        ok = _gz.compress(b"all good")  # a successful step's log, gzipped by CIME
        ti = _tar.TarInfo(f"{root}/SMS.r05_r05.RMOSGPCC.chrysalis_intel_EXEROOT_logs/e3sm.bldlog.1.gz")
        ti.size = len(ok)
        t.addfile(ti, _io.BytesIO(ok))
    return buf.getvalue()


ARCHIVE = _archive()
REVIEWS = []  # requests received by the mock Claude API
CHATS = []  # requests received by the mock OpenAI-compatible API
PASSED_IDS = {}  # (build id, test name) -> output id of a test that passes there


class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers.get("Content-Length","0"))) or b"{}"); q=body.get("query",""); data=None
        if self.path == "/v1/messages":  # a stand-in for the Claude Messages API
            REVIEWS.append({"body": body, "key": self.headers.get("x-api-key"), "version": self.headers.get("anthropic-version")})
            ids = re.findall(r"^### (#\d+)", body["messages"][0]["content"], re.M)
            ans = {"verdict": "partly", "cause": "code", "culprit": ids[0] if ids else None, "confidence": "medium",
                   "summary": "The failure starts with this change.", "reasoning": "The diff edits the failing component.",
                   "fix": "Revert or fix the change.", "check": "Rerun the test on the last good build."}
            out = json.dumps({"content": [{"type": "thinking", "thinking": "..."},
                                          {"type": "text", "text": "```json\n" + json.dumps(ans) + "\n```"}],
                              "usage": {"input_tokens": 1000, "output_tokens": 200}}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
            self.wfile.write(out); return
        if self.path.endswith("/chat/completions"):  # a stand-in for an OpenAI-compatible server
            CHATS.append({"body": body, "auth": self.headers.get("Authorization"), "path": self.path})
            if "reasoning_effort" in body:  # like a server that does not know this parameter
                err = json.dumps({"error": {"message": "Unrecognized request argument supplied: reasoning_effort"}}).encode()
                self.send_response(400); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(err); return
            ans = {"verdict": "agree", "cause": "code", "culprit": None, "confidence": "low", "summary": "ok",
                   "reasoning": "r", "fix": "f", "check": ""}
            out = json.dumps({"choices": [{"message": {"role": "assistant", "content": json.dumps(ans)}}],
                              "usage": {"prompt_tokens": 500, "completion_tokens": 50}}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
            self.wfile.write(out); return
        if self.path.endswith("/graphql") and not LEGACY_ONLY[0]:
            if m:=re.search(r'test\(id: "(\d+)"\)',q): data={"test":{"output":OUTPUT.get(int(m[1]),"")}}
            elif m:=re.search(r'build\(id: "(\d+)"\)',q):
                bid=int(m[1]); day,b=find_build(bid)
                if "files(" in q:
                    data={"build":{"files":{"edges":[{"node":{"id":"9","name":"e3sm_integration_next_intel_logs.tar.gz","size":len(ARCHIVE),"sha1sum":"mock%d"%bid}}] if bid==301 else []}}}
                elif "name:" in q:
                    nm=re.search(r'name: "([^"]+)"',q)[1]
                    st="FAILED" if any(t["name"]==nm for t in TESTS.get(bid,[])) else "PASSED"
                    data={"build":{"tests":{"edges":[{"node":{"status":st,"id":str(PASSED_IDS.get((bid,nm),0))}}]}}}
                elif "tests(" in q:
                    data={"build":{"tests":{"pageInfo":{"hasNextPage":False,"endCursor":""},"edges":[{"node":{"id":str(test_id(t)),"name":t["name"],"status":"FAILED","details":t["details"]}} for t in TESTS.get(bid,[])]}}}
                else:
                    notes=[] if "scream" in b["buildname"] or bid not in REV else [{"node":{"name":"notes.txt","text":"Commit %s\nTotal testing time 10 seconds\n"%REV[bid]}}]
                    upd={"revision":REV[bid]} if "scream" in b["buildname"] and bid in REV else None  # CI suites record neither
                    data={"build":{"startTime":"%sT06:00:00+00:00"%day,"updateStep":upd,"notes":{"edges":notes}}}
        out=json.dumps({"data":data}).encode() if data is not None else b"{}"
        self.send_response(200 if data is not None else 404); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(out)
    def do_GET(self):
        u=urlparse(self.path); q=parse_qs(u.query,keep_blank_values=True); p=u.path; out=None
        if p.endswith("/api/v1/index.php"):
            bs=DAYS.get(q["date"][0],[]); gs={}
            for b in bs: gs.setdefault(b.get("g","E3SM_SCREAM" if "scream" in b["buildname"] else "E3SM_Baselines"),[]).append(b)
            import calendar
            y,m,d=(int(x) for x in q["date"][0].split("-"))
            out={"unixtimestamp":calendar.timegm((y,m,d,0,0,0)),  # the testing day starts at 00:00 UTC
                 "buildgroups":[{"name":g,"type":"Latest","builds":l} for g,l in gs.items()],
                 "coverages":[{"buildid":303,"site":"mappy","buildname":"scream_unit_tests_coverage","percentage":87.25,"percentagediff":-0.5,"loctested":8725,"locuntested":1275}]*2 if q["date"][0]=="2026-12-03" else []}
        elif re.search(r"/builds/301/files/9$",p):
            self.send_response(200); self.send_header("Content-Type","application/gzip"); self.end_headers(); self.wfile.write(ARCHIVE); return
        elif p.endswith("/api/v1/queryTests.php"):
            if not LEGACY_ONLY[0] and q.get("field1",[""])[0]=="details":
                out={"builds":[{"testname":t["name"],"site":b["site"],"group":group_of(b),"buildName":b["buildname"],"details":"Completed (NLFAIL)\n",
                     "buildSummaryLink":"builds/%d"%b["id"],"testDetailsLink":"tests/%d"%t["id"],"status":"Passed"} for b in DAYS.get(q["date"][0],[]) for t in NLTESTS.get(b["id"],[])]}
            elif not LEGACY_ONLY[0] and q.get("value1",["Failed"])[0]!="Failed": out={"builds":[]}
            elif not LEGACY_ONLY[0]:
                out={"builds":[{"testname":t["name"],"site":b["site"],"group":group_of(b),"buildName":b["buildname"],"details":t["details"]+"\n",
                     "buildSummaryLink":"builds/%d"%b["id"],"testDetailsLink":"tests/%d"%test_id(t),"status":"Failed"} for b in DAYS.get(q["date"][0],[]) for t in TESTS.get(b["id"],[])]}
        elif p.endswith("/api/v1/viewTest.php"):
            if LEGACY_ONLY[0]: out={"tests":TESTS.get(int(q["buildid"][0]),[])}
        elif p.endswith("/api/v1/testDetails.php") and LEGACY_ONLY[0]:
            o=OUTPUT.get(int(q["buildtestid"][0]),""); out={"test":{"output":o}} if o else None
        elif p.endswith("/api/v1/buildSummary.php") and LEGACY_ONLY[0]: out={"build":{"id":1},"update":{"revision":REV[int(q["buildid"][0])],"priorrevision":""}}
        elif "/compare/" in p: out={"status":"ahead","total_commits":len(COMMITS),"commits":COMMITS if q.get("page",["1"])[0]=="1" else []}
        elif m:=re.search(r"/pulls/(\d+)/files$",p): out=[{"filename":f,"patch":PATCH.get((int(m[1]),f),"")} for f in PRS[int(m[1])][4]]
        elif m:=re.search(r"/pulls/(\d+)$",p):
            t,a,br,lab,_=PRS[int(m[1])]; out={"title":t,"user":{"login":a},"head":{"label":br},"labels":[{"name":l} for l in lab],"html_url":f"https://github.com/E3SM-Project/E3SM/pull/{m[1]}"}
        elif m:=re.search(r"/commits/(\w{40})$",p): out={"files":[{"filename":"components/mosart/bld/namelist_files/namelist_defaults_mosart.xml"}]}
        body=json.dumps(out).encode() if out is not None else b"{}"
        self.send_response(200 if out is not None else 404); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(body)


def start(port=0):
    """Start the mock on a background thread; returns (server, base_url)."""
    import threading
    srv = HTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
