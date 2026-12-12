"""Project profiles: everything project-specific lives in a TOML file.

A profile says where the dashboard and the repository are, how build names map
to branches, how merge commits name their pull request, which components a test
exercises, and which components a changed path belongs to.  The scoring engine
in this module is generic; it only interprets those rules.
"""
from __future__ import annotations

import re
import tomllib
from collections import Counter
from importlib import resources
from pathlib import Path

DEFAULTS = {
    "project": {
        "name": "",
        "cdash_url": "https://my.cdash.org",
        "cdash_project": "",
        "repo": "",
        "github_api": "https://api.github.com",
        "default_branch": "main",
        # how a build note records the source revision when there is no update step
        "revision_note_pattern": r"(?i)\b(?:commit|revision|sha)\b[:= ]+([0-9a-f]{7,40})\b",
        # builds of one site whose names share this regex's first group are configurations of one
        # checkout (one CI job building several flavours): they ran the same source revision
        "shared_checkout_pattern": "",
        # builds that check out the head of their branch when they start (CI jobs); a missing revision
        # is then estimated from the commit graph and the build's start time
        "ci_build_pattern": "",
    },
    "merge": {
        "pr_patterns": [r"Merge pull request #(\d+)", r"\(#(\d+)\)\s*$"],
        "integration_branches": ["main", "master"],
        "message_tags": False,
    },
    "test_name": {"pattern": "", "stop_tokens": ["test", "tests", "unit", "check"]},
    "scoring": {
        "component": 3.0,
        "component_share": 1.0,
        "machine_match": 3.0,
        "machine_generic": 1.0,
        "machine_build_failure": 1.0,
        "compiler_match": 0.5,
        "name_overlap": 2.0,
        "log_file": 3.0,
        "label_scope": 1.5,
        "label_component": 1.0,
        "branch_component": 0.5,
        "high": 5.0,
        "medium": 3.0,
    },
    "branch_rules": [],
    "test_rules": [],
    # named sets of components offered as one choice in the report's component filter (e.g. v4)
    "component_sets": [],
    "path_rules": [],
    "failure_kinds": [],
    "label_rules": [],
    "label_components": {},
    "branch_components": {},
    "hints": {
        "cause_expected": "The change declares that answers or namelists change. Bless the baselines for this machine and compiler once the change is confirmed as intended.",
        "cause_machine": "Check the machine: module or system updates, file system and queue status, and whether other builds on the same site fail the same way. Rerun before blaming a change.",
        "cause_input": "A file the test needs is missing. Check that new input data was copied to this machine and that paths in the change are correct.",
        "cause_intermittent": "This test passed and failed on recent days without a matching change. Rerun it, and consider marking it as flaky until it is fixed.",
        "cause_preexisting": "Compare against an earlier day (--ref YYYY-MM-DD) to find the day it started and the changes merged then.",
        "cause_noref": "Pick a reference day on which this build reported (--ref) to classify these failures.",
        "cause_unknown": "No change, system error or history explains this failure. Open the test on CDash and read its output.",
    },
    "default_path": {"kind": "shared", "label": "shared code", "weight": 1.0},
    "auto_components": False,
    "log": {"fail_pattern": "", "phase_pattern": "", "noise_pattern": ""},
    # labels that mark a change as adding or moving input data
    "input_labels": ["inputdata", "input data"],
    # name of a model in baseline comparisons -> component (the coupler is left out: everything feeds it)
    "model_components": {},
    # uploaded file that holds a build's logs (regex on the file name)
    "log_archive_pattern": r"_logs\.tar\.gz$",
    # builds of one site whose names share this regex's first group are configurations of one checkout
    # (one CI job building several flavours): they ran the same source revision
    # files that only list tests; mentioning a grid or compset there is not evidence
    "test_list_pattern": r"(^|/)tests\.py$|(^|/)testlist[^/]*\.xml$",
    "compilers": ["intel", "gnu", "nvidia", "nvhpc", "oneapi", "oneapi-ifx", "cray", "crayclang", "craygnu",
                  "amdclang", "intelgpu", "gnugpu", "pgi", "clang", "ibm", "nag"],
    # First matching class wins; within a class, the first matching line of the test output is kept.
    "error_patterns": [
        {"class": "timeout", "pattern": r"DUE TO TIME LIMIT|walltime.{0,20}exceeded|Timeout after|TIMEOUT"},
        {"class": "machine", "pattern": r"NODE_FAIL|node failure|srun: error|launch failed|Bus error|Disk quota exceeded|No space left on device|Stale file handle|Input/output error|Connection timed out|module: command not found|Lmod has detected the following error"},
        {"class": "memory", "pattern": r"Out Of Memory|oom-kill|OOM Killed|std::bad_alloc|Cannot allocate memory"},
        {"class": "input", "pattern": r"Could not find all inputdata|missing file|No such file or directory|check_input_data|[Ii]nput ?data.{0,40}(missing|not found)"},
        {"class": "build", "pattern": r"undefined reference|CMake Error|ninja: build stopped|make.{0,40}\*\*\*.{0,40}Error|[Ee]rror: .{0,80}\.(F90|f90|F|cpp|cxx|c|hpp|h)\b"},
        {"class": "run", "pattern": r"Segmentation fault|SIGSEGV|forrtl: severe|Floating[- ]point exception|MPI_Abort|MPICH ERROR|Traceback \(most recent call last\)|Assertion.{0,60}failed|terminate called|ERROR:"},
        {"class": "diff", "pattern": r"\bDIFF\b|differences found|FAIL .{0,80}(COMPARE|BASELINE|NLCOMP)"},
    ],
}

