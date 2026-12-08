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

# Bump when what a digest contains changes, so cached digests of older archives are redone.
DIGEST_VERSION = 7
MAX_LINE = 300
MAX_CASE_BYTES = 4000

RANK = re.compile(r"^\s*(?:[\w.\-]+\s+)?\d+:\s?")  # "  12: " or "host 45: " prefixes from srun --label
NUM = re.compile(r"0x[0-9a-f]+|\d+")

# NaN as a problem ("NaN detected", "found NaN", "is NaN"), not NaN printed as a value ("f107 = NaN NaN")
NAN_ERR = r"(?i:nans? (?:detected|found|produced|encountered|in )|(?:found|detected|has|contains?|is|are|produced) (?:a )?nans?\b)"
BUILD_ERR = re.compile(
    r"(?i)\berror\b\s*[:(#]|\bundefined reference\b|\bcatastrophic\b|-Fatal-|-Severe-|-S-\d+|"
    r"internal compiler error|TERMINATED by signal|\bKilled\b|terminated with signal|terminated by kill signal|"
    r"CMake Error|No rule to make target|"
    r"cannot find -l|ld returned \d+ exit status|Segmentation fault|virtual memory exhausted|cannot allocate memory|"
    r"No space left on device|Disk quota exceeded|Disk is full|Stale file handle|Transport endpoint is not connected|OFI poll failed|MPIDI_OFI_\\w+ error|PTLTE_NOT_FOUND|Transport retry count exceeded|Fatal error in PMPI|Lmod has detected the following error|Unable to locate a modulefile|module command .* failed")
RUN_ERR = re.compile(
    r"ENDRUN|ERROR:|shr_sys_abort|shr_abort|forrtl: severe|forrtl: error \((?!78\))\d+\)|SIGSEGV|Segmentation fault|Floating[- ]point|"
    r"Assertion .* failed|terminate called|Kokkos::abort|MPICH ERROR|MPI_ABORT was invoked|"
    r"DUE TO TIME LIMIT|NODE_FAIL|OUT_OF_MEMORY|oom-kill|Out Of Memory|Bus error|"
    r"missing file|Could not find all inputdata|" + NAN_ERR + r"|ABORT|FATAL|Traceback \(most recent call last\)|"
    r"did NOT match|RUN FAIL|BUILD FAIL|SUBMIT FAIL|exited on signal \d+|killed by signal \d+|no rank reported an error"
    r"|\*\*\*Failed|\*\*\*Exception|\*\*\*Timeout"  # ctest results (HOMME suites)
    r"|EKAT_REQUIRE|EKAT_ERROR|Fortran runtime error|No space left on device|Disk quota exceeded|Disk is full|Stale file handle|Transport endpoint is not connected|OFI poll failed|MPIDI_OFI_\\w+ error|PTLTE_NOT_FOUND|Transport retry count exceeded|Fatal error in PMPI|Lmod has detected the following error|Unable to locate a modulefile|module command .* failed")
NOISE = re.compile(r"MPICH_\w+\s*=|_ERRORS?\s*=|ABORT_ON_ERROR|No error$|^\s*\d+[KMG] [. ]+\s+\d+%")
FRAME = re.compile(r"^\s*#\d+\s+0x|^\S+\s+[0-9A-Fa-f]{8,}\s+\S+\s+(\d+|Unknown)\s+\S+|^\s+at \S+:\d+|^Image\s+PC\s+Routine")
SECONDARY = re.compile(r"process killed \(SIGTERM\)|Terminated|Job step aborted|MPI_ABORT was invoked|"
                       r"application called MPI_Abort|STEP .* CANCELLED|forrtl: error \(78\)")

