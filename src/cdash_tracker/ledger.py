"""Failures as entities over time (ledger.json, history.html).

A daily report compares two days and looks back one week.  The ledger keeps
one record per (machine, build, test) across all reports: when the failure
opened, when it was last seen, when and how it closed, and every earlier
episode.  That gives what a window of days cannot: the age of a failure that
is older than the window, the time it took to fix, a failure that came back
after it was fixed, and a test that fails every few days.

The ledger is a pure function of the reports applied in date order.  It keeps
the state before the latest day next to the current state, so re-running the
latest day (new results came in) starts again from the day before instead of
counting the day twice.  A report for an older day does not change it.
"""
from __future__ import annotations

import copy
import datetime as dt
import html
import json
import re
import statistics
from pathlib import Path

from .incidents import signature_of
from .rerun import inject

VERSION = 2
GONE_AFTER = 14      # days a build may be absent before its open failures are closed as "gone"
KEEP_CLOSED = 180    # days a closed record is kept
MAX_EPISODES = 8     # episodes kept per record (the count of all episodes is kept apart)
REGRESS_WITHIN = 7   # an episode that opens this soon after the last one closed is a regression
FLAKY = (3, 30)      # this many episodes within this many days: intermittent
NAME = re.compile(r"report-(\d{4}-\d\d-\d\d)-vs-(\d{4}-\d\d-\d\d)\.json$")


def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def _days(a: str, b: str) -> int:
    return (_d(b) - _d(a)).days


def fingerprint(f: dict) -> str:
    """How a test differs from its baseline: how many fields differ, in how many files.

    The counts come from cprnc's summary lines, which CDash keeps whole.  The per-field RMS values are not
    used: CDash shows an excerpt of long outputs, and the excerpt is not the same every day.  A deterministic
    test gives the same fingerprint until its answers change again in a way that reaches another field."""
    bl = f.get("baseline") or {}
    if f.get("kind") != "diff" or not bl.get("fields_differing"):
        return ""
    return f"{bl['fields_differing']} fields in {bl.get('files_differing') or '?'} files"


def key_of(f: dict) -> str:
    return f"{f['site']} | {f['buildname']} | {f['test']}"


def report_files(reports_dir: Path) -> dict[str, Path]:
    """Day -> its report (the one against the latest reference day)."""
    best: dict[str, tuple[str, Path]] = {}
    for p in reports_dir.glob("report-*.json"):
        m = NAME.search(p.name)
        if m and (m[1] not in best or m[2] > best[m[1]][0]):
            best[m[1]] = (m[2], p)
    return {d: p for d, (_, p) in best.items()}


def _open(e: dict) -> dict | None:
    ep = e["episodes"][-1] if e["episodes"] else None
    return ep if ep and not ep.get("closed") else None


def _close(ep: dict, day: str, how: str) -> None:
    ep["closed"], ep["how"] = day, how
    ep["days_open"] = max(1, _days(ep["opened"], day))


