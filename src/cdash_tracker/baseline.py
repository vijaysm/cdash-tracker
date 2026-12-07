"""What a test's CDash output says about its baselines.

CIME prints, in every test's output:
  * the source revision it ran ("e3sm model version found: <sha>");
  * when the baselines it compares with were last regenerated
    ("Most recent bless: sha:<sha> date:<date>");
  * each namelist file that differs from the baseline, with the variables
    (the NLCOMP phase; CDash counts such a test as passed, "NLFAIL");
  * for a baseline DIFF, cprnc's per-file results: how many fields differ and
    the RMS of each, or that only the list of fields changed.

These are facts no log archive is needed for.  The bless commit bounds the
changes that can explain a DIFF: baselines regenerated at commit S already
contain the effect of everything up to S.
"""
from __future__ import annotations

import re

VERSION_RE = re.compile(r"(?:e3sm )?model version found:\s*([0-9a-f]{7,40})\b")
BLESS_RE = re.compile(r"Most recent bless:\s*sha:([0-9a-f]{7,40})\s+date:(\d{4}-\d\d-\d\d)[_T ]?([\d:]*)")
NL_HEAD_RE = re.compile(r"Comparison failed between '([^']*)'\s+with\s+'([^']*)'")
NL_VAR_RES = [
    (re.compile(r"missing variable: '([^']+)'"), "removed"),
    (re.compile(r"found extra variable: '([^']+)'"), "added"),
    (re.compile(r"(?:list|dict) variable '([^']+)'"), "changed"),
    (re.compile(r"^\s*BASE:\s*([\w%()]+)\s*="), "changed"),
    (re.compile(r"Missing namelist: (\S+)"), "removed"),
    (re.compile(r"Found extra namelist: (\S+)"), "added"),
]
FIELDLIST_RE = re.compile(r"FIELDLIST field lists differ \(otherwise bit-for-bit\)")
NO_BASELINE_RE = re.compile(r"BFAIL baseline directory [^\n]* does not exist")
RMS_RE = re.compile(r"^\s*RMS\s+(\S+)\s+([\d.Ee+-]+)\s+NORMALIZED\s+([\d.Ee+-]+)", re.M)
NONZERO_RE = re.compile(r"of which\s+(\d+) had non-zero differences")


def model_version(text: str):
    m = VERSION_RE.search(text or "")
    return m.group(1) if m else None


def namelist_diffs(text: str) -> dict:
    """{namelist file: [{var, how}]} from the NLCOMP section(s) of a CIME test output."""
    out, cur = {}, None
    for line in (text or "").splitlines():
        m = NL_HEAD_RE.search(line)
        if m:
            cur = out.setdefault(m.group(1).rsplit("/", 1)[-1], [])
            continue
        if cur is None:
            continue
        if re.match(r"\s*-{10,}\s*$", line) or re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d: ", line):
            cur = None  # the next phase's section
            continue
        for rx, how in NL_VAR_RES:
            mv = rx.search(line)
            if mv:
                if not any(v["var"] == mv.group(1) for v in cur):
                    cur.append({"var": mv.group(1), "how": how})
                break
    return {f: v for f, v in out.items()}


def parse(text: str) -> dict:
    """Baseline facts in one test's CDash output; empty values when absent."""
    text = text or ""
    b = BLESS_RE.search(text)
    rms = sorted(((float(n), v) for v, _a, n in RMS_RE.findall(text) if _num(n)), reverse=True)
    seen, worst = set(), []
    for n, v in rms:
        if v not in seen:
            seen.add(v)
            worst.append({"var": v, "normalized_rms": n})
    nonzero = [int(x) for x in NONZERO_RE.findall(text)]
    return {
        "model_version": model_version(text),
        "bless_sha": b.group(1) if b else None,
        "bless_date": b.group(2) if b else None,
        "bless_time": (b.group(3) or "") if b else "",
        "namelists": namelist_diffs(text),
        "fieldlist_only": bool(FIELDLIST_RE.search(text)),
        "no_baseline": bool(NO_BASELINE_RE.search(text)),
        "fields_differing": sum(nonzero),
        "files_differing": sum(1 for x in nonzero if x),
        "worst_fields": worst[:5],
    }


def bless_epoch(b: dict):
    """The bless time as an epoch, reading the printed local time as if it were UTC; None when absent."""
    import datetime as dt
    if not b.get("bless_date"):
        return None
    try:
        t = dt.datetime.fromisoformat(f"{b['bless_date']}T{b.get('bless_time') or '00:00:00'}")
    except ValueError:
        return None
    return t.replace(tzinfo=dt.timezone.utc).timestamp()


def _num(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def describe(b: dict) -> list[str]:
    """Short lines for a digest or an explanation."""
    L = []
    if b.get("fieldlist_only"):
        L.append("only the list of output fields differs from the baseline; values are otherwise bit-for-bit")
    if b.get("fields_differing"):
        worst = ", ".join(f"{w['var']} ({w['normalized_rms']:.1e})" for w in b.get("worst_fields") or [])
        L.append(f"{b['fields_differing']} fields differ from the baseline in {b['files_differing']} files"
                 + (f"; largest normalized RMS: {worst}" if worst else ""))
    for f, vs in (b.get("namelists") or {}).items():
        L.append(f"namelist {f} differs from the baseline: "
                 + ", ".join(f"{v['var']} ({v['how']})" for v in vs[:8]) + (" ..." if len(vs) > 8 else ""))
    if b.get("bless_sha"):
        L.append(f"baselines last blessed {b['bless_date']} at {b['bless_sha'][:10]}")
    return L