CLASSES = [  # first match wins, checked over the kept error lines
    ("time-limit", r"DUE TO TIME LIMIT|TIMEOUT"),
    ("statistical-diff", r"ensemble statistical test .* failed"),
    ("no-baseline", r"no baseline for this test|baseline files are missing"),
    ("memory-leak", r"memory leak detected"),
    ("test-config", r"Could not locate testmod|No such testmod|Unknown test|test .* not found in"),
    ("baseline-diff", r"did NOT match|DIFF|BFBFLAG"),
    ("post-run-kill", r"the model finished normally"),
    ("compare-fail", r"\(COMPARE_\w+\)"),
    ("compiler-killed", r"TERMINATED by signal 9|internal compiler error|\bKilled\b.*(cc1|nvc|ifx|icpx|f951|nvcpfe)"
                        r"|died due to signal 9|signal 9 \(Kill signal\)|virtual memory exhausted|cannot allocate memory"
                        r"|terminated with signal 9|terminated by kill signal|error #10106|ld: final link failed: Cannot allocate"),
    ("out-of-memory", r"OUT_OF_MEMORY|oom-kill|Out Of Memory|Cannot allocate memory|std::bad_alloc"),
    ("node-failure", r"NODE_FAIL|NODE FAILURE|node failure|DUE TO PREEMPTION|Bus error"),
    ("mpi-network", r"OFI poll failed|MPIDI_OFI_\w+ error|PTLTE_NOT_FOUND|Transport retry count exceeded|Fatal error in PMPI"),
    ("missing-dependency", r"(?:fatal error|error)\W.*\.(?:h|hh|hpp|hxx|inc|mod)\W*:? *(?:No such file or directory|file not found)"
                           r"|cannot find -l\w+|Could NOT find \w+|Could not find a package configuration file"
                           r"|Can't open module file|Cannot open module file|error #7002"),
    ("missing-input", r"missing file \w+ ?=|Could not find all inputdata"),
    ("disk-full", r"No space left on device|Disk quota exceeded|Disk is full"),
    ("filesystem", r"Stale file handle|Transport endpoint is not connected|Errno 108|Input/output error"),
    ("module-error", r"Lmod has detected the following error|Unable to locate a modulefile|module command .* failed"),
    ("missing-input", r"missing file|No such file or directory"),
    ("link-error", r"undefined reference|ld returned|cannot find -l"),
    ("build-config", r"CMake Error|No rule to make target"),
    ("compile-error", r"(?i)\berror\b|-Fatal-|-Severe-|catastrophic"),
    ("segfault", r"SIGSEGV|Segmentation fault|signal 11"),
    ("floating-point", r"Floating[- ]point|SIGFPE|floating divide|floating invalid|floating overflow|" + NAN_ERR),
    ("assertion", r"Assertion .* failed|Kokkos::abort|terminate called"),
    ("process-killed", r"exited on signal 9|signal 9 \(Killed\)|killed by signal 9"),
    ("silent-failure", r"no rank reported an error"),
    ("python-error", r"^\w*(Error|Exception)\b.*\(raised in "),
    ("model-abort", r"ENDRUN|shr_sys_abort|shr_abort|ERROR:|ABORT|FATAL"),
]


def _clip(s: str) -> str:
    s = " ".join(s.split())
    return s if len(s) <= MAX_LINE else s[: MAX_LINE - 3] + "..."


def _norm(s: str) -> str:
    return NUM.sub("N", RANK.sub("", s)).strip()


BUILD_ONLY = {"compiler-killed", "link-error", "build-config", "compile-error", "missing-dependency"}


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
    ranks, killed, kill_trace, first_kill = set(), set(), [], 0
    before = []
    for i, l in enumerate(lines):
        if NOISE.search(l):
            continue
        rk = RANKNUM.match(l)
        if rk:
            ranks.add(int(rk.group(1)))
        if FRAME.search(RANK.sub("", l)):
            continue
        if SECONDARY.search(l) and not re.search(r"DUE TO TIME LIMIT", l):
            secondary[_norm(l)] += 1
            if rk:
                killed.add(int(rk.group(1)))
            if not kill_trace:
                first_kill = i + 1
                kill_trace = _frames(lines[i + 1: i + 80])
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
            if not before and len(seen) == 1 and rk:  # what the same rank printed just before its first error
                before = rank_context(lines, i, rk.group(1))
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
    reason = abort_reason(lines)
    if reason and not any(_norm(reason[1]) in _norm(" ".join(e["text"])) for e in seen.values()):
        first = OrderedDict([("__reason__", {"line_no": reason[0] + 1, "count": 1, "text": [
            _clip(reason[1]) + "  [printed by the aborting rank just before MPI_Abort]"]})])
        first.update(seen)
        seen = first
    if not seen and secondary:  # every rank that spoke was killed: the one that failed said nothing
        where = " < ".join(_routines(kill_trace)[:2])
        quiet = sorted(set(range(max(ranks) + 1)) - killed) if ranks and killed else []
        txt = (f"no rank reported an error: {len(killed) or sum(secondary.values())} ranks were killed (SIGTERM)"
               + (f" while in {where}" if where else "")
               + (f"; ranks {_ranges(quiet)} stopped without a message" if quiet else ""))
        seen["__silent__"] = {"line_no": first_kill, "text": [txt], "count": 1}
        trace = kill_trace[:14]
    return {"errors": list(seen.values()), "secondary": sum(secondary.values()), "flood": warning_flood(lines),
            "before": before,
            "traceback": trace, "identical_tracebacks": max(traces.values()) if traces else 0, "more": more}


