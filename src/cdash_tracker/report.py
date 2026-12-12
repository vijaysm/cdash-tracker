"""Render a result as Markdown, as a self-contained HTML page, and as a small static site."""
from __future__ import annotations

import html
import json
import shutil
from collections import defaultdict
from importlib import resources
from pathlib import Path

from .rerun import inject


def _md_review(v) -> str:
    if not v:
        return ""
    t = {"agree": "agrees", "partly": "partly agrees", "disagree": "**disagrees**", "uncertain": "unsure"}.get(v["verdict"], "")
    return f"{t}: {v['cause']}{', ' + v['culprit'] if v.get('culprit') else ''} ({v['confidence']}). {v.get('summary', '')}"


def _md_ledger(res: dict) -> list[str]:
    """What the record across reports adds: failures older than the window, and ones that came back."""
    fs = [f for f in res["failures"] if f.get("ledger") and f["category"] != "fixed"]
    if not fs:
        return []
    window = len(res["meta"].get("days") or [])
    old = [f for f in fs if f["ledger"]["age"] > window]
    back = [f for f in fs if f["ledger"]["regressed"]]
    flaky = [f for f in fs if f["ledger"]["flaky"]]
    L = ["", "## Failure history", "",
         f"{len(fs)} failures on record; {len(old)} have been open longer than the {window}-day window "
         f"(oldest {max(f['ledger']['age'] for f in fs)} days), {len(back)} came back within a week of closing, "
         f"{len(flaky)} are intermittent (three or more episodes in 30 days)."]
    again = [f for f in fs if f["ledger"].get("answers_changed") and not f["ledger"].get("unstable")]
    if again:
        L += ["", f"**Answers changed again today** ({len(again)} tests already differing from their baselines now differ "
                  "in another way, against the same baselines; a second change is hidden behind the first)", ""]
        for f in again[:15]:
            ac = f["ledger"]["answers_changed"]
            L.append(f"- `{f['test']}` on {f['site']} / {f['buildname']}: {ac['from']} -> {ac['to']}"
                     + (f"; merged since the reference build: {', '.join(ac['candidates'])}" if ac.get("candidates") else ""))
        if len(again) > 15:
            L.append(f"- and {len(again) - 15} more")
    for title, rows in (("Came back", back), ("Intermittent", flaky)):
        if rows:
            L += ["", f"**{title}**", ""] + [
                f"- `{f['test']}` on {f['site']} / {f['buildname']}: open since {f['ledger']['opened']}"
                + (f", last closed {f['ledger']['prev_closed']}" if f["ledger"]["prev_closed"] else "")
                + f" (episode {f['ledger']['episodes']})" for f in rows[:15]]
            if len(rows) > 15:
                L.append(f"- and {len(rows) - 15} more")
    return L


def _md_incidents(res: dict) -> list[str]:
    inc = res.get("incidents") or []
    if not inc:
        return []
    L = ["", f"## Incidents ({len(inc)}: one per machine and error)", "",
         "| Machine | Error | Failures | Since | Cause | Responsible |", "|---|---|---|---|---|---|"]
    for g in inc[:30]:
        resp = ", ".join(g["named"]) or (("candidates: " + ", ".join(g["candidates"])) if g["candidates"] else "-")
        L.append(f"| {g['site']} | {g['signature'][:110].replace('|', '/')}{' (' + ', '.join(list(g.get('detail') or {})[:5]) + ')' if g.get('detail') else ''} | {g['n']}{' (' + str(g['new']) + ' new)' if g['new'] else ''} | "
                 f"{g['since'] if g['known'] else 'before the window'} | {', '.join(g['causes'])} | {resp} |")
    return L


