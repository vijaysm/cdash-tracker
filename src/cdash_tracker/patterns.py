"""Group log digests from many days into recurring error patterns (patterns.html, patterns.json).

A pattern is an error class plus a normalized signature: the first real error
line of the digest with paths, addresses, job ids, ranks and times removed, and
for crashes the top frame of the stack trace that is not abort machinery.  The
same error on two machines, compilers or days lands in one pattern, so the page
shows which errors keep coming back and which are new, and each pattern carries
the causes and changes the tracker attributed it to (labels for training).
"""
from __future__ import annotations

import collections
import datetime as _dt
import html
import json
import re
from pathlib import Path

from .rerun import inject

PATTERN_DAYS = 14
MAX_SIG = 150

# Lines that say a failure happened without saying what it was.
GENERIC = re.compile(
    r"shr_abort|MPI_ABORT|^ENDRUN:?\s*$|Image\s+PC\s+Routine|^srun:|BUILD FAIL: build \w+ failed|Batched build failed"
    r"|Could not find all inputdata|^Traceback \(most recent|MPICH ERROR|^ERROR: Unknown error|^Loading input file"
    r"|You may or may not see output|forrtl: error \(78\)|process killed \(SIGTERM\)|^\s*$"
    r"|ERROR: \w+ FAIL: command|^-+$|See log file for details", re.I)
TRACE_SKIP = re.compile(r"shr_abort|endrun|abort|backtra|^unknown$|libc|^_+libc|^mpi|^pmpi|signal|^\?+$|^main$|traceback", re.I)
INTEL_FRAME = re.compile(r"^\s*\S+\s+[0-9A-Fa-f]{12,16}\s+(\S+)\s+(\S+)\s+(\S+)\s*$")
GDB_FRAME = re.compile(r"#\d+\s+0x[0-9a-f]+\s+in\s+(\S+?)(?:\s*\(.*?\))?(?:\s+at\s+(\S+?):(\d+))?\s*$")
SRC = re.compile(r"^\s*\[([^\]]+)\]\s*(?:\(x\d+\)\s*)?(.*)$")