def rank_context(lines, i, rank, want: int = 5, reach: int = 60):
    """The last few informative lines a rank printed before line i (values, indices, the failing check)."""
    out = []
    for j in range(i - 1, max(-1, i - reach), -1):
        m = RANKNUM.match(lines[j])
        if not m or m.group(1) != rank:
            continue
        body = RANK.sub("", lines[j]).strip()
        if len(body) < 6 or FRAME.search(body) or NOISE.search(body) or SECONDARY.search(body) or re.match(r"^[-=*#\s]+$", body):
            continue
        if not re.search(r"\d|error|warn|fail|=|:", body, re.I):
            continue
        out.append(_clip(body)[:200])
        if len(out) == want:
            break
    return out[::-1]


# Classes that often only follow the real failure: other ranks losing their peer, the job running into its
# time limit after a crash, the launcher killing what is left.  They name the failure only when nothing
# more specific was reported before them.
FOLLOW_ON = {"mpi-network", "time-limit", "process-killed", "node-failure", "post-run-kill"}
GENERIC = {"model-abort", "unknown"}


def classify_run(errors) -> tuple[str, str]:
    """Class of a run failure from its errors in log order, and a note on what followed.

    The first specific error decides.  A generic abort line can be refined by a later specific one, but not
    by a follow-on class."""
    def one(e):
        # an error is kept with the lines that follow it: its own line decides before its context does
        c = classify(e["text"][:1])
        return c if c not in GENERIC else next((x for x in (classify([t]) for t in e["text"][1:])
                                                if x not in GENERIC and x not in FOLLOW_ON), c)
    classes = [(one(e), e) for e in sorted(errors, key=lambda e: e["line_no"])]
    classes = [(c, e) for c, e in classes if c != "unknown"]
    if not classes:
        return "unknown", ""
    first = classes[0][0]
    cls = first
    if first in GENERIC:
        cls = next((c for c, _ in classes[1:] if c not in GENERIC and c not in FOLLOW_ON), first)
    later = sorted({c for c, _ in classes if c in FOLLOW_ON and c != cls})
    words = {"time-limit": "the job then ran into its time limit", "mpi-network": "other ranks then reported MPI errors",
             "process-killed": "the launcher then killed the remaining processes", "node-failure": "a node failure followed",
             "post-run-kill": ""}
    note = "; ".join(words[c] for c in later if words.get(c)) if cls not in FOLLOW_ON else ""
    return cls, note


ABORT_SKIP = re.compile(
    r"warn|^Exiting|MPICH|aborting job|Backtrace|^[-=*#\s]+$|Unknown\s+Unknown|^\S+\s+[0-9A-Fa-f]{12,}\s|^#\d+\s+0x|"
    r"^Image\s+PC|^at \S+:\d+$|Unknown error submitted to shr_abort|MPI_ABORT was invoked|NOTE: invoking MPI_ABORT", re.I)
ABORT_MSG = re.compile(r"error|abort|fail|\bnan\b|negative|exceed|not found|invalid|out of (range|bounds)|cannot|"
                       r"could not|unable|illegal|inconsistent|mismatch|too (large|small)", re.I)


