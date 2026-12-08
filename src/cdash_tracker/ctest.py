"""Tests run directly by ctest (unit tests and baseline comparisons), read from their CDash output.

A case-framework test reports the phase that failed, and CDash shows it in the
test's details.  A standalone test only says "Failed"; what went wrong is in
its output.  Three kinds cover what such suites print:

  * a file comparison against a baseline (cprnc, or "Comparing files ... differ"):
    which fields differ, and which revisions wrote the two files;
  * a unit-test framework's report (Catch2, GoogleTest): the failing assertion,
    its source file and line, the exception message;
  * a crash: an uncaught exception, a fatal signal, an abort.

The digest has the same shape as the one read from log archives, so patterns,
incidents and the cause rules treat both alike.
"""
from __future__ import annotations

import re

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SRC = r"[\w./+\-]+\.(?:cpp|hpp|h|cxx|cc|c|cu|f90|F90|F|f|py)"
CATCH_FAIL = re.compile(rf"^\s*(?P<file>/?{SRC}):(?P<line>\d+): FAILED:\s*(?P<rest>.*)$")
GTEST_FAIL = re.compile(rf"^\s*(?P<file>/?{SRC}):(?P<line>\d+): Failure\s*$")
WHAT = re.compile(r"^\s*what\(\):\s*(.+)$")
TERMINATE = re.compile(r"terminate called after throwing an instance of '([^']+)'")
SIGNAL = re.compile(r"\b(SIG(?:SEGV|ABRT|FPE|BUS|ILL|KILL|TERM))\b(?: - ([^\n]+))?|Signal: (\w[\w ]*) \((\d+)\)")
CASES = re.compile(r"^test cases:\s*(\d+)\s*\|(?:\s*(\d+) passed\s*\|)?\s*(\d+) failed", re.M)
FROM = re.compile(r"^FROM: (\S+)", re.M)
COMPARE = re.compile(r"Comparing files: (\S+) and (\S+)")
MISSING_BASELINE = re.compile(r"Missing baselines?:?\s*(\S.*)|[Bb]aseline (?:file|directory) (\S+) (?:does not exist|not found)|"
                              r"(?:Could not|Cannot|Unable to) (?:open|find|read) (?:the )?baseline\S* ?(\S*)")
CONDITION = re.compile(r"FAILED CONDITION: '(.+)'")
GENERIC_ERR = re.compile(r"\b(?:ERROR|Error|error)\b[:!]\s*\S|Assertion .* failed|Kokkos::abort|\bFAIL(?:ED)?:\s*\S|"
                         r"EKAT ERROR|what\(\):|std::\w+_error|Segmentation fault|Floating point exception")
NOISE = re.compile(r"^\[[\w.\-]+:\d+\]|Primary job\s+terminated|mpirun detected|Per user-direction|Process name:|Exit code:|"
                   r"^-{20,}$|^={20,}$|^\.{20,}$|use-colour|^\s*$")


def _join(parts: list[str]) -> str:
    """Rejoin text a test framework wrapped at a fixed width (paths are cut mid-word)."""
    out = ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        out += p if not out or out.endswith(("/", "_", "-", ".")) and " " not in p else " " + p
    return out


def dir_keys(paths: list[str]) -> list[str]:
    """The last directories of a test's sources, as they would end a path in the repository.

    `/ci/checkout/components/x/src/physics/p3/tests/p3_tests.cpp` gives `src/physics/p3`: a change that
    edits a file under it edits the code this test checks, wherever the checkout was."""
    keys = []
    for p in paths:
        segs = [s for s in p.split("/")[:-1] if s]
        while segs and segs[-1].lower() in ("tests", "test", "unit_tests", "unit-tests"):
            segs.pop()
        if len(segs) >= 3:
            k = "/".join(segs[-3:])
            if k not in keys:
                keys.append(k)
    return keys[:4]