def apply(entries: dict, res: dict) -> dict:
    """Fold one day's report into the records (in place). -> entries"""
    meta = res["meta"]
    day, window = meta["date"], (meta.get("days") or [meta["date"]])[0]
    complete = {}  # "site | build" -> True when the build ran today and reported the usual number of tests
    for b in res.get("builds") or []:
        c = b.get("cur")
        if c:
            complete[f"{b['site']} | {b['buildname']}"] = not (c.get("stale_days") or c.get("blind") or c.get("partial"))
    touched = set()
    for f in res["failures"]:
        k = key_of(f)
        e = entries.get(k)
        if f["category"] == "fixed":
            ep = e and _open(e)
            if ep and ep["last_seen"] < day:
                _close(ep, day, (f.get("resolution") or {}).get("how") or "passes")
                ep["fixed_by"] = (f.get("resolution") or {}).get("ids") or []
                touched.add(k)
            continue
        if e is None:
            e = entries[k] = {"site": f["site"], "buildname": f["buildname"], "test": f["test"], "episodes": [], "n_episodes": 0}
        ep = _open(e)
        carried = bool(f.get("stale_days"))
        if ep is None:
            onset = f.get("onset") or {}
            last_closed = e["episodes"][-1]["closed"] if e["episodes"] else ""
            known = bool(onset.get("known") and onset.get("day"))
            opened = onset["day"] if known else window
            if last_closed and opened <= last_closed:  # the record says it passed since then: this is a new episode
                opened, known = (f.get("ran_on") or day) if carried else day, True
                opened = max(opened, last_closed)
            ep = {"opened": opened, "opened_known": known or bool(last_closed), "last_seen": opened, "days_seen": 0}
            e["episodes"].append(ep)
            e["n_episodes"] += 1
            del e["episodes"][:-MAX_EPISODES]
        if not carried and ep["last_seen"] <= day:
            ep["days_seen"] += ep["last_seen"] < day or ep["days_seen"] == 0
            ep["last_seen"] = day
        ep["carried"] = carried
        cause, attr = f.get("cause") or {}, f.get("attribution") or {}
        ep.update({
            "kind": f["kind"], "signature": f.get("signature") or signature_of(f)[1], "class": f.get("digest_class") or (f.get("error") or {}).get("class") or "",
            "cause": cause.get("type") or "", "cause_label": cause.get("label") or "",
            "ids": (cause.get("ids") if cause.get("ids") is not None else attr.get("ids") or [])[:3],
            "named": attr.get("status") == "named" or cause.get("type") == "expected",
        })
        fp, bless = fingerprint(f), (f.get("baseline") or {}).get("bless_sha") or ""
        if fp and not carried:
            # same baselines, another difference: the answers changed again while the test was already failing
            if ep.get("fp") and ep["fp"] != fp and ep.get("fp_bless", "") == bless and ep.get("fp_day", "") < day:
                ep["fp_changes"] = (ep.get("fp_changes") or [])[-(MAX_EPISODES - 1):] + [{"day": day, "from": ep["fp"], "to": fp}]
            if ep.get("fp_day", "") <= day:
                ep["fp"], ep["fp_bless"], ep["fp_day"] = fp, bless, day
        e["url"], e["group"] = f.get("url") or e.get("url", ""), f.get("group") or e.get("group", "")
        touched.add(k)
    for k, e in entries.items():  # open records that today's report does not mention
        ep = _open(e)
        if ep is None or k in touched:
            continue
        b = f"{e['site']} | {e['buildname']}"
        if complete.get(b) and ep["last_seen"] < day:
            _close(ep, day, "passes")  # the build ran in full and the test is not among its failures
        elif not complete.get(b) and _days(ep["last_seen"], day) > GONE_AFTER:
            _close(ep, day, "gone")    # the build has not run for two weeks: nothing more to learn
    for k in [k for k, e in entries.items() if not _open(e) and e["episodes"]
              and _days(e["episodes"][-1]["closed"], day) > KEEP_CLOSED]:
        del entries[k]
    return entries


def update(ledger: dict | None, res: dict, reports_dir: Path | None = None) -> dict:
    """The ledger after the report `res`.  Reports of skipped days are read from `reports_dir`."""
    day = res["meta"]["date"]
    if ledger and ledger.get("version") != VERSION:
        ledger = None
    if ledger and day < ledger["through"]:
        return ledger  # an older day re-run: the ledger describes the present
    if ledger and day == ledger["through"]:
        base = ledger["prev"]
    else:
        base = {"through": ledger["through"], "entries": ledger["entries"]} if ledger else {"through": "", "entries": {}}
        files = report_files(reports_dir) if reports_dir else {}
        for d in sorted(d for d in files if base["through"] < d < day):
            try:
                r = json.loads(files[d].read_text())
            except (OSError, ValueError):
                continue
            apply(base["entries"], r)
            base["through"] = d
    entries = apply(copy.deepcopy(base["entries"]), res)
    return {"version": VERSION, "through": day, "project": res["meta"].get("project", ""), "prev": base, "entries": entries}