def abort_reason(lines):
    """When a rank calls MPI_Abort it usually prints why just before. -> (line index, message) or None."""
    for i, line in enumerate(lines):
        if not re.search(r"application called MPI_Abort", line):
            continue
        m = RANKNUM.match(line) or re.search(r"process (\d+)\b", line)
        rank = m.group(1) if m else None
        for j in range(i - 1, max(-1, i - 400), -1):
            prev = lines[j]
            pm = RANKNUM.match(prev)
            if rank and pm and pm.group(1) != rank:
                continue
            body = RANK.sub("", prev).strip()
            if len(body) < 8 or ABORT_SKIP.search(body):
                continue
            if ABORT_MSG.search(body):
                return j, body
        return None  # aborted without a message that can be trusted
    return None


def warning_flood(lines, threshold: int = 100):
    """(count, example) of the most repeated warning of a log when it repeats suspiciously often, else None."""
    c, example = Counter(), {}
    for line in lines:
        if ("arn" in line or "ARN" in line) and re.search(r"warn", line, re.I) and not re.search(r"PIO: WARNING|MPICH_", line):
            clean = RANK.sub("", line).strip()
            key = re.sub(r"(?<![A-Za-z_])[-+]?\d[\d.eE+-]*", "#", clean)
            c[key] += 1
            example.setdefault(key, clean)
    if c:
        key, n = c.most_common(1)[0]
        if n >= threshold:
            return n, _clip(example[key])[:160]
    return None


# What it means when a CIME test's own comparison (not the baseline one) fails, by test type.
COMPARE_KINDS = {"ERS": "the restarted run does not match the continuous run",
                 "ERR": "the restarted run does not match the continuous run",
                 "ERI": "the branch/hybrid restart does not match",
                 "ERP": "results change with the thread/PE layout across a restart",
                 "PET": "results change with OpenMP threading",
                 "PEM": "results change with the MPI task count",
                 "REP": "two identical runs do not reproduce",
                 "NCK": "results change with the number of instances",
                 "RCS": "ensemble members do not reproduce"}


def compare_failure(test: str, phase: str, text: str) -> str:
    kind = COMPARE_KINDS.get(test.split(".")[0].split("_")[0], "the test's two runs do not match")
    n = sum(int(x) for x in re.findall(r"of which\s+(\d+) had non-zero differences", text))
    return f"{kind} ({phase})" + (f": {n} fields differ" if n else "")


RANKNUM = re.compile(r"^\s*(?:[\w.\-]+\s+)?(\d+):\s")
SKIP_ROUTINE = re.compile(r"^(unknown|\?+|_*libc.*|main|.*abort.*|.*signal.*|backtrace|mpi.*|pmpi.*|.*libfabric.*"
                          r"|_*sched_yield|_*pthread.*|_*poll|_*nanosleep|_*usleep|.*futex.*|_*GI_.*|_*restore_rt)$", re.I)


def _frames(lines):
    fr = []
    for x in lines:
        y = RANK.sub("", x)
        if FRAME.search(y):
            fr.append(_clip(y))
        elif fr:
            break
    return fr


def _routines(frames):
    """Names of the frames that are not abort, MPI or libc machinery, innermost first."""
    out = []
    for f in frames:
        m = re.match(r"^\S+\s+[0-9A-Fa-f]{8,}\s+(\S+)\s+(\d+|Unknown)\s+(\S+)", f) or \
            re.search(r"#\d+\s+0x[0-9a-f]+ in (\S+?)(?:\s*\(.*?\))?(?: at (\S+?):(\d+))?\s*$", f)
        if not m or m.group(1) == "Routine" or SKIP_ROUTINE.match(m.group(1)):
            continue
        a, b = (m.group(2), m.group(3)) if f.lstrip()[:1] != "#" else (m.group(3), m.group(2))
        out.append(f"{m.group(1)} ({b.rsplit('/', 1)[-1]}:{a})" if a and b and a != "Unknown" else m.group(1))
    return out


