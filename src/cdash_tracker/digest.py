"""Distill a CIME test's logs into a short digest of what actually went wrong.

Works on the log tarball that E3SM uploads with each CDash build
(<build>_logs/<case>_{CASEDIR,EXEROOT,RUNDIR}_logs/...).  It streams the
tarball once, opens only the members of failed cases, and keeps a few KB per
case:

* build failures: the first failed targets, from ninja's "FAILED:" blocks or
  make's "*** [target] Error" lines, with the compiler's own messages (the
  compile command itself is dropped).  This does not depend on the tail of a
  `make -j` log.
* run failures: the first real error in each failing log, before the storm of
  MPI_Abort / SIGTERM lines from the other ranks; rank prefixes and numbers
  are normalised so repeats collapse into one line with a count; the first
  traceback is kept and identical ones are counted.
* the class of the failure (compile error, link error, compiler killed,
  time limit, missing input, segfault, model abort, ...).

CIME gzips the logs of steps that succeeded, so plain (uncompressed) logs are
the ones from the failing step.
"""
from __future__ import annotations

import gzip
import io
import re
import tarfile
from collections import Counter, OrderedDict

MAX_LINE = 300
MAX_CASE_BYTES = 4000

RANK = re.compile(r"^\s*(?:[\w.\-]+\s+)?\d+:\s?")  # "  12: " or "host 45: " prefixes from srun --label
NUM = re.compile(r"0x[0-9a-f]+|\d+")

BUILD_ERR = re.compile(
    r"(?i)\berror\b\s*[:(#]|\bundefined reference\b|\bcatastrophic\b|-Fatal-|-Severe-|-S-\d+|"
    r"internal compiler error|TERMINATED by signal|\bKilled\b|CMake Error|No rule to make target|"
    r"cannot find -l|ld returned \d+ exit status|Segmentation fault")
RUN_ERR = re.compile(
    r"ENDRUN|ERROR:|shr_sys_abort|shr_abort|forrtl: severe|forrtl: error \((?!78\))\d+\)|SIGSEGV|Segmentation fault|Floating[- ]point|"
    r"Assertion .* failed|terminate called|Kokkos::abort|MPICH ERROR|MPI_ABORT was invoked|"
    r"DUE TO TIME LIMIT|NODE_FAIL|OUT_OF_MEMORY|oom-kill|Out Of Memory|Bus error|"
    r"missing file|Could not find all inputdata|NaN|nan detected|ABORT|FATAL|Traceback \(most recent call last\)|"
    r"did NOT match|RUN FAIL|BUILD FAIL|SUBMIT FAIL")
NOISE = re.compile(r"MPICH_\w+\s*=|_ERRORS?\s*=|ABORT_ON_ERROR|No error$|^\s*\d+[KMG] [. ]+\s+\d+%")
FRAME = re.compile(r"^\s*#\d+\s+0x|^\S+\s+[0-9A-Fa-f]{8,}\s+\S+\s+(\d+|Unknown)\s+\S+|^\s+at \S+:\d+|^Image\s+PC\s+Routine")
SECONDARY = re.compile(r"process killed \(SIGTERM\)|Terminated|Job step aborted|MPI_ABORT was invoked|"
                       r"application called MPI_Abort|STEP .* CANCELLED|forrtl: error \(78\)")

CLASSES = [  # first match wins, checked over the kept error lines
    ("time-limit", r"DUE TO TIME LIMIT|TIMEOUT"),
    ("baseline-diff", r"did NOT match|DIFF|BFBFLAG"),
    ("compiler-killed", r"TERMINATED by signal 9|internal compiler error|\bKilled\b.*(cc1|nvc|ifx|icpx|f951|nvcpfe)"),
    ("out-of-memory", r"OUT_OF_MEMORY|oom-kill|Out Of Memory|Cannot allocate memory|std::bad_alloc"),
    ("node-failure", r"NODE_FAIL|node failure|Bus error|Input/output error|Stale file handle"),
    ("missing-input", r"missing file|Could not find all inputdata|No such file or directory"),
    ("link-error", r"undefined reference|ld returned|cannot find -l"),
    ("build-config", r"CMake Error|No rule to make target"),
    ("compile-error", r"(?i)\berror\b|-Fatal-|-Severe-|catastrophic"),
    ("segfault", r"SIGSEGV|Segmentation fault|signal 11"),
    ("floating-point", r"Floating[- ]point|SIGFPE|floating divide|floating invalid|floating overflow|NaN|nan detected"),
    ("assertion", r"Assertion .* failed|Kokkos::abort|terminate called"),
    ("model-abort", r"ENDRUN|shr_sys_abort|shr_abort|ERROR:|ABORT|FATAL"),
]