def normalize(text: str) -> str:
    """Strip what differs between occurrences of the same error: paths, addresses, ids, times, ranks."""
    t = text.strip().strip("'\"")
    t = re.sub(r"(?<![\w.~-])(?:/[\w.+@~-]+)+/([\w.+@~-]+)", r"\1", t)  # absolute paths -> file names
    t = re.sub(r"^ENDRUN:\s*", "", t)
    t = re.sub(r"0x[0-9a-fA-F]+", "0x?", t)
    t = re.sub(r"\[?\d{4}-\d\d-\d\dT[\d:.]+\]?", "", t)  # ISO times
    t = re.sub(r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \w{3} +\d+ [\d:]+ \d{4}\b", "", t)
    t = re.sub(r"\b[Rr]ank \d+", "rank N", t)
    t = re.sub(r"\b(?:nid|chr-|x)\d{3,}\w*", "NODE", t)
    t = re.sub(r"\b\d{5,}(?:\.\d+)?\b", "N", t)  # job ids, pids, large counters
    t = re.sub(r"(\.\w+:\d+):\d+:", r"\1:", t)  # drop column numbers
    t = re.sub(r":?\s*(?:No such file or directory|file not found)", " not found", t)
    t = re.sub(r"[`'\"]", "", t)
    t = re.sub(r"\s+", " ", t).strip(" :|-")
    return t[:MAX_SIG]


def _lines(digest: str):
    """(source, [segments]) for each sourced line of a digest; segments are the ' | '-joined log lines."""
    for ln in digest.split("\n")[1:]:
        m = SRC.match(ln)
        if m:
            yield m.group(1), [s.strip() for s in m.group(2).split(" | ")]


def _primary(digest: str) -> str:
    for _src, segs in _lines(digest):
        for i, s in enumerate(segs):
            if i and not re.match(r"(?:ERROR|.*error|.*Error|.*fatal|.*FATAL|.*abort)", s):
                break  # later segments are context lines, used only when they carry an error
            if not GENERIC.search(s):
                return s
    return ""


def _top_frame(digest: str) -> str:
    seen = False
    for ln in digest.split("\n"):
        if "traceback" in ln:
            seen = True
            continue
        if not seen:
            continue
        m = INTEL_FRAME.match(ln)
        if m and m.group(1) != "Routine":
            routine, line, src = m.groups()
            if not TRACE_SKIP.search(routine):
                return f"{routine} ({src}:{line})" if line != "Unknown" else routine
            continue
        m = GDB_FRAME.search(ln)
        if m:
            routine, src, line = m.groups()
            if not TRACE_SKIP.search(routine):
                return f"{routine} ({src.rsplit('/', 1)[-1]}:{line})" if src else routine
            continue
        if ln and not ln.startswith(" "):
            seen = False
    return ""


def signature(row: dict) -> str:
    """A short, stable description of the error in a digest row, for grouping across builds and days."""
    cls, dg = row.get("class") or "unknown", row.get("digest") or ""
    head = dg.split("\n", 1)[0]
    phase = (re.search(r"failed phase: ([^;(]+)", head) or [None, "unknown"])[1].strip()
    if "TEST (standalone)" in head:  # a unit test or file comparison run by ctest (see ctest.py)
        if cls == "baseline-diff":
            return "output file differs from its baseline"
        if cls == "no-baseline":
            m = re.search(r"no baseline for this test: (.+)", dg)
            return "no baseline for " + (m[1].strip() if m else "this test")
        first = next((l.split("] ", 1)[1] for l in dg.split("\n")[1:] if l.startswith("[test output] ")), "")
        w = re.search(r"uncaught ((?:\w+::)*\w+)(?:: (.*))?", dg)
        if w:  # the exception says more than the line that happened to be running
            return normalize(f"uncaught {w[1]}" + (f": {w[2]}" if w[2] else "") + (f" (at {first.split(': ')[0]})" if first else ""))
        return normalize(first) or "standalone test failed"
    if cls == "baseline-diff":
        m = re.search(r"baseline mismatch in: (.+)", dg)
        return "baseline mismatch in " + (", ".join(sorted(c.strip() for c in m[1].split(","))) if m else "?")
    if cls == "statistical-diff":
        m = re.search(r"ensemble statistical test \(([^)]+)\)", dg)
        return f"ensemble statistical test ({m[1] if m else '?'}) failed: distributions differ from the baseline"
    if cls == "no-baseline":
        m = re.search(r"baseline files are missing(?: for: ([\w, ]+))?", dg)
        models = sorted(x.strip() for x in (m[1] or "").split(",") if x.strip()) if m else []
        return f"baseline files missing for {', '.join(models)}" if models else "no baseline for this test"
    if cls == "compare-fail":
        m = re.search(r"\] (.+? \(COMPARE_\w+\))", dg)
        return m[1] if m else "the test's own comparison failed"
    if cls == "post-run-kill":
        return "job killed after the model finished (CIME post-run steps)"
    if cls in ("disk-full", "filesystem", "module-error", "mpi-network"):
        prim = _primary(dg)
        return normalize(f"{cls.replace('-', ' ')}: {prim}" if prim else cls.replace("-", " "))
    if cls == "memory-leak":
        return "memory leak detected (highwater memory grew during the run)"
    if cls == "silent-failure":
        m = re.search(r"killed \(SIGTERM\) while in ([^;\n]+)", dg)
        return normalize("ranks stopped without an error message; the others were killed"
                         + (f" while in {m[1]}" if m else ""))
    if cls == "process-killed":
        m = re.search(r"stopped while the coupler was initializing: (\w+)", dg)
        return "a process was killed (signal 9)" + (f" while initializing {m[1]}" if m else "")
    if cls == "python-error":
        m = re.search(r"\] (\w+(?:Error|Exception)\w*): ?(.*?)(?: \(raised in (.+?)\))?$", dg, re.M)
        if m:  # exception type, message without paths, and the frame that raised it
            msg = re.sub(r"\s*\S*(?:\.\.\.|/)\S*", "", m[2]).strip(" :")
            msg = re.sub(r"(?:\s+(?:in|or|at|from|and|to))+$", "", msg)
            return normalize(f"{m[1]}: {msg}" + (f" (raised in {m[3]})" if m[3] else ""))
    if cls == "missing-input":
        files = sorted({f.rsplit("/", 1)[-1] for f in re.findall(r"missing file \w+ = '([^']+)'", dg)})
        if files:  # the file names themselves identify the problem, dates included
            why = " (download failed: disk quota exceeded)" if re.search(r"quota exceeded|No space left", dg, re.I) else ""
            return ("missing input " + ", ".join(files[:3]) + (f" +{len(files) - 3}" if len(files) > 3 else "")) + why
    build = re.findall(r"FAILED (?:\[code=\d+\] )?(\S+)", dg)
    target = ""
    if build:
        t = build[0]
        m = re.search(r"\[([^\]:]+)(?::\d+)?: ([^\]]+)\]", t + " " + dg.split(t, 1)[1][:400]) if "gmake" in t else None
        t = m[2] if m else t
        lib = re.search(r"CMakeFiles/([\w.+-]+)\.dir/", t)
        target = re.sub(r"\.o$", "", t.rsplit("/", 1)[-1])
    killed = re.search(r"Killed signal|terminated by kill signal|TERMINATED by signal 9|signal 9|died due to signal 9", dg)
    if cls == "compiler-killed" or (build and killed):
        what = f"library {lib[1]}" if lib else target  # one row per library, not per object file
        return normalize(f"compiler killed building {what}" if what else "compiler killed")
    if cls == "time-limit":
        extra = [w for w, p in (("segfault", r"SIGSEGV|Segmentation"), ("floating-point exception", r"SIGFPE|floating"),
                                ("out of memory", r"oom|out of memory")) if re.search(p, dg, re.I)]
        if "job killed by SIGTERM" in dg:
            ct = re.search(r"when the log ends: \d+ of (\d+) ctest", dg)
            return "job killed by SIGTERM (likely the time limit)" + (" during a ctest suite" if ct else "")
        return "job hit its time limit" + (" after " + " and ".join(extra) if extra else "")
    if build:  # compile and link errors: the first indented compiler message under the failed target
        rest = dg.split(build[0], 1)[1].split("\n")
        msg = next((x.strip() for x in rest[1:8] if x.startswith("    ") and re.search(r"error|undefined|fatal|severe", x, re.I)
                    and not re.search(r"\d+ inform, \d+ warnings", x)), "")
        if msg:  # an error located in another file (a header, a module) is the same error whatever includes it
            located = re.search(r"[\w.+-]+\.\w+[:(]\d+", msg)
            return normalize(msg if located or not target or target in msg else f"{msg} (building {target})")
        what = f"library {lib[1]}" if lib else target
        return normalize(f"build failed in {what}; no compiler message was captured")
    prim = _primary(dg)
    frame = "" if cls in ("missing-input", "build-config") else _top_frame(dg)
    if prim:
        sig = normalize(prim)
        if frame and not re.search(r"at line \d+|\.\w+:\d+", sig) and frame.split(" ")[0].lower()[:12] not in sig.lower():
            sig = normalize(f"{sig} in {frame}")
        return sig
    if frame:
        return normalize(f"{cls} in {frame}")
    note = re.search(r"^note: (.+)$", dg, re.M)
    return f"no error found in the logs ({phase} phase)" + (f"; {note[1]}" if note else "")


def load_rows(reports_dir: Path, days: int = PATTERN_DAYS) -> tuple[list[str], list[dict]]:
    files = sorted(reports_dir.glob("digests-*.jsonl"))[-days:]
    dates, rows, seen = [], [], set()
    for p in files:
        dates.append(p.stem.split("-", 1)[1])
        for ln in p.read_text().splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            key = (r.get("date"), r.get("site"), r.get("build"), r.get("test"))
            if key in seen:  # a test reported twice in one day (e.g. two CDash entries) counts once
                continue
            seen.add(key)
            rows.append(r)
    return dates, rows


def build_patterns(dates: list[str], rows: list[dict]) -> list[dict]:
    groups: dict[str, dict] = {}
    for r in rows:
        sig = r.get("signature") or signature(r)
        cls = r.get("class") or "unknown"
        g = groups.setdefault(sig, {"classes": collections.Counter(), "signature": sig, "per_day": collections.Counter(),
                                           "sites": collections.Counter(), "builds": set(), "tests": {},
                                           "causes": collections.Counter(), "named": collections.Counter(),
                                           "candidates": collections.Counter(), "labelled": 0, "example": "",
                                           "example_of": ""})
        g["classes"][cls] += 1
        g["per_day"][r["date"]] += 1
        g["sites"][r.get("site", "")] += 1
        g["builds"].add(f"{r.get('site')} / {r.get('build')}")
        g["tests"][(r.get("site", ""), r.get("build", ""), r.get("test", ""))] = (r["date"], r.get("url", ""))
        g["causes"][r.get("cause") or "unknown"] += 1
        a = r.get("attribution") or {}
        if a.get("status") in ("named", "set"):
            g["labelled"] += 1
            for i in a.get("ids", []):
                g["named"][i] += 1
        else:
            for i in (a.get("ids") or [])[:3]:
                g["candidates"][i] += 1
        if len(r.get("digest", "")) > len(g["example"]) or r["date"] >= max(g["per_day"]):
            g["example"], g["example_of"] = r.get("digest", "")[:2500], f"{r['date']} {r.get('site')} :: {r.get('test')}"
    out = []
    latest = dates[-1] if dates else ""
    for g in groups.values():
        seen_days = sorted(g["per_day"])
        out.append({
            "class": g["classes"].most_common(1)[0][0], "signature": g["signature"],
            "per_day": {d: g["per_day"].get(d, 0) for d in dates},
            "days_seen": len(seen_days), "first_seen": seen_days[0], "last_seen": seen_days[-1],
            "in_latest": latest in g["per_day"], "new": seen_days[0] == latest and len(dates) > 1,
            "occurrences": sum(g["per_day"].values()), "n_tests": len(g["tests"]), "n_builds": len(g["builds"]),
            "sites": dict(g["sites"].most_common()),
            "tests": [{"site": s, "build": b, "test": t, "last": d, "url": u}
                      for (s, b, t), (d, u) in sorted(g["tests"].items(), key=lambda x: (-int(x[1][0] == latest), x[0]))][:60],
            "causes": dict(g["causes"].most_common()), "named": dict(g["named"].most_common(5)),
            "candidates": dict(g["candidates"].most_common(5)), "labelled": g["labelled"],
            "example": g["example"], "example_of": g["example_of"],
        })
    out.sort(key=lambda p: (not p["in_latest"], -p["days_seen"], -p["n_tests"]))
    return out


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#f6f5f1;--card:#fff;--ink:#1c1b19;--mut:#6a6862;--line:#e2dfd6;--new:#b3261e;--newbg:#fbe9e7;--ok:#1d6b45;--okbg:#e3f3ea;--warn:#8a5a00;--warnbg:#fbf0d3;--acc:#1f5fa8;--accbg:#e6eff9}
@media(prefers-color-scheme:dark){:root{--bg:#161614;--card:#1f1f1c;--ink:#ecebe6;--mut:#a09d94;--line:#34332e;--new:#ff8a80;--newbg:#3a1c1a;--ok:#7fd3a4;--okbg:#17301f;--warn:#f0c264;--warnbg:#33290f;--acc:#8ab8ee;--accbg:#18283b}}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1400px;margin:0 auto;padding:20px 14px 50px}h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:22px 0 8px}
a{color:var(--acc);text-decoration:none}.sub,.why{color:var(--mut);font-size:12.5px}
input{font:inherit;padding:7px 9px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);width:min(420px,100%)}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:12px 0}
button{font:inherit;font-size:12.5px;border:1px solid var(--line);background:var(--card);color:var(--ink);border-radius:99px;padding:3px 10px;cursor:pointer}
button.on{background:var(--accbg);color:var(--acc);border-color:var(--acc)}
.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--mut);font-weight:500;white-space:nowrap}td.n{text-align:center;font-variant-numeric:tabular-nums}.z{color:var(--mut)}
.chip{font-size:11.5px;border-radius:99px;padding:1px 8px;white-space:nowrap;background:var(--accbg);color:var(--acc)}
.new{background:var(--newbg);color:var(--new)}.ok{background:var(--okbg);color:var(--ok)}.warn{background:var(--warnbg);color:var(--warn)}
.nw{white-space:nowrap}.sig{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;word-break:break-word}
pre{font-size:11.5px;white-space:pre-wrap;word-break:break-word;background:var(--bg);padding:8px;border-radius:6px;margin:6px 0 0;max-height:360px;overflow:auto}
details>summary{cursor:pointer}/*__RERUN_CSS__*/details.tests{margin-top:4px}ul.tl{margin:4px 0 0;padding-left:18px;font-size:12.5px}ul.tl li{margin:2px 0;word-break:break-all}ul.tl a{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
</style></head><body><main>
<h1 id="h"></h1><div id="rerun"></div><div class="sub" id="sub"></div>
<h2>Failing tests by error class</h2>
<div class="scroll" id="classes"></div>
<h2>Error patterns</h2>
<div class="bar"><input id="q" type="search" placeholder="Filter by error text, machine, test or PR"><span id="chips"></span></div>
<div class="scroll" id="view"></div>
<p class="why" id="foot"></p>
</main>
<script id="data" type="application/json">__DATA__</script>
<script>
const S=JSON.parse(document.getElementById('data').textContent),$=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const days=S.days;let show='all';
$('h').textContent=`${S.project}: recurring error patterns, ${days[0]} to ${days[days.length-1]}`;
$('sub').innerHTML=`Each pattern is one error, read from the build and run logs and normalized so the same error on different machines, compilers and days is one row. Day columns count failing tests with that error. <a href="index.html">Latest report</a> &middot; <a href="summary.html">cause summary</a> &middot; <a href="history.html">failure history</a> &middot; <a href="archive.html">archive</a> &middot; <a href="patterns.json" target="_blank" rel="noopener">patterns.json</a>`;
$('foot').textContent=`Generated ${S.generated} from ${S.n_rows} log digests. "Labelled" counts failures whose cause the tracker named with confidence; those are the examples to use for training and evaluation.`;
const cls={};for(const p of S.patterns){const c=cls[p.class]??={per:Object.fromEntries(days.map(d=>[d,0])),n:0};for(const d of days)c.per[d]+=p.per_day[d];c.n++}
$('classes').innerHTML=`<table><tr><th>Class</th><th>Patterns</th>${days.map(d=>`<th>${esc(d.slice(5))}</th>`).join('')}</tr>`+Object.entries(cls).sort((a,b)=>b[1].per[days[days.length-1]]-a[1].per[days[days.length-1]]||b[1].n-a[1].n).map(([k,c])=>`<tr><td><a href="#" data-c="${esc(k)}">${esc(k)}</a></td><td class="n">${c.n}</td>${days.map(d=>`<td class="n${c.per[d]?'':' z'}">${c.per[d]}</td>`).join('')}</tr>`).join('')+'</table>';
$('classes').addEventListener('click',e=>{const c=e.target.dataset.c;if(c){e.preventDefault();$('q').value=c;render()}});
const F={all:['All',p=>1],latest:['In latest report',p=>p.in_latest],recurring:['Seen on 2+ days',p=>p.days_seen>1],new:['New today',p=>p.new],gone:['Not seen today',p=>!p.in_latest]};
$('chips').innerHTML=Object.entries(F).map(([k,[l]])=>`<button data-f="${k}">${l}</button>`).join(' ');
$('chips').addEventListener('click',e=>{if(e.target.dataset.f){show=e.target.dataset.f;render()}});
const ext=(u,t)=>u?`<a href="${esc(u)}" target="_blank" rel="noopener">${esc(t)}</a>`:esc(t);
// a test's CDash page, or a CDash search for that test on that day and machine when the page link was not recorded
const turl=x=>x.url||(S.cdash?`${S.cdash}/queryTests.php?project=${encodeURIComponent(S.cdash_project)}&date=${x.last}&filtercount=2&showfilters=1&filtercombine=and&field1=testname&compare1=61&value1=${encodeURIComponent(x.test)}&field2=site&compare2=61&value2=${encodeURIComponent(x.site)}`:'');
const tlist=p=>`<ul class="tl">${p.tests.map(x=>`<li>${ext(turl(x),x.test)} <span class="why">${esc(x.site)} / ${esc(x.build)} &middot; last ${esc(x.last.slice(5))}</span></li>`).join('')}</ul>${p.n_tests>p.tests.length?`<div class="why">+${p.n_tests-p.tests.length} more</div>`:''}`;
const ids=o=>Object.entries(o).map(([i,n])=>S.changes[i]?`${ext(S.changes[i].url,i)} <span class="why">${esc(S.changes[i].author)}</span>`:esc(i)).join(', ');
function render(){for(const b of $('chips').children)b.classList.toggle('on',b.dataset.f===show);
 const q=$('q').value.trim().toLowerCase();
 const ps=S.patterns.filter(F[show][1]).filter(p=>!q||[p.class,p.signature,Object.keys(p.sites).join(' '),p.tests.map(x=>x.test).join(' '),Object.keys(p.named).join(' '),Object.keys(p.candidates).join(' ')].join(' ').toLowerCase().includes(q));
 if(!ps.length){$('view').innerHTML='<p style="padding:14px" class="why">Nothing matches.</p>';return}
 $('view').innerHTML=`<table><tr><th>Error</th><th>Class</th><th>Machines</th>${days.map(d=>`<th>${esc(d.slice(5))}</th>`).join('')}<th>Tests</th><th>Seen</th><th>Causes</th><th>Attributed to</th></tr>`+ps.map(p=>`<tr><td><details><summary class="sig">${esc(p.signature)}</summary><div class="why" style="margin-top:6px">Example: ${esc(p.example_of)}</div><pre>${esc(p.example)}</pre></details><details class="tests"><summary class="why">${p.n_tests} test${p.n_tests>1?'s':''} on CDash</summary>${tlist(p)}</details></td><td><span class="chip">${esc(p.class)}</span></td><td>${Object.entries(p.sites).map(([s,n])=>`<span class="nw">${esc(s)} <span class="why">${n}</span></span>`).join('<br>')}</td>${days.map(d=>`<td class="n${p.per_day[d]?'':' z'}">${p.per_day[d]||'&middot;'}</td>`).join('')}<td class="n">${p.n_tests}</td><td>${p.new?'<span class="chip new">new today</span>':p.in_latest?`<span class="chip warn">${p.days_seen} day${p.days_seen>1?'s':''}</span>`:'<span class="chip ok">not today</span>'}<div class="why nw">since ${esc(p.first_seen.slice(5))}</div></td><td>${Object.entries(p.causes).map(([c,n])=>`<span class="nw">${esc(c)} <span class="why">${n}</span></span>`).join('<br>')}</td><td>${Object.keys(p.named).length?ids(p.named)+` <span class="why">(${p.labelled} labelled)</span>`:Object.keys(p.candidates).length?'<span class="why">candidates: </span>'+ids(p.candidates):'<span class="why">none</span>'}</td></tr>`).join('')+'</table>'}
$('q').addEventListener('input',render);render();
/*__RERUN_JS__*/
rerunWidget($('rerun'),S.rerun_url,S.generated);
</script></body></html>
"""


def write_patterns(site: Path, reports_dir: Path, days: int = PATTERN_DAYS, rerun_url: str = "") -> Path | None:
    dates, rows = load_rows(reports_dir, days)
    if not rows:
        return None
    patterns = build_patterns(dates, rows)
    project, changes, cdash, cproject = "", {}, "", ""
    for p in sorted(reports_dir.glob("report-*.json"))[-days:]:
        try:
            r = json.loads(p.read_text())
        except ValueError:
            continue
        meta = r.get("meta", {})
        project, cdash, cproject = meta.get("project", project), meta.get("cdash_url", cdash), meta.get("cdash_project", cproject)
        for i, c in (r.get("changes") or {}).items():
            changes[i] = {"url": c.get("url", ""), "author": c.get("author", "")}
    used = {i for p in patterns for i in list(p["named"]) + list(p["candidates"])}
    data = {"project": project, "rerun_url": rerun_url, "cdash": cdash, "cdash_project": cproject or project, "days": dates, "patterns": patterns, "n_rows": len(rows),
            "changes": {i: c for i, c in changes.items() if i in used},
            "generated": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")}
    (site / "patterns.json").write_text(json.dumps(data, indent=1))
    page = inject(PAGE).replace("__TITLE__", html.escape(f"{project} CDash: error patterns")).replace(
        "__DATA__", json.dumps(data, separators=(",", ":")).replace("</", "<\\/"))
    (site / "patterns.html").write_text(page)
    return site / "patterns.html"