def facts(e: dict, day: str) -> dict:
    """What the ledger knows about one record on `day`."""
    ep = e["episodes"][-1]
    recent = [x for x in e["episodes"] if _days(x["opened"], day) <= FLAKY[1]]
    prev = e["episodes"][-2] if len(e["episodes"]) > 1 else None
    return {
        "opened": ep["opened"], "known": ep.get("opened_known", True), "age": _days(ep["opened"], day) + 1,
        "episodes": e.get("n_episodes", len(e["episodes"])), "flaky": len(recent) >= FLAKY[0],
        "regressed": bool(prev and prev.get("closed") and _days(prev["closed"], ep["opened"]) <= REGRESS_WITHIN),
        "prev_closed": prev["closed"] if prev and prev.get("closed") else "",
        "prev_how": prev.get("how", "") if prev else "",
        # the differences from the baseline changed today / change from run to run
        "answers_changed": next((c for c in ep.get("fp_changes") or [] if c["day"] == day), None),
        "unstable": len(ep.get("fp_changes") or []) >= 3,
    }


def annotate(res: dict, ledger: dict) -> None:
    """Put the ledger's facts on today's failures (age beyond the history window, regressions)."""
    day = res["meta"]["date"]
    if ledger.get("through") != day:
        return
    for f in res["failures"]:
        e = ledger["entries"].get(key_of(f))
        if e and f["category"] != "fixed" and _open(e):
            f["ledger"] = facts(e, day)
            ac = f["ledger"]["answers_changed"]
            if ac and not f["ledger"]["unstable"]:
                ac["candidates"] = _merged_between(res, f)