def _clip(s: str) -> str:
    s = " ".join(s.split())
    return s if len(s) <= MAX_LINE else s[: MAX_LINE - 3] + "..."


def _norm(s: str) -> str:
    return NUM.sub("N", RANK.sub("", s)).strip()


BUILD_ONLY = {"compiler-killed", "link-error", "build-config", "compile-error"}


def classify(lines, build: bool = False) -> str:
    """Class of a failure from its kept error lines; build classes only for build logs."""
    text = "\n".join(lines)
    for name, pat in CLASSES:
        if name in BUILD_ONLY and not build:
            continue
        if re.search(pat, text):
            return name
    return "unknown"


def build_errors(text: str, limit: int = 3):
    """First failed targets of a ninja or make log, with the compiler's messages."""
    lines = text.splitlines()
    out = []
    for i, l in enumerate(lines):  # ninja
        if l.startswith("FAILED: "):
            target = l[len("FAILED: "):].strip()
            msgs = []
            for m in lines[i + 1: i + 400]:
                if re.match(r"^\[\d+/\d+\] |^ninja: ", m):
                    break
                if "e3sm_compile_wrap" in m or re.match(r"^\S*python3? ", m) or m.startswith("Target ") and " built in " in m:
                    continue
                if BUILD_ERR.search(m) or (msgs and len(msgs) < 12 and m.strip() and not m.startswith("Target ")):
                    msgs.append(_clip(m))
            out.append({"target": _clip(target), "messages": msgs[:12]})
            if len(out) >= limit:
                break
    if out:
        return out
    seen = OrderedDict()  # make, or any other log: first distinct error lines with one line of context
    for i, l in enumerate(lines):
        if NOISE.search(l) or not BUILD_ERR.search(l):
            continue
        k = _norm(l)
        if k in seen:
            seen[k]["count"] += 1
            continue
        ctx = [_clip(x) for x in lines[i: i + 3] if x.strip()]
        seen[k] = {"line_no": i + 1, "text": ctx, "count": 1}
        if len(seen) >= limit * 2:
            break
    make = [_clip(l) for l in lines if re.search(r"make(\[\d+\])?: \*\*\* \[", l)][:limit]
    return [{"target": make[j] if j < len(make) else "", "messages": v["text"]} for j, v in enumerate(list(seen.values())[:limit])] \
        or [{"target": m, "messages": []} for m in make]


def run_errors(text: str, limit: int = 4):
    """First distinct primary errors of a run log, rank storms folded, first traceback kept."""
    lines = text.splitlines()
    seen = OrderedDict()
    secondary = Counter()
    trace, traces = [], Counter()
    for i, l in enumerate(lines):
        if NOISE.search(l):
            continue
        if FRAME.search(RANK.sub("", l)):
            continue
        if SECONDARY.search(l) and not re.search(r"DUE TO TIME LIMIT", l):
            secondary[_norm(l)] += 1
            continue
        if not RUN_ERR.search(l):
            continue
        k = _norm(l)
        if k in seen:
            seen[k]["count"] += 1
            continue
        if len(seen) < limit:
            ctx = [_clip(RANK.sub("", x)) for x in lines[i: i + 2] if x.strip() and not NOISE.search(x)]
            seen[k] = {"line_no": i + 1, "text": ctx, "count": 1}
            # the traceback that follows, once
            fr = []
            for x in lines[i + 1: i + 80]:
                y = RANK.sub("", x)
                if FRAME.search(y) or (fr and re.match(r"^\s+at ", y)):
                    fr.append(_clip(y))
                elif fr:
                    break
            if fr:
                key = tuple(_norm(f) for f in fr[:6])
                traces[key] += 1
                if not trace:
                    trace = fr[:14]
        else:
            seen.setdefault("__more__", {"count": 0})["count"] += 1
    more = seen.pop("__more__", {"count": 0})["count"]
    return {"errors": list(seen.values()), "secondary": sum(secondary.values()),
            "traceback": trace, "identical_tracebacks": max(traces.values()) if traces else 0, "more": more}


def last_model_date(text: str) -> str:
    dates = re.findall(r"model date\s*[=:]?\s*(\d{5,8})|tStamp_write: model date =\s*(\d+)", text)
    flat = [a or b for a, b in dates]
    return flat[-1] if flat else ""