def digest(output: str) -> dict | None:
    """What a standalone test's output says about its failure, or None when it says nothing usable."""
    if not output:
        return None
    lines = [ANSI.sub("", l).rstrip() for l in output.splitlines()]
    text = "\n".join(lines)
    d = {"found": True, "phase": "TEST", "class": "unknown", "lines": [], "sources": [], "paths": [], "test_dirs": [],
         "missing_baselines": [], "build": [], "run": {}, "status": {}}

    # ---- a comparison with a baseline file
    cmp_ = COMPARE.search(text)
    differs = ("the two files seem to be DIFFERENT" in text or "reported differences between the files" in text
               or bool(cmp_ and re.search(r"Files (?:differ|are different|are NOT identical)", text)))
    if differs:
        d["class"] = "baseline-diff"
        n = re.search(r"A total number of\s+(\d+) fields were compared\s+of which\s+(\d+) had non-zero differences", text)
        rms = sorted(((float(v), k) for k, v in re.findall(r"^\s*RMS\s+(\S+)\s+\S+\s+NORMALIZED\s+([\d.Ee+-]+)", text, re.M)),
                     reverse=True)
        worst = ", ".join(f"{k} ({v:.1e})" for v, k in rms[:4])
        d["lines"].append("output differs from the baseline file" + (
            f": {n[2]} of {n[1]} fields differ" if n else "") + (f"; largest normalized RMS: {worst}" if worst else ""))
        g = re.search(r"Attribute git_version from file1: (\w+)\s+does not match that found on file2: (\w+)", text)
        if g:
            d["lines"].append(f"tested revision {g[1][:10]}, baseline written at revision {g[2][:10]}")

    # ---- a unit-test framework's failed assertions
    fails = []
    for i, l in enumerate(lines):
        m = CATCH_FAIL.match(l) or GTEST_FAIL.match(l)
        if not m:
            continue
        body = []
        for x in lines[i + 1: i + 14]:
            if CATCH_FAIL.match(x) or GTEST_FAIL.match(x) or re.match(r"^-{20,}$|^={20,}$|^BACKTRACE:", x) or x.startswith(" For test "):
                break
            body.append(x)
        msg = _join([m.groupdict().get("rest") or ""] + [b for b in body if b.strip()])
        msg = re.sub(r"^due to unexpected exception with message:\s*", "exception: ", msg)
        msg = re.sub(r"^due to a fatal error condition:\s*", "fatal: ", msg)
        fails.append({"file": m["file"], "line": int(m["line"]), "message": msg[:300]})
    for fl in fails:
        if fl["file"] not in d["paths"]:
            d["paths"].append(fl["file"])
    seen = set()
    for fl in fails:
        key = (fl["file"].rsplit("/", 1)[-1], fl["message"])
        if key in seen:
            continue
        seen.add(key)
        if len(seen) <= 3:
            d["lines"].append(f"{fl['file'].rsplit('/', 1)[-1]}:{fl['line']}: {fl['message'] or 'assertion failed'}")
    for m in MISSING_BASELINE.finditer(text):
        tail = _join([next(g for g in m.groups() if g is not None)] + [
            x for x in text[m.end():].split("\n")[1:2] if x.startswith("  ") and x.strip() and " " not in x.strip()])
        name = tail.strip().rsplit("/", 1)[-1]
        if name and name not in d["missing_baselines"]:
            d["missing_baselines"].append(name)
    cases = CASES.search(text)
    if cases:
        d["lines"].append(f"{cases[3]} of {cases[1]} test cases failed")

    # ---- crashes and anything else that reads like an error
    what = [m[1].strip() for m in map(WHAT.match, lines) if m]
    term = TERMINATE.search(text)
    sig = SIGNAL.search(text)
    signame = (sig.group(1) or f"signal {sig.group(4)} ({sig.group(3).strip()})") if sig else ""
    if term or what:
        d["lines"].append(f"uncaught {term[1] if term else 'exception'}" + (f": {what[0][:200]}" if what else ""))
    if sig and not any("fatal: " in x for x in d["lines"]):
        d["lines"].append(f"killed by {signame}")
    if not d["lines"]:
        hit = next((l.strip() for l in lines if GENERIC_ERR.search(l) and not NOISE.search(l)), "")
        if hit:
            d["lines"].append(hit[:300])
    if not d["lines"]:
        return None

    blob = "\n".join(d["lines"]) + "\n" + "\n".join(what)
    if d["class"] == "unknown":
        d["class"] = ("no-baseline" if d["missing_baselines"] else
                      "floating-point" if re.search(r"SIGFPE|FPE Intercepted|[Ff]loating.point exception", blob + signame) else
                      "segfault" if re.search(r"SIGSEGV|SIGBUS|Segmentation fault", blob + signame) else
                      "assertion" if fails or term or what or "SIGABRT" in signame or "Assertion" in blob else "model-abort")
    named = re.findall(r"\b([\w\-]+\.(?:cpp|hpp|cxx|cc|cu|F90|f90|F)):\d+", "\n".join(lines[-400:]))
    d["sources"] = sorted({p.rsplit("/", 1)[-1] for p in d["paths"]} | set(named))[:20]
    d["test_dirs"] = dir_keys(d["paths"]) or dir_keys([p + "/x" for p in FROM.findall(text)[:1]])
    return d


def render(d: dict) -> str:
    out = [f"failed phase: TEST (standalone); class: {d['class']}"]
    out += [f"[test output] {l}" for l in d["lines"]]
    if d["missing_baselines"]:
        out.append("no baseline for this test: " + ", ".join(d["missing_baselines"][:4]))
    if d["test_dirs"]:
        out.append("test sources: " + ", ".join(d["test_dirs"][:2]))
    return "\n".join(out)