def _md_health(res: dict) -> list[str]:
    h = res.get("health")
    if not h:
        return []
    m = h["matrix"]
    L = ["", "## Dashboard health", "", "| | BUILD | FAIL | DIFF |", "|---|---|---|---|"]
    for k, label in (("persist", "Persisting"), ("new", "New"), ("fixed", "Resolved")):
        L.append(f"| {label} | {m['BUILD'][k]} | {m['FAIL'][k]} | {m['DIFF'][k]} |")
    L.append("")
    if h["no_merge_diffs"]:
        L.append("- New DIFFs with no merged change (flaky, or a machine that reported late): "
                 + ", ".join(f"{x['site']} / {x['buildname']} ({x['n']})" for x in h["no_merge_diffs"]))
    if h.get("bless"):
        L.append("- Bless status of today's DIFFs: " + ", ".join(f"{n} {k}" for k, n in h["bless"].items()))
    if h["resolved_diffs"]:
        L.append("- DIFFs that are gone: " + ", ".join(f"{n} {k}" for k, n in h["resolved_diffs"].items()))
    if h["stale"]:
        L.append("- Builds that did not run today (last submission carried forward or missing): "
                 + ", ".join(f"{x['site']} / {x['buildname']} (last ran {x['last']}"
                             + (f", {x['fail']} failing" if x.get("fail") else "") + ")" for x in h["stale"][:14]))
    cv = h.get("coverage") or {}
    if cv.get("builds"):
        L.append("- Coverage: " + ", ".join(
            f"{c['site']} / {c['buildname']} {c['percentage']:.1f}%"
            + (f" ({'meets' if c['percentage'] >= cv['target'] else 'below'} target {cv['target']}%)" if cv.get("target") else "")
            for c in cv["builds"]))
    if h["not_completed"]:
        L.append("- Tests not completed: " + ", ".join(f"{x['site']} / {x['buildname']} {x['n']}" for x in h["not_completed"][:10]))
    return L


def _md_release(res: dict) -> list[str]:
    rel = res.get("release")
    if not rel or not rel["rows"]:
        return []
    c = rel["counts"]
    L = ["", f"## {rel['from']} to {rel['to']} (last {rel['days']} days)", "",
         f"{c['landed']} graduated, {c['early']} graduated before testing, {c['ready']} ready, {c['waiting']} waiting, "
         f"{c['reverted']} reverted. {rel['rule']}", "",
         f"| Change | Into {rel['from']} | On {rel['to']} | Gate | Stated impact | Failures here |", "|---|---|---|---|---|---|"]
    for r in rel["rows"][:60]:
        fails = ", ".join(x for x in (f"{r['named']} named" if r["named"] else "",
                                      f"{r['candidate']} candidate" if r["candidate"] else "") if x) or "-"
        L.append(f"| [{r['id']}]({r['url']}) {r['title'][:60]} | {r['into_src'][5:16].replace('T', ' ')} | "
                 f"{r['into_dst'][5:16].replace('T', ' ') or ('yes' if r['on_dst'] else 'not yet')} | {r['gate']} | "
                 f"{', '.join(r['impact']) or '-'} | {fails} |")
    return L


def _md_namelists(res: dict) -> list[str]:
    nl = res.get("namelists") or {}
    if not nl.get("groups"):
        return []
    L = ["", f"## Namelist changes ({nl['tests']} tests, {nl['new']} new)", "",
         "| Build | File | Variables | Tests | Since | Candidate changes |", "|---|---|---|---|---|---|"]
    for g in nl["groups"][:40]:
        vs = ", ".join(f"`{v['var']}` ({v['how']})" for v in g["variables"][:6]) + (" ..." if len(g["variables"]) > 6 else "")
        cand = "; ".join(f"{c['id']} ({', '.join(c['why'])})" for c in g["candidates"]) or "-"
        L.append(f"| {g['site']} / {g['buildname']} | `{g['file']}` | {vs or '-'} | {g['n_tests']} | "
                 f"{g['since'] if g['known'] else 'before the window'} | {cand} |")
    return L