GENERIC_SOURCES = {"shr_abort_mod.f90", "abortutils.f90", "cime_driver.f90", "cime_comp_mod.f90", "component_mod.f90",
                   "shr_sys_mod.f90", "seq_comm_mct.f90", "e3sm_compile_wrap.py"}


def _read(tf, m):
    data = tf.extractfile(m).read()
    if m.name.endswith(".gz"):
        try:
            data = gzip.decompress(data)
        except OSError:
            return ""
    return data.decode("utf-8", "replace")


def case_of(path: str):
    """'<build>_logs/<case>_RUNDIR_logs/x' -> ('<case>', 'RUNDIR')."""
    parts = path.split("/")
    if len(parts) < 3:
        return None, None
    m = re.match(r"(.+)_(CASEDIR|EXEROOT|RUNDIR)_logs$", parts[1])
    return (m.group(1), m.group(2)) if m else (None, None)


PHASE = re.compile(r"^\S+ \S+: (?P<phase>[A-Z_]+)(?: \S+)? (?P<st>PASSED|FAILED|DIFF|PEND)\b.* for test")


def status_block(text: str):
    """The failed phase of a CIME TestStatus.log and the lines logged under it."""
    lines = text.splitlines()
    for i, l in enumerate(lines):
        m = PHASE.match(l)
        if m and m.group("st") in ("FAILED", "DIFF"):
            end = next((k for k in range(i + 1, len(lines)) if PHASE.match(lines[k])), len(lines))
            return m.group("phase"), "\n".join(lines[i + 1: end])
    return "", ""


def compare_block(text: str):
    """Baseline comparison results in a TestStatus.log: models whose history did not match."""
    models, cur = [], ""
    for l in text.splitlines():
        m = re.match(r"\s*comparing model '(\w+)'", l)
        if m:
            cur = m.group(1)
        elif cur and "did NOT match" in l and cur not in models:
            models.append(cur)
    diff = bool(models) or bool(re.search(r"^\S+: DIFF\s*$|the two files seem to be DIFFERENT", text, re.M))
    return diff, models


def match_case(case: str, wanted) -> str | None:
    """The CDash test name a case directory belongs to (PEM/ERP second cases end in .case2)."""
    if wanted is None:
        return case
    if case in wanted:
        return case
    head = case.rsplit(".", 1)[0]
    return head if head in wanted else None


def digest_tarball(fileobj, wanted=None, max_member_mb: float = 60) -> dict:
    """Stream a build's log tarball once. -> {test name: digest}.

    `wanted` is the set of test names CDash reports as failed for this build
    (None reads every case, for offline study).  Members are read from the
    stream in archive order and never written to disk; logs of other cases and
    gzipped (successful-step) logs are skipped without being decompressed.
    """
    status, logs = {}, {}
    with tarfile.open(fileobj=fileobj, mode="r|gz") as tf:
        for m in tf:
            if not m.isfile():
                continue
            case, kind = case_of(m.name)
            test = match_case(case, wanted) if case else None
            if not test:
                continue
            base = m.name.rsplit("/", 1)[-1]
            if base == "TestStatus.log":
                status[test] = status.get(test, "") + "\n" + _read(tf, m)
                continue
            plain = not base.endswith(".gz")
            interesting = (kind == "EXEROOT" and ".bldlog." in base and plain) or \
                          (kind == "RUNDIR" and re.match(r"(e3sm|cpl|atm|lnd|ocn|ice|rof|glc|wav|esp|iac|homme_atm)\.log\.", base) and plain)
            if not interesting or m.size > max_member_mb * 1e6:
                continue
            logs.setdefault(test, []).append((base, _read(tf, m)))
    out = {}
    for test in set(status) | set(logs) | (set(wanted) if wanted else set()):
        phase, block = status_block(status.get(test, ""))
        if wanted is None and not phase:
            continue
        d = {"phase": phase, "status": None, "build": [], "run": {}, "last_model_date": "", "class": "unknown",
             "files": [], "found": test in status or test in logs}
        if block:
            r = run_errors(block, limit=3)
            r["errors"] = r["errors"] or [{"line_no": 1, "text": [_clip(x) for x in block.splitlines()[:3] if x.strip()],
                                           "count": 1}]
            d["status"] = r
        for base, text in sorted(logs.get(test, []), key=lambda x: (not x[0].startswith("e3sm."), x[0])):
            if ".bldlog." in base:
                errs = build_errors(text)
                if errs:
                    d["build"].append({"file": base, "failures": errs})
                    d["files"].append(base)
            else:
                r = run_errors(text)
                if r["errors"]:
                    d["run"][base] = r
                    d["files"].append(base)
                if base.startswith("cpl.log"):
                    d["last_model_date"] = last_model_date(text)
        diff, models = compare_block(status.get(test, ""))
        d["diff_models"] = models
        if not phase and d["build"]:
            d["phase"] = "MODEL_BUILD"
        elif not phase and diff:
            d["phase"] = "BASELINE COMPARE"
        elif not phase and d["run"]:
            d["phase"] = "RUN (no final status: the job was probably killed)"
        if d["phase"] == "MODEL_BUILD" and not d["build"]:
            d["note"] = "the failing build log was not uploaded with this build"
        blines = [m for b in d["build"] for f in b["failures"] for m in f["messages"] + [f["target"]]]
        rlines = [t for r in d["run"].values() for e in r["errors"] for t in e["text"]]
        st = [t for e in (d["status"] or {}).get("errors", []) for t in e["text"]]
        if d["phase"] == "BASELINE COMPARE":
            d["class"] = "baseline-diff"
        elif blines and classify(blines, True) != "unknown":
            d["class"] = classify(blines, True)
        elif rlines and classify(rlines) != "unknown":
            d["class"] = classify(rlines)
        else:
            d["class"] = classify(st, d["phase"] in ("MODEL_BUILD", "SHAREDLIB_BUILD")) if st else "unknown"
        d["sources"] = sorted({m.lower() for m in re.findall(
            r"\b([A-Za-z_][\w\-]{3,}\.(?:F90|f90|F|cpp|cxx|cc|c|hpp|h|cu|py|cmake))\b", "\n".join(blines + rlines + [
                t for r in d["run"].values() for t in r["traceback"]]))} - GENERIC_SOURCES)
        d["missing"] = sorted({x.rsplit("/", 1)[-1] for x in re.findall(r"missing file[^=]*=\s*'([^']+)'", "\n".join(st + rlines))})[:10]
        out[test] = d
    return out