def _ranges(nums):
    out, start = [], None
    for k, n in enumerate(nums):
        if start is None:
            start = n
        if k + 1 == len(nums) or nums[k + 1] != n + 1:
            out.append(f"{start}" if start == n else f"{start}-{n}")
            start = None
    return ", ".join(out[:6]) + (" ..." if len(out) > 6 else "")


def python_exception(text: str) -> str:
    """The exception that ended the last Python traceback in `text`, with the frame that raised it."""
    i = text.rfind("Traceback (most recent call last):")
    if i < 0:
        return ""
    frame, exc = None, ""
    for l in text[i:].splitlines()[1:]:
        m = re.match(r'\s+File "([^"]+)", line (\d+), in (\S+)', l)
        if m:
            if not m.group(1).startswith("<"):
                frame = (m.group(1).rsplit("/", 1)[-1], m.group(2), m.group(3))
            continue
        if l.strip() and not l[0].isspace():
            exc = l.strip()
            break
    if not exc:
        return ""
    where = f" (raised in {frame[2]} at {frame[0]}:{frame[1]})" if frame else ""
    exc = re.sub(r"(?<![\w.~-])(?:/[\w.+@~-]+){3,}", lambda m: "..." + m.group(0)[-60:], exc)  # long paths
    return _clip(exc[: MAX_LINE - len(where) - 3] + where)


def status_findings(text: str):
    """Failures a CIME TestStatus.log reports without a 'PHASE FAILED' line. -> (phase, lines, class)."""
    phase, lines, cls = "", [], ""
    if "TEST RESULTS SUMMARY" in text:  # ensemble statistical tests (RCS, MVK, PGN, TSC-style)
        g = lambda p: (re.search(p, text) or [None, "?"])[1].strip()
        failed, allowed = g(r"Variables Failed:\s*(\d+)"), g(r"Max Failed Variables:\s*(\d+)")
        if failed != "?" and (allowed == "?" or int(failed) > int(allowed)):
            names = re.findall(r"^(\w+):\s*\n\s+Result: p=", text, re.M)[:5]
            which, total = g(r"Statistical Test:\s*(.+)"), g(r"Variables to Test:\s*(\d+)")  # no backslash in f-strings before 3.12
            lines.append(f"ensemble statistical test ({which}) failed: {failed} of "
                         f"{total} variables differ (at most {allowed} allowed)"
                         + (f"; e.g. {', '.join(names)}" if names else ""))
            phase, cls = "STATISTICAL COMPARE", "statistical-diff"
    m = re.search(r"memleak detected, memory went from ([\d.]+) to ([\d.]+) in (.+)", text)
    if m:
        lines.append(f"memory leak detected: highwater went from {float(m[1]):.0f} to {float(m[2]):.0f} MB in {m[3].strip()}")
        phase, cls = phase or "MEMLEAK", cls or "memory-leak"
    if re.search(r"BFAIL baseline directory .* does not exist", text):
        lines.append("no baseline for this test: its baseline directory does not exist (a new test, or baselines not generated)")
        phase, cls = phase or "BASELINE", cls or "no-baseline"
    elif re.search(r"BFAIL some baseline files were missing", text):
        models = []
        cur = ""
        for l in text.splitlines():
            mm = re.match(r"\s*comparing model '(\w+)'", l)
            cur = mm.group(1) if mm else cur
            if cur and "had no compare counterpart" in l and cur not in models:
                models.append(cur)
        lines.append("baseline files are missing" + (f" for: {', '.join(models)}" if models else "")
                     + " (the test now writes history files its baseline does not have)")
        phase, cls = phase or "BASELINE", cls or "no-baseline"
    m = re.search(r"Job killed due to receiving signal (\d+) \((\w+)\)", text)
    if m:
        lines.append(f"job killed by {m[2]} (signal {m[1]}), usually the batch system's time limit")
        phase, cls = phase or "RUN", cls or ("time-limit" if m[1] == "15" else "")
    m = re.search(r"Could not locate testmod '?([^'\s]+)'?", text)
    if m:
        lines.append(f"Could not locate testmod '{m[1]}'")
        phase, cls = phase or "CREATE_NEWCASE", cls or "test-config"
    m = re.search(r"failed in phase '(\w+)' with exception '([^'\n]*)'", text)
    if m:
        lines.append(_clip(f"{m[1]} raised an exception: {m[2]}"))
        phase = phase or m[1]
    m = re.search(r"module command (.*?) failed with message:\s*\n(.*)", text)
    if m:
        lines.append(_clip(f"module command failed during setup: {m[2].strip()}"))
        phase, cls = phase or "SETUP", cls or "module-error"
    exc = python_exception(text)
    if exc:
        lines.append(exc)
    m = re.search(r"ERROR: (\w+) FAIL: (.*)", text)
    if m:
        phase = phase or m[1]
        if not lines:  # the launcher command line says nothing about the failure; keep its first word
            lines.append(_clip(re.sub(r"Command '(\S+)[^']*'", r"command '\1 ...'", m.group(0))))
    if exc and not phase:
        phase = "TEST SCRIPT"
    return phase, lines[:3], cls