def _merged_between(res: dict, f: dict) -> list[str]:
    """Changes (among those the report describes) merged between the reference build and today's build of
    this failure, that edit a component the test runs."""
    b = res["builds"][f["build"]] if isinstance(f.get("build"), int) and f["build"] < len(res["builds"]) else {}
    t0, t1 = (b.get("ref") or {}).get("start"), (b.get("cur") or {}).get("start")
    if not (t0 and t1):
        return []
    comps = {c.lower() for c in (f.get("comps") or []) + (f.get("diff_models") or [])}
    out = []
    for cid, c in (res.get("changes") or {}).items():
        try:
            t = dt.datetime.fromisoformat((c.get("merged_at") or "").replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if t0 - 3600 < t <= t1 and comps & {a.lower() for a in c.get("areas") or []}:
            out.append(cid)
    return out[:6]


def summarize(ledger: dict, span: int = 30) -> dict:
    """The data behind history.html."""
    day = ledger["through"]
    open_rows, closed_rows, flaky = [], [], []
    for k, e in ledger["entries"].items():
        ep = e["episodes"][-1]
        fx = facts(e, day)
        row = {"site": e["site"], "build": e["buildname"], "test": e["test"], "url": e.get("url", ""), "kind": ep.get("kind", ""),
               "signature": ep.get("signature", ""), "cause": ep.get("cause_label", ""), "ids": ep.get("ids", []),
               "named": ep.get("named", False), **fx}
        if not ep.get("closed"):
            row.update(last_seen=ep["last_seen"], carried=ep.get("carried", False), days_seen=ep["days_seen"])
            open_rows.append(row)
        elif _days(ep["closed"], day) <= span:
            row.update(closed=ep["closed"], how=ep.get("how", ""), days_open=ep.get("days_open", 1), fixed_by=ep.get("fixed_by", []))
            closed_rows.append(row)
        if fx["flaky"]:
            flaky.append({**row, "runs": [[x["opened"], x.get("closed") or ""] for x in e["episodes"]]})
    start = _d(day) - dt.timedelta(days=span - 1)
    series = []
    for i in range(span):
        d = (start + dt.timedelta(days=i)).isoformat()
        n = {"open": 0, "opened": 0, "closed": 0}
        for e in ledger["entries"].values():
            for x in e["episodes"]:
                n["open"] += x["opened"] <= d and not (x.get("closed") and x["closed"] <= d)
                n["opened"] += x["opened"] == d and x.get("opened_known", True)
                n["closed"] += x.get("closed") == d
        series.append({"day": d, **n})
    first = min((x["opened"] for e in ledger["entries"].values() for x in e["episodes"]), default=day)
    fixed = [r for r in closed_rows if r["how"] not in ("gone",) and r["known"]]
    by_kind = {}
    for r in fixed:
        by_kind.setdefault(r["kind"] or "other", []).append(r["days_open"])
    ages = [r["age"] for r in open_rows]
    buckets = [("1 day", 1, 1), ("2-3 days", 2, 3), ("4-7 days", 4, 7), ("8-14 days", 8, 14), ("15-30 days", 15, 30), ("over 30 days", 31, 10 ** 6)]
    open_rows.sort(key=lambda r: (-r["age"], r["site"], r["build"], r["test"]))
    closed_rows.sort(key=lambda r: (r["closed"], r["site"], r["test"]), reverse=True)
    return {
        "project": ledger.get("project", ""), "day": day, "since": max(first, series[0]["day"]), "first_record": first,
        "open": open_rows, "closed": closed_rows[:400], "n_closed": len(closed_rows),
        "flaky": sorted(flaky, key=lambda r: -r["episodes"])[:100],
        "regressed": [r for r in open_rows if r["regressed"]],
        "series": [s for s in series if s["day"] >= first],
        "ages": [{"label": lab, "n": sum(lo <= a <= hi for a in ages)} for lab, lo, hi in buckets],
        "stats": {
            "open": len(open_rows), "median_age": statistics.median(ages) if ages else 0,
            "oldest": max(ages, default=0), "unknown_start": sum(not r["known"] for r in open_rows),
            "closed": len(closed_rows), "median_fix": statistics.median([r["days_open"] for r in fixed]) if fixed else 0,
            "fix_by_kind": {k: {"n": len(v), "median": statistics.median(v)} for k, v in sorted(by_kind.items())},
            "how": {h: sum(r["how"] == h for r in closed_rows) for h in sorted({r["how"] for r in closed_rows})},
        },
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }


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
th{font-size:12px;color:var(--mut);font-weight:500;white-space:nowrap}td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.chip{font-size:11.5px;border-radius:99px;padding:1px 8px;white-space:nowrap;background:var(--accbg);color:var(--acc)}
.new{background:var(--newbg);color:var(--new)}.ok{background:var(--okbg);color:var(--ok)}.warn{background:var(--warnbg);color:var(--warn)}
.nw{white-space:nowrap}.tn{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;word-break:break-all;min-width:240px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:14px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}.card b{display:block;font-size:22px;font-weight:600}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px}.panel{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
svg text{fill:var(--mut);font-size:10.5px}/*__RERUN_CSS__*/
</style></head><body><main>
<h1 id="h"></h1><div id="rerun"></div><div class="sub" id="sub"></div>
<div class="cards" id="cards"></div>
<div class="two"><div class="panel"><b>Open failures per day</b><div class="why">Bars: failing (test, build) pairs open at the end of each day. Red ticks: opened that day. Green ticks: closed that day.</div><div id="chart"></div></div>
<div class="panel"><b>Age of the open failures</b><div class="why">Days since each failure opened.</div><div id="ages"></div><div id="fix" style="margin-top:10px"></div></div></div>
<div class="bar"><input id="q" type="search" placeholder="Filter by test, machine, build, error or PR"><span id="tabs"></span></div>
<div class="scroll" id="view"></div>
<p class="why" id="foot"></p>
</main>
<script id="data" type="application/json">__DATA__</script>
<script>
const S=JSON.parse(document.getElementById('data').textContent),$=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const link=(u,t)=>u?`<a href="${esc(u)}" target="_blank" rel="noopener">${esc(t)}</a>`:esc(t);
const who=i=>{const c=(S.changes||{})[i];return c&&c.url?`<a href="${esc(c.url)}" target="_blank" rel="noopener" title="${esc(c.title||'')}">${esc(i)}</a>${c.author?' '+esc(c.author):''}`:esc(i)};
const HOW={reverted:'the change was reverted',blessed:'baselines blessed',passes:'passes again',unexplained:'matches the baseline again; no bless or revert found',gone:'build stopped running'};
const st=S.stats,pl=(n,w)=>`${n} ${w}${n==1?'':'s'}`;
$('h').textContent=`${S.project}: failure history through ${S.day}`;
$('sub').innerHTML=`One record per failing test on one build, kept across daily reports since ${esc(S.first_record)}: when it opened, how long it has been open, when and how it closed, and whether it came back. <a href="index.html">Latest report</a> &middot; <a href="summary.html">7-day summary</a> &middot; <a href="patterns.html">error patterns</a> &middot; <a href="archive.html">archive</a>`;
$('cards').innerHTML=[[st.open,'open failures'],[pl(st.median_age,'day'),'median age of the open ones'],[pl(st.oldest,'day'),'oldest open failure'+(st.unknown_start?` (${st.unknown_start} started before the records)`:'')],[S.regressed.length,'came back within a week of closing'],[S.flaky.length,'intermittent (3 or more episodes in 30 days)'],[st.closed,'closed in the last 30 days'],[st.median_fix?pl(st.median_fix,'day'):'n/a','median time to close']].map(([v,l])=>`<div class="card"><b>${esc(v)}</b><span class="why">${esc(l)}</span></div>`).join('');
(function(){const s=S.series;if(!s.length)return;const W=560,H=170,L=34,B=20,T=8,w=(W-L-6)/s.length,mx=Math.max(1,...s.map(x=>x.open)),y=v=>T+(H-T-B)*(1-v/mx);
 const tick=[0,Math.round(mx/2),mx];
 $('chart').innerHTML=`<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Open failures per day">`+tick.map(t=>`<line x1="${L}" x2="${W-4}" y1="${y(t)}" y2="${y(t)}" stroke="var(--line)"/><text x="${L-5}" y="${y(t)+3.5}" text-anchor="end">${t}</text>`).join('')+
 s.map((x,i)=>`<g><title>${x.day}: ${x.open} open, ${x.opened} opened, ${x.closed} closed</title><rect x="${L+i*w+1}" y="${y(x.open)}" width="${Math.max(1,w-2)}" height="${H-B-y(x.open)}" fill="var(--acc)" opacity=".75" rx="1.5"/>${x.opened?`<rect x="${L+i*w+1}" y="${H-B+2}" width="${Math.max(1,(w-2)/2)}" height="${Math.min(12,2+10*x.opened/mx)}" fill="var(--new)"/>`:''}${x.closed?`<rect x="${L+i*w+1+(w-2)/2}" y="${H-B+2}" width="${Math.max(1,(w-2)/2)}" height="${Math.min(12,2+10*x.closed/mx)}" fill="var(--ok)"/>`:''}</g>`).join('')+
 [0,Math.floor((s.length-1)/2),s.length-1].filter((v,i,a)=>a.indexOf(v)===i).map(i=>`<text x="${L+i*w+w/2}" y="${H-1}" text-anchor="${i==0?'start':i==s.length-1?'end':'middle'}">${s[i].day.slice(5)}</text>`).join('')+`</svg>`})();
(function(){const mx=Math.max(1,...S.ages.map(a=>a.n));$('ages').innerHTML=`<table>`+S.ages.map(a=>`<tr><td class="nw" style="border:0;padding:3px 8px 3px 0">${esc(a.label)}</td><td style="border:0;padding:3px 0;width:100%"><div style="background:var(--acc);opacity:.75;height:12px;border-radius:2px;width:${100*a.n/mx}%;min-width:${a.n?2:0}px"></div></td><td class="n" style="border:0;padding:3px 0 3px 8px">${a.n}</td></tr>`).join('')+`</table>`;
 const k=Object.entries(st.fix_by_kind);$('fix').innerHTML=k.length?`<b>Time to close, last 30 days</b><div class="why">${k.map(([n,v])=>`${esc(n)}: median ${pl(v.median,'day')} (${v.n})`).join(' &middot; ')}</div><div class="why">How they closed: ${Object.entries(st.how).map(([h,n])=>`${esc(HOW[h]||h)} ${n}`).join(' &middot; ')}</div>`:''})();
const TABS=[['open','Open',S.open.length],['regressed','Came back',S.regressed.length],['flaky','Intermittent',S.flaky.length],['closed','Closed, last 30 days',S.n_closed]];let tab='open';
function age(r){return `${r.known?'':'&ge; '}${r.age} d`}
function rows(){const q=$('q').value.trim().toLowerCase(),src=tab==='open'?S.open:tab==='regressed'?S.regressed:tab==='flaky'?S.flaky:S.closed;
 return src.filter(r=>!q||[r.test,r.site,r.build,r.signature,r.cause,(r.ids||[]).join(' '),r.kind].join(' ').toLowerCase().includes(q))}
function render(){$('tabs').innerHTML=TABS.map(([k,l,n])=>`<button data-t="${k}" class="${k===tab?'on':''}">${l} ${n}</button>`).join(' ');const R=rows(),cap=400,closed=tab==='closed';
 $('view').innerHTML=R.length?`<table><tr><th>Test</th><th>Machine / build</th><th>Kind</th><th>Opened</th><th>${closed?'Closed':'Age'}</th>${closed?'<th>Open for</th><th>How</th>':'<th>Last seen</th>'}<th>Episodes</th><th>Error</th><th>Cause</th><th>Responsible</th></tr>`+R.slice(0,cap).map(r=>`<tr><td class="tn">${link(r.url,r.test)}</td><td><b>${esc(r.site)}</b><br><span class="why">${esc(r.build)}</span></td><td>${esc(r.kind)}</td><td class="nw">${r.known?esc(r.opened):'before '+esc(r.opened)}${r.regressed?`<br><span class="chip new" title="Closed ${esc(r.prev_closed)} (${esc(HOW[r.prev_how]||r.prev_how)})">came back</span>`:''}</td>${closed?`<td class="nw">${esc(r.closed)}</td><td class="n">${age({known:r.known,age:r.days_open})}</td><td>${esc(HOW[r.how]||r.how)}${(r.fixed_by||[]).length?'<br>'+r.fixed_by.map(who).join(', '):''}</td>`:`<td class="n"><b>${age(r)}</b></td><td class="nw">${esc(r.last_seen)}${r.carried?'<br><span class="chip warn" title="The build has not run since">no newer run</span>':''}</td>`}<td class="n">${r.episodes}${r.flaky?'<br><span class="chip warn">intermittent</span>':''}${r.runs?`<div class="why">${r.runs.slice(-5).map(x=>esc(x[0].slice(5))+(x[1]?'&ndash;'+esc(x[1].slice(5)):'&ndash;')).join('<br>')}</div>`:''}</td><td class="tn" style="word-break:break-word">${esc((r.signature||'').slice(0,160))}</td><td>${esc(r.cause)}</td><td>${(r.ids||[]).length?(r.named?'':'<span class="why">candidates: </span>')+r.ids.map(who).join(', '):'<span class="why">none</span>'}</td></tr>`).join('')+`</table>`+(R.length>cap?`<p class="why" style="padding:8px">Showing ${cap} of ${R.length}; use the filter to narrow.</p>`:''):'<p class="why" style="padding:14px">Nothing here.</p>'}
$('tabs').addEventListener('click',e=>{const t=e.target.dataset.t;if(t){tab=t;render()}});$('q').addEventListener('input',render);render();
$('foot').textContent=`Generated ${S.generated}. A failure closes when its build runs in full without it. If a build stops running, its failures stay open for ${S.gone_after} days and then close as "build stopped running". Ages of failures that were already open in the first report are lower bounds.`;
/*__RERUN_JS__*/
rerunWidget($('rerun'),S.rerun_url,S.generated);
</script></body></html>
"""


def write_history(site: Path, ledger: dict, changes: dict | None = None, rerun_url: str = "") -> Path:
    data = summarize(ledger)
    used = {i for k in ("open", "closed", "flaky") for r in data[k] for i in list(r.get("ids") or []) + list(r.get("fixed_by") or [])}
    data["changes"] = {i: {"url": c.get("url", ""), "author": c.get("author", ""), "title": c.get("title", "")}
                       for i, c in (changes or {}).items() if i in used}
    data["rerun_url"], data["gone_after"] = rerun_url, GONE_AFTER
    (site / "history.json").write_text(json.dumps({k: v for k, v in data.items() if k not in ("open", "closed", "flaky", "regressed")}, indent=1))
    page = inject(PAGE).replace("__TITLE__", html.escape(f"{data['project']} CDash: failure history")).replace(
        "__DATA__", json.dumps(data, separators=(",", ":")).replace("</", "<\\/"))
    (site / "history.html").write_text(page)
    return site / "history.html"


def load(path: Path) -> dict | None:
    try:
        led = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return led if led.get("version") == VERSION else None


def save(path: Path, ledger: dict) -> None:
    path.write_text(json.dumps(ledger, separators=(",", ":")))