def render(d: dict, limit: int = MAX_CASE_BYTES) -> str:
    """A compact text form of one case's digest (for reports and models)."""
    L = [f"failed phase: {d['phase'] or 'unknown'}; class: {d['class']}"]
    if d.get("status"):
        for e in d["status"]["errors"]:
            L.append("[TestStatus.log] " + " | ".join(e["text"]))
    for b in d["build"]:
        for f in b["failures"]:
            L.append(f"[{b['file']}] FAILED {f['target']}")
            L += [f"    {m}" for m in f["messages"]]
    for name, r in d["run"].items():
        for e in r["errors"]:
            L.append(f"[{name}:{e['line_no']}]" + (f" (x{e['count']})" if e["count"] > 1 else "") + " " + " | ".join(e["text"]))
        if r["traceback"]:
            L.append(f"  traceback" + (f" (same on {r['identical_tracebacks']} ranks)" if r["identical_tracebacks"] > 1 else "") + ":")
            L += [f"    {t}" for t in r["traceback"]]
        if r["secondary"]:
            L.append(f"  ({r['secondary']} follow-on abort/kill lines from other ranks omitted)")
    if d.get("diff_models"):
        L.append("baseline mismatch in: " + ", ".join(d["diff_models"]))
    if d.get("note"):
        L.append(f"note: {d['note']}")
    if d["last_model_date"]:
        L.append(f"last model date in cpl.log: {d['last_model_date']}")
    s = "\n".join(L)
    return s if len(s) <= limit else s[: limit - 20] + "\n... (truncated)"


VERSION = re.compile(rb"model_version\s*=\s*['\"]?([0-9a-f]{7,40})\b")


def find_model_version(fileobj, max_members: int = 4000):
    """The source revision CIME records in component logs (ELM prints model_version = <sha>).

    Reads the archive stream only until the first log that carries it, so the rest
    of the archive is never downloaded.
    """
    with tarfile.open(fileobj=fileobj, mode="r|gz") as tf:
        for n, m in enumerate(tf):
            if n > max_members:
                break
            base = m.name.rsplit("/", 1)[-1]
            if not m.isfile() or not re.match(r"(lnd|atm|cpl|ocn|ice)\.log\.", base) or m.size > 200e6:
                continue
            data = tf.extractfile(m).read()
            if base.endswith(".gz"):
                try:
                    data = gzip.decompress(data)
                except OSError:
                    continue
            hit = VERSION.search(data[:2_000_000])
            if hit:
                return hit.group(1).decode()
    return None


def digest_bytes(data: bytes, wanted=None) -> dict:
    return digest_tarball(io.BytesIO(data), wanted)