def to_markdown(res: dict, max_list: int = 60) -> str:
    m, ch, c = res["meta"], res["changes"], res["meta"]["counts"]
    L = [f"# {m['project']} CDash failures: {m['date']} vs {m['ref']}", ""]
    fr = m.get("fresh")
    if fr and fr["carried"]:
        # Builds that did not run that day only repeat their last submission: count them apart, so the
        # headline says what changed on the testing day.
        rt, nb = fr["ran_today"], m["builds"].get("carried", fr["carried_builds"])
        L.append(
            f"From the {m['builds']['today'] - nb} builds that ran on {m['date']}: **{rt['new']} new**, "
            f"{rt['persist']} still failing, {rt['fixed']} fixed"
            + (f", {rt['noref']} with no reference build" if rt["noref"] else "")
            + (f" ({m['builds']['missing_today']} builds from {m['ref']} did not report)." if m["builds"]["missing_today"] else ".")
        )
        L += ["", f"Last known state of the {nb} builds that did not run that day: {fr['carried']} failures, not counted above."]
    else:
        L.append(
            f"**{c['new']} new**, {c['persist']} still failing, {c['fixed']} fixed"
            + (f", {c['noref']} in builds with no reference build" if c["noref"] else "")
            + f" across {m['builds']['today']} builds"
            + (f" ({m['builds']['missing_today']} builds from {m['ref']} did not report)." if m["builds"]["missing_today"] else ".")
        )
    for n in m["notes"]:
        L += ["", f"> Note: {n}"]
    if res.get("causes"):
        order = ["code", "expected", "input", "resource", "machine", "suspected", "intermittent", "unknown", "noref", "preexisting"]
        cell = lambda t: str(t).replace("|", "/").replace("\n", " ")  # noqa: E731
        rv_name = (res["meta"].get("review") or {}).get("name") or "AI"
        L += ["", "## Summary", "", f"| Failures | Started | Where | Cause | Responsible | Confidence | Evidence | Next step | {rv_name} review |",
              "|---|---|---|---|---|---|---|---|---|"]
        gs = sorted(res["causes"], key=lambda g: (order.index(g["type"]) if g["type"] in order else 99, -g["n"]))
        pre = [g for g in gs if g["type"] == "preexisting"]
        gs = [g for g in gs if g["type"] != "preexisting"]  # folded into one line below the table
        fl = res["failures"]
        carried = [g for g in gs if g.get("members") and all(fl[i].get("stale_days") for i in g["members"])]
        gs = [g for g in gs if g not in carried]  # groups seen only in builds that did not run that day
        for g in gs[:30]:
            ids = g.get("ids") or []
            resp = ((("together: " if g.get("together") else "one of ") if len(ids) > 1 and g["type"] != "input" else "")
                    + ", ".join(f"[{ch[i]['id']}]({ch[i]['url']}) {ch[i]['author']}" for i in ids if i in ch)) or "none"
            started = (g.get("first_onset") or "before window") + (
                f" to {g['last_onset']}" if g.get("last_onset") and g["last_onset"] != g.get("first_onset") else "")
            where = ", ".join(g.get("builds", g["sites"])[:3]) + (f" (+{len(g.get('builds', [])) - 3})" if len(g.get("builds", [])) > 3 else "")
            L.append(f"| {g['n']} ({g.get('n_tests', g['n'])} tests) | {started} | {cell(where)} | **{g['label']}** | {cell(resp)} | "
                     f"{g.get('confidence', '')} | {cell('; '.join(g.get('evidence') or []) or g['why'][:200])} | {cell(g['action'])} | "
                     f"{cell(_md_review(g.get('review')))} |")
        if len(gs) > 30:
            L.append(f"\n{len(gs) - 30} more cause groups are in the HTML and JSON reports.")
        if carried:
            L.append(f"\n{len(carried)} more groups ({sum(g['n'] for g in carried)} failures) come only from builds that "
                     f"did not run on {m['date']}; they are in the HTML and JSON reports.")
        if pre:
            L.append(f"\n{len(pre)} more groups ({sum(g['n'] for g in pre)} failures) started before the "
                     f"{len(m.get('days', []))}-day window; they are in the HTML and JSON reports.")
    L += _md_health(res)
    L += _md_incidents(res)
    L += _md_ledger(res)
    L += _md_namelists(res)
    L += _md_release(res)
    if res["rollup"]:
        L += ["", "## Changes named or listed as candidates", "", "| Change | Author | Branch | Named for / candidate in | Sites |", "|---|---|---|---|---|"]
        for r in res["rollup"][:15]:
            p = ch[r["id"]]
            title = p["title"][:70].replace("|", "/")
            L.append(f"| [{p['id']}]({p['url']}) {title} | {p['author']} | `{p['branch']}` | "
                     f"{r['top']} / {r['any'] - r['top']} | {', '.join(r['sites'][:5])} |")
    ch_ = res["changes"]
    cur = [f for f in res["failures"] if f.get("cause") and f["cause"]["type"] in ("code", "expected", "suspected")]
    if cur:
        L += ["", "## Failures attributed to code changes"]
        for f in sorted(cur, key=lambda f: (f["cause"]["type"], f["site"], f["test"]))[:max_list]:
            a = f.get("attribution") or {}
            status = {"named": "named", "set": "declared answer changes, together"}.get(a.get("status"), "candidates only")
            L += ["", f"- [{f['test']}]({f['url']}) on {f['site']} ({f['kind']}), history `{f.get('timeline', '')}`: "
                      f"**{f['cause']['label']}**, {status}"]
            for s in f["suspects"][:3]:
                p = ch_[s["id"]]
                L.append(f"  - {s['score']}: [{p['id']}]({p['url']}) by {p['author']}: for: {'; '.join(s['why']) or 'none'}"
                         + (f"; against: {'; '.join(s['against'])}" if s["against"] else ""))
            if a.get("reason"):
                L.append(f"  - {a['reason']}")
        if len(cur) > max_list:
            L.append(f"\n{len(cur) - max_list} more are in the HTML and JSON reports.")
    fixed = [f for f in res["failures"] if f["category"] == "fixed"]
    if fixed:
        L += ["", f"## Fixed since {m['ref']} ({len(fixed)})", ""]
        L += [f"- {f['test']} ({f['site']} / {f['buildname']})" for f in fixed[:max_list]]
        if len(fixed) > max_list:
            L.append(f"- ... and {len(fixed) - max_list} more")
    L += ["", "_How causes are decided: each failure's onset (the last passing and first failing build) is found from "
          f"{len(m.get('days', []))} days of CDash history; changes merged between them are scored on direct evidence, "
          "agreement across builds and labels, and penalised by counter-evidence. One change is named only when the "
          "evidence singles it out; otherwise candidates are listed. These are inferences, not proofs._"]
    L += ["", f"_Generated {m['generated']} by cdash-tracker {m['version']}. Suspect ranking is heuristic._", ""]
    return "\n".join(L)