def earlier_error(text: str) -> str:
    """A specific ERROR logged before the one that ended the test: often the root cause."""
    errs = [l.split("ERROR: ", 1)[-1].strip() for l in text.splitlines() if "ERROR: " in l]
    for e in errs[:-1]:
        if not re.match(r"Batched build failed|(RUN|BUILD|SUBMIT) FAIL|Job killed due to receiving signal|BFAIL", e):
            return _clip(e)[:200]
    return ""


def atm_progress(text: str) -> str:
    steps = re.findall(r"Atmosphere step = (\d+)", text)
    stamps = re.findall(r"model end-of-step timestamp: (\S+ \S+)", text)
    return (f"atmosphere step {steps[-1]}" + (f" (model time {stamps[-1]})" if stamps else "")) if steps else ""


def last_init(text: str) -> str:
    """The component a coupler log was initializing when it stopped, if it never reached a model date."""
    if re.search(r"model date", text):
        return ""
    comps = re.findall(r"Initialize component (\w+)", text)
    return comps[-1] if comps else ""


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


PHASE = re.compile(r"^\S+ \S+: (?P<phase>[A-Za-z_0-9]+)(?: \S+)? (?P<st>PASSED|FAILED|DIFF|PEND)\b.* for test")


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


def st_has(d) -> bool:
    """Whether the TestStatus.log errors already explain the failure (e.g. a Python exception)."""
    return any("(raised in " in t for e in (d.get("status") or {}).get("errors", []) for t in e["text"])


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
    status, logs, cpl_ok = {}, {}, Counter()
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
            if kind == "RUNDIR" and base.startswith("cpl.log.") and m.size < 20e6:
                text = _read(tf, m)  # small; says whether the model itself finished
                cpl_ok[test] += "SUCCESSFUL TERMINATION" in text
                if plain:
                    logs.setdefault(test, []).append((base, text))
                continue
            interesting = (kind == "EXEROOT" and ".bldlog." in base and plain) or \
                          (kind == "RUNDIR" and re.match(r"(e3sm|cpl|atm|lnd|ocn|ice|rof|glc|wav|esp|iac|homme_atm|homme)\.log\.", base) and plain)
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
        f_phase, f_lines, f_cls = status_findings(status.get(test, ""))
        if block:
            r = run_errors(block, limit=3)
            r["errors"] = r["errors"] or [{"line_no": 1, "text": [_clip(x) for x in block.splitlines()[:3] if x.strip()],
                                           "count": 1}]
            exc = python_exception(block)
            if exc:  # the last line of a Python traceback says what went wrong; its first lines never do
                r["errors"] = [{"line_no": 1, "text": [exc], "count": 1}]
            d["status"] = r
        elif f_lines:
            d["phase"] = phase = f_phase
            d["status"] = {"errors": [{"line_no": 1, "text": [x], "count": 1} for x in f_lines], "secondary": 0,
                           "traceback": [], "identical_tracebacks": 0, "more": 0}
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
                ct = re.findall(r"^\s*(\d+)/(\d+) Test +#\d+:", text, re.M)
                if ct:  # a ctest suite (HOMME): how far it got before the log ends
                    d["ctest"] = f"{ct[-1][0]} of {ct[-1][1]} ctest tests finished"
                if base.startswith("cpl.log"):
                    d["last_model_date"] = last_model_date(text)
                    d["last_init"] = last_init(text)
                if base.startswith("atm.log"):
                    d["atm_progress"] = atm_progress(text)
        st_text = status.get(test, "")
        d["earlier_error"] = earlier_error(st_text)
        if (phase or "").startswith("COMPARE_"):  # the test's own comparison, not the baseline one
            d["status"] = {"errors": [{"line_no": 1, "count": 1, "text": [compare_failure(test, phase, st_text)]}],
                           "secondary": 0, "traceback": [], "identical_tracebacks": 0, "more": 0}
            f_cls = "compare-fail"
        if cpl_ok[test] and "job killed by" in " ".join(f_lines) and not d["run"]:
            d["status"]["errors"].insert(0, {"line_no": 1, "count": 1, "text": [
                f"the model finished normally ({cpl_ok[test]} run{'s' if cpl_ok[test] > 1 else ''} reached SUCCESSFUL "
                "TERMINATION in cpl.log), then the job was killed during CIME's post-run steps, possibly by the batch "
                "time limit"]})
            f_cls = "post-run-kill"
        diff, models = compare_block(st_text)
        if f_cls == "compare-fail":
            diff, models = False, []
        d["diff_models"] = models
        if not phase and d["build"]:
            d["phase"] = "MODEL_BUILD"
        elif not phase and diff:
            d["phase"] = "BASELINE COMPARE"
        elif not phase and d["run"]:
            d["phase"] = "RUN (no final status: the job was probably killed)"
        if d["phase"] == "MODEL_BUILD" and not d["build"] and not st_has(d):
            d["note"] = "the failing build log was not uploaded with this build"
        elif not d["found"]:
            d["note"] = "this test's case is not in the build's log archive"
        blines = [m for b in d["build"] for f in b["failures"] for m in f["messages"] + [f["target"]]]
        rlines = [t for r in d["run"].values() for e in r["errors"] for t in e["text"]]
        st = [t for e in (d["status"] or {}).get("errors", []) for t in e["text"]]
        if d["phase"] == "BASELINE COMPARE":
            d["class"] = "baseline-diff"
        elif f_cls and not blines:
            d["class"] = f_cls
        elif blines and classify(blines, True) != "unknown":
            d["class"] = classify(blines, True)
        elif rlines and classify(rlines) != "unknown":
            # line numbers compare within one log: the model's main log decides, the others only when it is silent
            order = sorted(d["run"], key=lambda n: (not re.match(r"(e3sm|homme)\.log", n), n))
            d["class"], d["followed_by"] = "unknown", ""
            for n in order:
                d["class"], d["followed_by"] = classify_run(d["run"][n]["errors"])
                if d["class"] != "unknown":
                    break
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
        for c in r.get("before") or []:
            L.append(f"  just before, same rank: {c}")
        if r["traceback"]:
            L.append(f"  traceback" + (f" (same on {r['identical_tracebacks']} ranks)" if r["identical_tracebacks"] > 1 else "") + ":")
            L += [f"    {t}" for t in r["traceback"]]
        if r["secondary"]:
            L.append(f"  ({r['secondary']} follow-on abort/kill lines from other ranks omitted)")
        if r.get("flood"):
            L.append(f"  (preceded by {r['flood'][0]:,} repeated warnings like: {r['flood'][1]})")
    if d.get("diff_models"):
        L.append("baseline mismatch in: " + ", ".join(d["diff_models"]))
    if d.get("followed_by"):
        L.append(f"after the first error: {d['followed_by']}")
    if d.get("earlier_error") and d["earlier_error"] not in "\n".join(L):
        L.append(f"earlier error in TestStatus.log: {d['earlier_error']}")
    if d.get("note"):
        L.append(f"note: {d['note']}")
    if d.get("atm_progress"):
        L.append(f"atmosphere reached: {d['atm_progress']}")
    if d.get("ctest"):
        L.append(f"when the log ends: {d['ctest']}")
    if d.get("last_init"):
        L.append(f"stopped while the coupler was initializing: {d['last_init']}")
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
