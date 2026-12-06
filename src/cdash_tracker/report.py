"""Render a result as Markdown, as a self-contained HTML page, and as a small static site."""
from __future__ import annotations

import html
import json
import shutil
from collections import defaultdict
from importlib import resources
from pathlib import Path


def _since(f):
    if not f.get("since"):
        return ""
    return f"failing since {f['since']}" if f.get("since_exact") else f"failing since {f['since']} or earlier"


def to_markdown(res: dict, max_list: int = 60) -> str:
    m, ch, c = res["meta"], res["changes"], res["meta"]["counts"]
    L = [f"# {m['project']} CDash failures: {m['date']} vs {m['ref']}", ""]
    L.append(
        f"**{c['new']} new**, {c['persist']} still failing, {c['fixed']} fixed"
        + (f", {c['noref']} in builds with no reference build" if c["noref"] else "")
        + f" across {m['builds']['today']} builds"
        + (f" ({m['builds']['missing_today']} builds from {m['ref']} did not report)." if m["builds"]["missing_today"] else ".")
    )
    for n in m["notes"]:
        L += ["", f"> Note: {n}"]
    if res.get("causes"):
        L += ["", "## Causes of the current failures", "", "| Cause | Tests | Sites | Why | Next step |", "|---|---|---|---|---|"]
        cell = lambda t: str(t).replace("|", "/").replace("\n", " ")  # noqa: E731
        for g in res["causes"][:25]:
            L.append(f"| **{g['label']}**: {cell(g['group'])} | {g['n']} ({g['new']} new) | "
                     f"{', '.join(g['sites'][:4])} | {cell(g['why'])} | {cell(g['action'])} |")
        if len(res["causes"]) > 25:
            L.append(f"\n{len(res['causes']) - 25} more cause groups are in the HTML and JSON reports.")
    if res["rollup"]:
        L += ["", "## Top suspects", "", "| Change | Author | Branch | Top suspect for | Sites |", "|---|---|---|---|---|"]
        for r in res["rollup"][:15]:
            p = ch[r["id"]]
            title = p["title"][:70].replace("|", "/")
            L.append(f"| [{p['id']}]({p['url']}) {title} | {p['author']} | `{p['branch']}` | "
                     f"{r['top']} tests ({r['any']} as any suspect) | {', '.join(r['sites'][:5])} |")
    new = [f for f in res["failures"] if f["category"] == "new"]
    if new:
        L += ["", "## New failures"]
        by = defaultdict(list)
        for f in new:
            by[f["build"]].append(f)
        for bi, fs in sorted(by.items(), key=lambda kv: -len(kv[1])):
            b = res["builds"][bi]
            r = res["ranges"].get(b["range"] or "")
            L += ["", f"### {b['site']} / {b['buildname']} ({b['group']}): {len(fs)} new", ""]
            if r:
                rng = f"[{r['id']}]({r['url']})" if r["url"] else r["id"]
                L += [f"Code range: {rng}, {r['n_commits']} commits, {len(r['changes'])} merged changes. {r['note']}".strip(), ""]
            for f in fs[:max_list]:
                L.append(f"- [{f['test']}]({f['url']}) ({f['kind']}{': ' + f['details'] if f['details'] else ''})")
                for s in f["suspects"][:3]:
                    p = ch[s["id"]]
                    L.append(f"  - {s['confidence']} {s['score']}: [{p['id']}]({p['url']}) by **{p['author']}** "
                             f"(`{p['branch']}`): {'; '.join(s['why'])}")
                if not f["suspects"]:
                    L.append("  - no code suspect")
                if f["hint"]:
                    L.append(f"  - next step: {f['hint']}")
            if len(fs) > max_list:
                L.append(f"- ... and {len(fs) - max_list} more (see the HTML or JSON report)")
    for cat, title in (("fixed", "Fixed since reference"), ("persist", "Still failing")):
        fs = [f for f in res["failures"] if f["category"] == cat]
        if fs:
            L += ["", f"## {title} ({len(fs)})", ""]
            for f in fs[:max_list]:
                extra = _since(f)
                if f.get("onset_suspects"):
                    o = f["onset_suspects"][0]
                    extra += f"; first-day suspect [{o['id']}]({o['url']}) by {o['author']}"
                L.append(f"- {f['test']} ({f['site']} / {f['buildname']})" + (f": {extra.lstrip('; ')}" if extra else ""))
            if len(fs) > max_list:
                L.append(f"- ... and {len(fs) - max_list} more")
    L += ["", f"_Generated {m['generated']} by cdash-tracker {m['version']}. Suspect ranking is heuristic._", ""]
    return "\n".join(L)


def to_html(res: dict) -> str:
    tpl = resources.files("cdash_tracker").joinpath("template.html").read_text()
    blob = json.dumps(res, separators=(",", ":")).replace("</", "<\\/")
    title = f"{res['meta']['project']} CDash: {res['meta']['date']} vs {res['meta']['ref']}"
    return tpl.replace("__TITLE__", html.escape(title)).replace("__DATA__", blob)


def write_site(site: Path, latest_html: Path, reports_dir: Path) -> None:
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
    name = "CDash tracker"
    (site / "archive.html").write_text(
        "<!DOCTYPE html><html lang=\"en\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{name} archive</title><style>body{{font:15px/1.5 system-ui,sans-serif;max-width:720px;margin:24px auto;padding:0 14px}}"
        "table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #8884}</style>"
        f"<h1>Report archive</h1><p><a href=\"index.html\">Latest report</a></p>"
        "<table><tr><th>Comparison</th><th>New</th><th>Still failing</th><th>Fixed</th></tr>"
        + "".join(rows) + "</table></html>\n"
    )