def to_html(res: dict) -> str:
    tpl = resources.files("cdash_tracker").joinpath("template.html").read_text()
    blob = json.dumps(res, separators=(",", ":")).replace("</", "<\\/")
    title = f"{res['meta']['project']} CDash: {res['meta']['date']} vs {res['meta']['ref']}"
    return inject(tpl).replace("__TITLE__", html.escape(title)).replace("__DATA__", blob)


SUMMARY_DAYS = 7
SUMMARY_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#f6f5f1;--card:#fff;--ink:#1c1b19;--mut:#6a6862;--line:#e2dfd6;--new:#b3261e;--newbg:#fbe9e7;--ok:#1d6b45;--okbg:#e3f3ea;--warn:#8a5a00;--warnbg:#fbf0d3;--acc:#1f5fa8;--accbg:#e6eff9}
@media(prefers-color-scheme:dark){:root{--bg:#161614;--card:#1f1f1c;--ink:#ecebe6;--mut:#a09d94;--line:#34332e;--new:#ff8a80;--newbg:#3a1c1a;--ok:#7fd3a4;--okbg:#17301f;--warn:#f0c264;--warnbg:#33290f;--acc:#8ab8ee;--accbg:#18283b}}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1400px;margin:0 auto;padding:20px 14px 50px}h1{font-size:20px;margin:0 0 4px}
a{color:var(--acc);text-decoration:none}.sub,.why{color:var(--mut);font-size:12.5px}
input{font:inherit;padding:7px 9px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);width:min(420px,100%);margin:12px 0}
.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--mut);font-weight:500;white-space:nowrap}td.n{text-align:center;font-variant-numeric:tabular-nums}
.chip{font-size:11.5px;border-radius:99px;padding:1px 8px;white-space:nowrap;background:var(--accbg);color:var(--acc)}
.new{background:var(--newbg);color:var(--new)}.ok{background:var(--okbg);color:var(--ok)}.warn{background:var(--warnbg);color:var(--warn)}
.z{color:var(--mut)}/*__RERUN_CSS__*/ul.tl{margin:4px 0 0;padding-left:16px;font-size:12px;min-width:280px}ul.tl li{margin:2px 0;word-break:break-all}
</style></head><body><main>
<h1 id="h"></h1><div id="rerun"></div><div class="sub" id="sub"></div>
<input id="q" type="search" placeholder="Filter by build, machine, test or change (e.g. integration)">
<div class="scroll" id="view"></div>
<p class="why" id="foot"></p>
</main>
<script id="data" type="application/json">__DATA__</script>
<script>
const S=JSON.parse(document.getElementById('data').textContent),$=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const CT={code:'new',expected:'ok',suspected:'new',resource:'warn',machine:'warn',input:'warn',intermittent:'warn',preexisting:'',noref:'',unknown:''};
const ORDER=['code','expected','input','resource','machine','suspected','intermittent','unknown','noref','preexisting'];
$('h').textContent=`${S.project}: consolidated failure causes, ${S.days[0]} to ${S.days[S.days.length-1]}`;
$('sub').innerHTML=`One row per cause, across the last ${S.days.length} daily reports. Day columns count failing tests with that cause; a dot means those builds did not report that day. Status follows each test to its build's latest report. <a href="index.html">Latest report</a> &middot; <a href="patterns.html">error patterns</a> &middot; <a href="history.html">failure history</a> &middot; <a href="archive.html">archive</a>`;
$('foot').textContent=`Generated ${S.generated}. Causes are inferences from CDash history, test output and the merged changes; open a day's report for the evidence behind each row.`;
const ext=(u,t)=>u?`<a href="${esc(u)}" target="_blank" rel="noopener">${esc(t)}</a>`:esc(t);
function whoId(i){const c=S.changes[i];return c?who({id:i,...c}):esc(i)}
const RV={agree:['ok','agrees'],partly:['warn','partly agrees'],disagree:['new','disagrees'],uncertain:['low','is unsure']};
const rname=v=>v&&(v.name||(/claude/i.test(v.model||'')?'Claude':'AI'))||'AI';
const CL={code:'code change',expected:'expected change',suspected:'probably a code change',machine:'machine or environment',input:'missing input data',intermittent:'intermittent',resource:'out of memory / killed',preexisting:'started before the window',noref:'no reference build',unknown:'unexplained'};
function review(v,whoFn,full){if(!v)return '';const [c,t]=RV[v.verdict]||RV.uncertain;
 const head=`<span class="chip ${c}" title="${esc((v.model||'')+', effort '+(v.effort||'')+(v.cached?', from cache':'')+(v.reviewed_at?', reviewed '+v.reviewed_at.slice(0,10):''))}">${esc(rname(v))} ${t}</span> <span class="why">${esc(CL[v.cause]||v.cause)}${v.culprit?', '+whoFn(v.culprit):''} (${esc(v.confidence)})</span>`;
 const more=`<div style="margin-top:4px">${esc(v.reasoning)}</div>${v.fix?`<div style="margin-top:4px"><b>Fix:</b> ${esc(v.fix)}</div>`:''}${v.check?`<div class="why" style="margin-top:4px">To confirm: ${esc(v.check)}</div>`:''}`;
 return full?`<div class="hint" style="background:var(--bg);border:1px solid var(--line)">${head}<div style="margin-top:4px">${esc(v.summary)}</div>${more}</div>`
  :`${head}<div style="margin-top:3px">${esc(v.summary)}</div><details><summary class="why" style="cursor:pointer">why</summary>${more}</details>`}