BUILTIN = ("e3sm", "e3sm-eamxx", "generic")


def _merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _tokens(text, minlen=4):
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) >= minlen and not t.isdigit()}


def src_key(path: str) -> str:
    """A source file's name as logs and changes can both give it: a traceback names the preprocessed
    `ocn_comp_mct.f90` where the change edits `ocn_comp_mct.F`."""
    name = path.rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(f90|f95|f03|f08|for|f)$", ".f", name)


class Profile:
    def __init__(self, data: dict, source: str = ""):
        self.raw = data
        self.d = _merge(DEFAULTS, data)
        self.source = source
        p = self.d["project"]
        self.name = p["name"] or p["cdash_project"]
        self.cdash_url, self.cdash_project = p["cdash_url"], p["cdash_project"]
        self.repo, self.github_api, self.default_branch = p["repo"], p["github_api"], p["default_branch"]
        self.w = self.d["scoring"]
        self.hints = self.d["hints"]
        self.pr_patterns = [re.compile(x, re.M) for x in self.d["merge"]["pr_patterns"]]
        self.integration_branches = list(self.d["merge"]["integration_branches"])
        self.message_tags = bool(self.d["merge"]["message_tags"])
        tn = self.d["test_name"]["pattern"]
        self._test_re = re.compile(tn) if tn else None
        self._stop = set(self.d["test_name"]["stop_tokens"])
        self._path_rules = [(re.compile(r["pattern"], re.I), r) for r in self.d["path_rules"]]
        self._kinds = [(re.compile(r["pattern"], re.I), r["kind"]) for r in self.d["failure_kinds"]]
        self._branch_rules = [(re.compile(r["pattern"], re.I), r["branch"]) for r in self.d["branch_rules"]]
        self._label_comp = {k.lower(): v for k, v in self.d["label_components"].items()}
        self._branch_comp = {k.lower(): v for k, v in self.d["branch_components"].items()}
        self._errors = [(r["class"], re.compile(r["pattern"])) for r in self.d["error_patterns"]]
        log = self.d["log"]
        self._fail_rx = re.compile(log["fail_pattern"]) if log.get("fail_pattern") else None
        self._phase_rx = re.compile(log.get("phase_pattern") or log.get("fail_pattern") or "$^")
        self._noise_rx = re.compile(log.get("noise_pattern") or r"^\s*\d+[KMG] [. ]+\s+\d+%")
        self.auto_components = bool(self.d["auto_components"])

    # ------------------------------------------------------------------ loading
    @classmethod
    def load(cls, name_or_path: str) -> "Profile":
        p = Path(name_or_path)
        if p.suffix == ".toml" or p.exists():
            data, source = tomllib.loads(p.read_text()), str(p)
        elif name_or_path not in BUILTIN:
            raise SystemExit(f"Unknown profile '{name_or_path}'. Built in: {', '.join(BUILTIN)}; or pass a .toml path.")
        else:
            data = tomllib.loads(resources.files("cdash_tracker").joinpath(f"profiles/{name_or_path}.toml").read_text())
            source = f"builtin:{name_or_path}"
        parent = data.pop("extends", None)  # a scoped or site profile states only what differs from its parent
        if parent:
            if parent == name_or_path:
                raise SystemExit(f"Profile '{name_or_path}' extends itself.")
            data = _merge(cls.load(parent).raw, data)
        prof = cls(data, source)
        prof.raw = data
        return prof

    def in_scope(self, group: str, buildname: str = ""):
        """-> (in scope, test-name pattern or None) for a build, by the profile's [scope] rules."""
        rules = (self.d.get("scope") or {}).get("rules") or []
        if not rules:
            return True, None
        for r in rules:
            if re.search(r.get("group", ""), group) and re.search(r.get("build", ""), buildname):
                return True, (re.compile(r["test"]) if r.get("test") else None)
        return False, None

    # ------------------------------------------------------------------ builds
    def branch_for(self, buildname: str) -> str:
        for rx, branch in self._branch_rules:
            m = rx.search(buildname)
            if m:
                return m.expand(re.sub(r"\$(\d)", r"\\g<\1>", branch)) if "$" in branch else branch
        return self.default_branch

    # ------------------------------------------------------------------ tests
    def parse_test(self, name: str, buildgroup: str = "", buildname: str = "", site: str = "") -> dict:
        """Work out what a test exercises: named fields, components, machine, compiler."""
        fields = {"name": name, "buildgroup": buildgroup, "buildname": buildname, "site": site}
        m = self._test_re.match(name) if self._test_re else None
        if m:
            fields.update({k: v or "" for k, v in m.groupdict().items()})
        comps, done = set(), set()
        for r in self.d["test_rules"]:
            g = r.get("group")
            if g and g in done:
                continue
            if r.get("unless_matched") and comps:
                continue
            if re.search(r["pattern"], fields.get(r.get("field", "name"), ""), re.I):
                comps |= set(r.get("components", []))
                if g:
                    done.add(g)
        machine = fields.get("machine") or site.split(".")[0]
        compiler = fields.get("compiler", "")
        skip = self._stop | _tokens(machine, 1) | _tokens(compiler, 1)
        return {
            "structured": bool(m), "fields": fields, "comps": comps, "machine": machine, "compiler": compiler,
            "tokens": _tokens(name) - skip, "words": _tokens(name, 2) - skip,
        }

    def error_signature(self, output: str) -> dict | None:
        """Pick the most telling error lines from a test's output.

        -> {"class", "line", "phase", "others": {class: line}, "tokens"} or None.
        When the profile knows how the log marks a failed phase ([log]
        fail_pattern), only the part of the log that belongs to the first failed
        phase is searched, which avoids false matches in phases that passed.
        """
        if not output:
            return None
        lines = [l for l in output.splitlines() if not self._noise_rx.search(l)]
        phase, system_only = "", False
        if self._fail_rx:
            idx = next((i for i, l in enumerate(lines) if self._fail_rx.search(l)), None)
            if idx is None:
                system_only = True  # no failed phase recorded: trust only unmistakable system errors
                lines = lines[-400:]
            else:
                phase = next((v for v in self._fail_rx.search(lines[idx]).groupdict().values() if v), "")
                end = next((i for i in range(idx + 1, len(lines)) if self._phase_rx.search(lines[i])), len(lines))
                lines = lines[idx:min(end, idx + 6000)]
        elif len(lines) > 6000:
            lines = lines[:1000] + lines[-5000:]
        found = {}
        for cls, rx in self._errors:
            if cls in found or (system_only and cls not in ("timeout", "machine", "memory")):
                continue
            hit = next((l for l in lines if rx.search(l)), None)
            if hit:
                found[cls] = " ".join(hit.split())[:260]
        tokens = self._log_tokens(lines) if phase or not self._fail_rx else set()
        if found:
            cls = next(iter(found))
            return {"class": cls, "line": found[cls], "phase": phase,
                    "others": {k: v for k, v in found.items() if k != cls}, "tokens": tokens}
        if phase:
            k = self.failure_kind(phase, "Failed")
            return {"class": k if k != "unknown" else "run", "line": " ".join(lines[0].split())[:260], "phase": phase,
                    "others": {}, "tokens": tokens}
        return None

    @staticmethod
    def _log_tokens(lines) -> set:
        """Source-file names mentioned in the failing part of a log (e.g. shoc_main.cpp)."""
        text = "\n".join(lines[:400])
        return {m.lower() for m in re.findall(r"\b([A-Za-z_][\w\-]{3,}\.(?:F90|f90|F|f|cpp|cxx|cc|c|hpp|h|py|cmake|xml|yaml))\b", text)}

    def failure_kind(self, details: str, status: str) -> str:
        if status.lower().replace(" ", "") == "notrun":
            return "notrun"
        for rx, kind in self._kinds:
            if rx.search(details):
                return kind
        return "unknown"

    # ------------------------------------------------------------------ paths
    def classify_path(self, path: str):
        """-> (kind, components, label, weight). kind: component | shared | machine | ignore."""
        for rx, r in self._path_rules:
            m = rx.search(path)
            if m:
                comps = {m.expand(c.replace("$", "\\")) if "$" in c else c for c in r.get("components", [])}
                return r.get("kind", "component"), comps, r.get("label", ""), float(r.get("weight", 1.0))
        dp = self.d["default_path"]
        return dp["kind"], set(), dp.get("label", "shared code"), float(dp.get("weight", 1.0))

    def summarize_files(self, files) -> dict:
        """Digest the changed paths of one change for scoring."""
        comp_n, kinds, shared, machine_files, tokens = Counter(), Counter(), {}, [], set()
        for f in files:
            kind, comps, label, weight = self.classify_path(f)
            kinds[kind] += 1
            if kind == "ignore":
                continue
            for c in comps:
                comp_n[c.lower()] += 1
            if kind == "shared":
                cur = shared.setdefault(label, {"weight": weight, "comps": set()})
                cur["weight"] = max(cur["weight"], weight)
                cur["comps"] |= {c.lower() for c in comps}
            elif kind == "machine":
                machine_files.append(f.lower())
            tokens |= _tokens(f)
        names = {src_key(f) for f in files}
        return {"comp_n": dict(comp_n), "kinds": dict(kinds), "shared": shared, "machine_files": machine_files,
                "tokens": tokens, "names": names, "n": len(files)}

    # ------------------------------------------------------------------ scoring
    def score(self, change: dict, tinfo: dict, kind: str):
        """Evidence that `change` broke a test, from the change itself.

        -> (score, [reasons], declared, tags).  `declared` is True when the change
        announces this kind of failure (a non-BFB tag against a baseline DIFF).
        `tags` names the kinds of direct evidence found (component, machine,
        log), which the attribution step uses to decide whether a single change
        can be named.
        """
        w, fs, s, why, declared, tags = self.w, change["fsum"], 0.0, [], False, set()
        counted = max(1, fs["n"] - fs["kinds"].get("ignore", 0))
        tcomps = {c.lower() for c in tinfo["comps"]}
        if self.auto_components:  # no component rules: a test exercises the directories its name mentions
            tcomps |= tinfo["words"] & set(fs["comp_n"])
        hit = sorted(c for c in tcomps if fs["comp_n"].get(c))
        if hit:
            n = sum(fs["comp_n"][c] for c in hit)
            s += w["component"] + w["component_share"] * min(1.0, n / counted)
            why.append(f"touches {', '.join(hit)} ({n} files)")
            tags.add("component")
        for label, sh in fs["shared"].items():
            if sh["comps"] and sh["comps"] & set(hit):
                continue
            s += sh["weight"]
            why.append(f"changes {label}")
        machine = tinfo["machine"].lower()
        if fs["machine_files"]:
            blob = " ".join(fs["machine_files"]) + " " + change["title"].lower()
            if machine and re.search(rf"(^|[^a-z0-9]){re.escape(machine)}([^a-z0-9]|$)", blob):
                s += w["machine_match"]
                why.append(f"edits machine files for {machine}")
                tags.add("machine")
            else:
                s += w["machine_generic"]
                why.append("edits machine configuration")
            if kind == "build":
                s += w["machine_build_failure"]
                why.append("test fails at build time")
            comp = tinfo["compiler"].lower()
            if comp and re.search(rf"(^|[^a-z0-9]){re.escape(comp)}([^a-z0-9]|$)", blob):
                s += w["compiler_match"]
                why.append(f"mentions compiler {comp}")
        named = sorted(n for n in tinfo.get("log_files", set()) if src_key(n) in fs["names"])
        if named:
            s += w["log_file"]
            why.append(f"the failing output names {', '.join(named[:3])}, which this change edits")
            tags.add("log")
        if not hit and w["name_overlap"]:
            common = sorted(tinfo["tokens"] & fs["tokens"])
            if common:
                s += w["name_overlap"]
                why.append(f"changed paths mention {', '.join(common[:3])}")
        labels = [l.lower() for l in change["labels"]]
        done = set()
        for r in self.d["label_rules"]:
            g = r.get("group")
            if (g and g in done) or (r.get("kind") and r["kind"] != kind):
                continue
            exact = {x.lower() for x in r.get("labels", [])}
            sub = [x.lower() for x in r.get("contains", [])]
            if not any(l in exact or any(x in l for x in sub) for l in labels):
                continue
            if g:
                done.add(g)
            if r.get("only_if_scored") and s <= 0:
                continue
            s += float(r["delta"])
            why.append(r.get("reason", "label match"))
            if float(r["delta"]) < 0:
                tags.add("label-conflict")
            declared = declared or float(r["delta"]) > 0
        scope = {self._label_comp[l] for l in labels if l in self._label_comp}
        if scope and not hit and not (scope & tcomps) and s > 0:
            s -= w["label_scope"]
            why.append(f"its labels concern {', '.join(sorted(scope))} only")
        if not hit:
            lab = sorted(scope & tcomps)
            if lab:
                s += w["label_component"]
                why.append(f"label matches {', '.join(lab)}")
            btok = re.split(r"[/_\-:]", change["branch"].lower())
            if {self._branch_comp[t] for t in btok if t in self._branch_comp} & tcomps:
                s += w["branch_component"]
                why.append("branch name matches component")
        if declared:
            tags.add("declared")
        return round(s, 2), why, declared, tags

    def confidence(self, s: float) -> str:
        return "high" if s >= self.w["high"] else "medium" if s >= self.w["medium"] else "low"
