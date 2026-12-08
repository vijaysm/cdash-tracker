"""The path of changes from the integration branch to the release branch (E3SM: next -> master).

For every change merged into the integration branch in the window: when it went
in, whether it has reached the release branch and when, the impact its merge
message states (BFB, non-BFB, NML ...), and whether the project's gate was
respected: changes outside the fast-track paths must first be tested on the
integration branch, on each required site, before they graduate.  "Tested"
means a build of the integration branch on that site whose source revision
contains the change and that started before the change reached the release
branch.  The tracker adds what it knows of each change: the failures it was
named for or is a candidate for.

Configured per profile in a [release] table; projects without one skip this.
"""
from __future__ import annotations

import datetime as dt
import re


def _when(c) -> str:
    return (c.get("commit", {}).get("committer") or {}).get("date", "")


def _utc(iso: str) -> str:
    """An ISO time in UTC (commit times carry the committer's own zone)."""
    t = _epoch(iso)
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else ""


def _epoch(iso: str):
    try:
        return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def build_release(profile, lg, gh, days, data, builds_of_day, rollup, changes_known, cdash, jobs=8) -> dict | None:
    """-> {"from", "to", "rule", "rows": [...], "counts": {...}} or None when not configured or not answerable."""
    cfg = profile.d.get("release") or {}
    src, dst = cfg.get("from"), cfg.get("to")
    if not (src and dst and lg and gh):
        return None
    since = (days[-1] - dt.timedelta(days=int(cfg.get("days", 7)))).isoformat()
    merged = lg.first_parent(src, since)
    if merged is None:
        return None
    landed = lg.first_parent(dst, (days[-1] - dt.timedelta(days=int(cfg.get("days", 7)) + 21)).isoformat()) or []
    dst_head = lg.head(dst)
    fast = [re.compile(p) for p in cfg.get("fast_track", [])]
    required = list(cfg.get("required_sites", []))

    # builds of the integration branch on the required sites, with their revisions and start times
    tested = []
    for d in days:
        for b in builds_of_day(d):
            if b["site"] in required and profile.branch_for(b["buildname"]) == src:
                if "start_iso" not in b:
                    cdash.build_info(b)
                if not b.get("revision"):
                    b["revision"] = cdash.revision_from_tests(b)
                t = _epoch(b.get("start_iso") or "") or b.get("start")
                if b.get("revision") and t:
                    tested.append((b["site"], b["revision"], t, b["id"]))

    def landing(tip, number):
        """The merge on the release branch that brought this change, or None."""
        for c in landed:
            ps = [p.get("sha") for p in c.get("parents", [])]
            if tip and tip in ps[1:]:
                return c
            if number and gh._pr_number(c["commit"]["message"].split("\n", 1)[0]) == str(number):
                return c
        return None

    reverted = {}
    for c in merged:
        m = re.search(r'Revert "?Merge (?:branch|pull request) [\'"]?([^\'" ]+)', c["commit"]["message"])
        pr = gh._pr_number(c["commit"]["message"]) if c["commit"]["message"].startswith("Revert") else None
        if c["commit"]["message"].startswith("Revert") and (m or pr):
            reverted[pr or m.group(1)] = _when(c)

    # a change merged again after updates: the newest merge is the row, the first merge is kept beside it
    first_merge = {}
    for c in merged:  # newest first
        n = gh._pr_number(c["commit"]["message"].split("\n", 1)[0])
        if n and not c["commit"]["message"].startswith("Revert"):
            first_merge[n] = _when(c)

    rows = []
    for chg in gh.changes_from_commits(merged, src):
        if chg["msg"].startswith("Revert"):
            continue
        c = chg["commit"]
        tip = (c.get("parents") or [{}, {}])[-1].get("sha", "") if len(c.get("parents") or []) > 1 else ""
        cid = f"#{chg['pr']}" if chg["pr"] else chg["sha"][:9]
        known = changes_known.get(cid)
        d = known if known and known.get("files_all") is not None else gh.describe(chg)
        files = d.get("files_all") or d.get("files") or []
        outside = [f for f in files if not any(rx.search(f) for rx in fast)]
        land = landing(tip, chg["pr"])
        on_dst = bool(land) or bool(tip and dst_head and lg.is_ancestor(tip, dst_head))
        t_in, t_out = _epoch(_when(c)), _epoch(_when(land)) if land else None
        sites_ok = sorted({s for s, rev, t, _ in tested if (t_out is None or t < t_out) and t > (t_in or 0)
                           and lg.is_ancestor(tip or chg["sha"], rev)})
        missing = [s for s in required if s not in sites_ok]
        bm = re.search(r"Merge (?:remote-tracking )?branch '([^']+)'", chg["msg"])
        rev = reverted.get(str(chg["pr"])) or (reverted.get(bm.group(1)) if bm else None)
        if rev:
            gate, state = "reverted", "reverted"
        elif not files:
            gate, state = "files unknown", "landed" if on_dst else "waiting"
        elif not outside:
            gate, state = "fast-track paths only (same-day allowed)", "landed" if on_dst else "waiting"
        elif on_dst:
            gate = (f"tested on {' + '.join(sites_ok)}" if not missing else
                    f"reached {dst} before {src} testing on {', '.join(missing)}")
            state = "landed" if not missing else "early"
        else:
            gate = ("tested; ready to graduate" if not missing else f"waiting for {src} testing on {', '.join(missing)}")
            state = "ready" if not missing else "waiting"
        tags = [l for l in d.get("labels", []) if re.fullmatch(r"(?i)(non-?)?bfb|nml|nl diffs?|n?cc|climate changing|roundoff", l)]
        roll = rollup.get(cid) or {}
        rows.append({
            "id": cid, "title": d.get("title") or chg["msg"], "author": d.get("author", ""), "url": d.get("url", ""),
            "into_src": _utc(_when(c)), "into_dst": _utc(_when(land)) if land else "", "on_dst": on_dst,
            "reverted": _utc(rev) if rev else "",
            "first_into_src": _utc(first_merge.get(str(chg["pr"]), "")) if chg["pr"] and
            first_merge.get(str(chg["pr"])) != _when(c) else "",
            "landing_sha": land["sha"] if land else "",
            "state": state, "gate": gate, "impact": tags, "outside": outside[:3], "n_outside": len(outside),
            "tested_on": sites_ok, "named": roll.get("named", 0), "candidate": roll.get("candidate", 0),
            "summary": (d.get("summary") or "").split("\n")[0][:140],
        })
    rows.sort(key=lambda r: r["into_src"], reverse=True)
    counts = {k: sum(r["state"] == k for r in rows) for k in ("landed", "early", "ready", "waiting", "reverted")}
    return {"from": src, "to": dst, "rule": cfg.get("rule", ""), "days": int(cfg.get("days", 7)), "rows": rows,
            "counts": counts, "required_sites": required}