function who(c){return c.url?`${ext(c.url,c.id)} <span class="why">${esc(c.author)}</span>`:esc(c.id)}
function tests(per){const last=new Map();per.forEach((x,k)=>x.forEach(m=>last.set(m,S.days[k])));const ms=[...last.keys()];
 return `<details><summary class="why" style="cursor:pointer">${ms.length} test${ms.length>1?'s':''}</summary><ul class="tl">${ms.slice(0,80).map(m=>{const [b,t]=m.split(' :: ');return `<li>${ext(S.urls[m],t)} <span class="why">${esc(b)} &middot; ${esc(last.get(m).slice(5))}</span></li>`}).join('')}</ul>${ms.length>80?`<div class="why">+${ms.length-80} more</div>`:''}</details>`}
function render(){const q=$('q').value.trim().toLowerCase();
 const rows=S.rows.map(r=>{const per=S.days.map(d=>(r.members[d]||[]).filter(m=>!q||(m+' '+r.text).toLowerCase().includes(q)));const seen=S.days.map(d=>r.builds.some(b=>(S.reported[d]||[]).includes(b)&&(!q||(b+' '+r.text).toLowerCase().includes(q))));return {r,per,seen,tot:per.reduce((a,b)=>a+b.length,0)}}).filter(x=>x.tot)
  .sort((a,b)=>(a.r.status.startsWith('still')?0:1)-(b.r.status.startsWith('still')?0:1)||ORDER.indexOf(a.r.type)-ORDER.indexOf(b.r.type)||b.tot-a.tot);
 if(!rows.length){$('view').innerHTML='<p style="padding:14px" class="why">Nothing matches.</p>';return}
 $('view').innerHTML=`<table><tr><th>Cause</th><th>Responsible</th><th>Confidence</th><th>Started</th><th>Where</th>${S.days.map(d=>`<th>${esc(d.slice(5))}</th>`).join('')}<th>Status</th><th>Evidence</th><th>Next step</th>${S.rows.some(r=>r.review)?`<th>${esc(rname(S.rows.map(r=>r.review).find(Boolean)))} review</th>`:''}</tr>`+rows.map(({r,per,seen})=>{
  const builds=[...new Set(per.flat().map(m=>m.split(' :: ')[0]))];
  return `<tr><td><span class="chip ${CT[r.type]}">${esc(r.label)}</span></td><td>${r.ids.length?(r.ids.length>1&&r.type!=='input'?(r.together?'together: ':'one of '):'')+r.ids.map(who).join(', '):'<span class="why">none</span>'}</td><td>${esc(r.confidence)}</td><td>${r.first_onset?esc(r.first_onset):'<span class="why">before window</span>'}</td><td>${builds.slice(0,4).map(esc).join('<br>')}${builds.length>4?`<br><span class="why">+${builds.length-4} more</span>`:''}${tests(per)}</td>${per.map((x,k)=>`<td class="n${x.length?'':' z'}" title="${seen[k]?'':'no report from these builds'}">${x.length||(seen[k]?'0':'.')}</td>`).join('')}<td><span class="chip ${r.status.startsWith('still')?'new':r.status.startsWith('cleared by')?'ok':''}">${esc(r.status)}</span></td><td>${r.evidence.map(esc).join('; ')||'<span class="why">'+esc(r.why.slice(0,200))+'</span>'}</td><td>${esc(r.action)}</td>${S.rows.some(r=>r.review)?`<td style="min-width:260px">${review(r.review,whoId,false)||'<span class="why">not reviewed</span>'}</td>`:''}</tr>`}).join('')+'</table>'}
$('q').addEventListener('input',render);render();
/*__RERUN_JS__*/
rerunWidget($('rerun'),S.rerun_url,S.generated);
</script></body></html>
"""


def write_summary(site: Path, reports_dir: Path, days: int = SUMMARY_DAYS, rerun_url: str = "") -> Path | None:
    """Consolidate the cause groups of the last `days` daily reports into one table (summary.html).

    Rows are keyed by cause type and responsible change(s), so the same problem
    is one row across days. The status says whether it is in the latest report.
    """
    latest = {}
    for p in reports_dir.glob("report-*.json"):
        try:
            r = json.loads(p.read_text())
        except ValueError:
            continue
        if "causes" not in r:
            continue
        d = r["meta"]["date"]
        if d not in latest or r["meta"]["ref"] > latest[d]["meta"]["ref"]:
            latest[d] = r
    if not latest:
        return None
    dates = sorted(latest)[-days:]
    rows, project, ch_all, urls = {}, "", {}, {}
    for d in dates:
        r = latest[d]
        project = r["meta"]["project"]
        ch_all.update(r["changes"])
        for g in r["causes"]:
            key = g.get("key") or f"{g['type']}|{g['group']}"
            row = rows.setdefault(key, {"type": g["type"], "label": g["label"], "ids": [], "confidence": "",
                                        "first_onset": "", "evidence": [], "why": "", "action": "", "members": {},
                                        "text": "", "last": ""})
            row["members"][d] = [f"{r['failures'][i]['site']} / {r['failures'][i]['buildname']} :: "
                                 f"{r['failures'][i]['test']}" for i in g["members"]]
            for i, m in zip(g["members"], row["members"][d]):
                urls[m] = r["failures"][i].get("url", "")
            row.update(ids=g.get("ids", []), together=bool(g.get("together")), confidence=g.get("confidence", ""), evidence=g.get("evidence", []),
                       why=g["why"], action=g["action"], last=d, label=g["label"], review=g.get("review"))
            for i in [x for x in [(g.get("review") or {}).get("culprit")] if x and x in r.get("changes", {})]:
                ch_all.setdefault(i, r["changes"][i])
            fo = g.get("first_onset", "")
            if fo and (not row["first_onset"] or fo < row["first_onset"]):
                row["first_onset"] = fo
    reported = {d: sorted({f"{b['site']} / {b['buildname']}" for b in latest[d]["builds"] if b.get("cur")}) for d in dates}
    failing = {d: {m for row in rows.values() for m in row["members"].get(d, [])} for d in dates}
    out = []
    for row in rows.values():
        # Follow each test of the row from the last day it had this cause: failing at its build's next report
        # (whatever the cause then), passing, or not reported again yet.
        still = cleared = pending = 0
        for m in row["members"][row["last"]]:
            bld = m.split(" :: ")[0]
            later = [d for d in dates if d > row["last"] and bld in reported[d]]
            if not later:
                still += 1 if row["last"] == dates[-1] else 0
                pending += 0 if row["last"] == dates[-1] else 1
            elif m in failing[later[-1]]:
                still += 1
            else:
                cleared += 1
        n = still + cleared + pending
        row["status"] = (f"still failing ({still} of {n})" if still and still < n else "still failing" if still
                         else f"cleared by {dates[-1]}" if cleared and not pending
                         else f"no newer report ({pending})" if pending and not cleared
                         else f"cleared {cleared}, no newer report {pending}")
        row["builds"] = sorted({m.split(" :: ")[0] for v in row["members"].values() for m in v})
        row["ids"] = [{"id": i, "author": ch_all.get(i, {}).get("author", ""), "url": ch_all.get(i, {}).get("url", "")}
                      for i in row["ids"]]
        row["text"] = " ".join([row["label"]] + [f"{c['id']} {c['author']}" for c in row["ids"]])
        out.append(row)
    import datetime as _dt
    used = {m for row in out for v in row["members"].values() for m in v}
    culprits = {(row.get("review") or {}).get("culprit") for row in out} - {None}
    data = {"project": project, "days": dates, "rows": out, "reported": reported, "rerun_url": rerun_url,
            "changes": {i: {"author": ch_all[i].get("author", ""), "url": ch_all[i].get("url", "")}
                        for i in culprits if i in ch_all}, "urls": {m: urls[m] for m in used},
            "generated": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")}
    page = inject(SUMMARY_PAGE).replace("__TITLE__", html.escape(f"{project} CDash: {len(dates)}-day summary")).replace(
        "__DATA__", json.dumps(data, separators=(",", ":")).replace("</", "<\\/"))
    (site / "summary.html").write_text(page)
    return site / "summary.html"


def write_site(site: Path, latest_html: Path, reports_dir: Path, rerun_url: str = "") -> None:
    """Make `site` browsable: index.html is the latest report, archive.html lists every report."""
    site.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(latest_html, site / "index.html")
    rows = []
    for p in sorted(reports_dir.glob("report-*.json"), reverse=True):
        try:
            m = json.loads(p.read_text())["meta"]
        except (ValueError, KeyError):
            continue
        rel = p.with_suffix(".html").relative_to(site) if p.with_suffix(".html").is_relative_to(site) else None
        if rel is None or not p.with_suffix(".html").exists():
            continue
        c = m["counts"]
        rows.append(f"<tr><td><a href=\"{html.escape(str(rel))}\">{m['date']} vs {m['ref']}</a></td>"
                    f"<td>{c['new']}</td><td>{c['persist']}</td><td>{c['fixed']}</td></tr>")
    write_summary(site, reports_dir, rerun_url=rerun_url)
    from .patterns import write_patterns
    write_patterns(site, reports_dir, rerun_url=rerun_url)
    name = "CDash tracker"
    (site / "archive.html").write_text(
        "<!DOCTYPE html><html lang=\"en\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{name} archive</title><style>body{{font:15px/1.5 system-ui,sans-serif;max-width:720px;margin:24px auto;padding:0 14px}}"
        "table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #8884}</style>"
        f"<h1>Report archive</h1><p><a href=\"index.html\">Latest report</a> &middot; <a href=\"summary.html\">7-day summary</a> &middot; <a href=\"patterns.html\">error patterns</a> &middot; <a href=\"history.html\">failure history</a></p>"
        "<table><tr><th>Comparison</th><th>New</th><th>Still failing</th><th>Fixed</th></tr>"
        + "".join(rows) + "</table></html>\n"
    )
