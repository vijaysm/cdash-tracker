"""Have Claude review the tracker's cause and attribution for each group of failures.

The tracker's rules decide first; this step is a second opinion.  For every
cause group (largest and newest first, up to --review-max) Claude is shown what
the tracker saw: representative failures with their log digests, timelines and
onset ranges, the tracker's verdict with its evidence for and against, the
candidate changes with their descriptions and the relevant parts of their
diffs, and the other changes merged in the same range.  It answers whether it
agrees, which cause and change it thinks are responsible, and the next step.
The answer is shown beside the tracker's verdict and never replaces it.

Effort is chosen per group: "low" when the case is plain (a single declared or
direct suspect, a missing file, a killed compiler, a time limit), "medium" when
there is something to weigh (several candidates, crashes, counter-evidence, no
suspect, or a cause the rules could not settle).  Answers are cached by what
the case consists of (tests, error signatures, candidates and their head
commits), so a failure that persists for days is reviewed once.
Runs only when ANTHROPIC_API_KEY is set (or --review on).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .patterns import signature

PROMPT_VERSION = 2
DEFAULT_MODEL = "claude-sonnet-5-5"
VERDICTS = ("agree", "partly", "disagree", "uncertain")
CAUSES = ("code", "expected", "suspected", "machine", "input", "intermittent", "resource", "preexisting",
          "noref", "unknown")
SIMPLE_KINDS = {"diff", "missing", "input", "memory", "resource", "timeout"}

SYSTEM = """You review an automated triage of failing tests on a CDash dashboard for {project} (source repository \
{repo}). For one group of failures the tracker has already chosen a cause and, where it could, the change (pull \
request) responsible. Check that conclusion against the evidence given: the log digests (distilled from the build \
and run logs), the pass/fail timelines, the onset range of commits, and the candidate changes with their diffs.

Cause types:
- code: a change in the onset range broke the test
- expected: a change that declares it alters answers or namelists (non-BFB) caused a baseline difference; bless after confirming
- suspected: probably a code change, but not pinned to one change
- machine: the machine, environment, modules, file system or scheduler, not the code
- input: input data are missing or unreadable
- intermittent: the test fails now and then without a code change
- resource: the build or run ran out of memory or was killed by the system
- preexisting: failing since before the history the tracker looked at
- noref: no earlier build to compare with
- unknown: the evidence does not explain it

Rules: reason only from the evidence shown; do not invent file names, functions or log lines. A change can only be \
responsible if it is in the onset range (or the range is approximate). Being in the range is not enough: tie the \
change to the error (the failing component, file, routine, input file, namelist, test settings, compiler or machine). \
Say "uncertain" when the evidence cannot settle it rather than guessing. Keep every text field short and concrete.

Answer with one JSON object and nothing else:
{{"verdict": "agree" | "partly" | "disagree" | "uncertain",
  "cause": one of the cause types,
  "culprit": "#NNNN" or null,
  "confidence": "high" | "medium" | "low",
  "summary": "one sentence: what fails and why",
  "reasoning": "two to four sentences citing the specific evidence",
  "fix": "the concrete next step for the developers",
  "check": "what to look at to confirm, or empty"}}
"agree" means the same cause and the same responsible change (or both none); "partly" means the right cause but a \
different or less certain change, or vice versa."""


def _clip(s, n):
    s = s or ""
    return s if len(s) <= n else s[: n - 15] + "\n...[truncated]"


def _relevant_patches(patches: dict, hints: set[str], budget: int) -> str:
    """Diff hunks for the files most related to the failure (component, file or routine names), within budget."""
    def rank(path):
        p = path.lower()
        return (-sum(h in p for h in hints), "test" in p, len(p))
    out, used = [], 0
    for path in sorted(patches, key=rank):
        body = patches[path] or "(binary or very large file; no diff)"
        piece = f"--- {path}\n{body}\n"
        if used + len(piece) > budget:
            room = budget - used
            if room > 400:
                out.append(_clip(piece, room))
            out.append(f"[{len(patches) - len(out)} more files not shown]")
            break
        out.append(piece)
        used += len(piece)
    return "".join(out)


def _hints(fails: list[dict]) -> set[str]:
    h = set()
    for f in fails:
        h.update(c.lower() for c in f.get("comps") or [])
        h.update(m.lower() for m in f.get("diff_models") or [])
        for name in re.findall(r"\b([\w-]+)\.(?:F90|f90|F|cpp|hpp|h|c|cxx|py|xml|nml|cmake|nc)\b", f.get("digest") or ""):
            h.add(name.lower())
        for name in re.findall(r"\b(?:in|while in) (\w{5,})", f.get("digest") or ""):
            h.add(name.lower())
    return {x for x in h if len(x) > 2}


def pick_members(res: dict, g: dict, n: int = 3) -> list[dict]:
    """Up to n failures of the group with different error signatures, those with log digests first."""
    seen, out = set(), []
    fails = [res["failures"][i] for i in g["members"]]
    for f in sorted(fails, key=lambda f: (not f.get("digest"), f.get("site", ""), f.get("test", ""))):
        sig = signature({"class": f.get("digest_class"), "digest": f.get("digest")}) if f.get("digest") else \
            (f.get("error") or {}).get("line", "") or f.get("kind", "")
        if sig in seen:
            continue
        seen.add(sig)
        out.append(f)
        if len(out) == n:
            break
    return out


def effort_for(g: dict, members: list[dict]) -> str:
    kinds = set(g.get("kinds") or {})
    plain = (g.get("type") in ("expected", "input", "resource", "noref")
             or (g.get("type") == "code" and g.get("confidence") == "high" and not g.get("against"))
             or (kinds <= SIMPLE_KINDS and len(g.get("ids") or []) <= 1 and not g.get("against")))
    hard = (g.get("type") in ("unknown", "suspected")
            or len(g.get("ids") or []) > 1 or bool(g.get("against"))
            or any(f.get("kind") in ("run", "build") and (f.get("attribution") or {}).get("status") != "named"
                   for f in members))
    return "medium" if hard or not plain else "low"


def build_case(res: dict, g: dict, patches: dict) -> tuple[str, dict, list[str]]:
    """The user message for one group, the key that identifies the case, and the candidate change ids."""
    members = pick_members(res, g)
    ranges, changes = res.get("ranges") or {}, res.get("changes") or {}
    cand = list(dict.fromkeys(list(g.get("ids") or []) +
                              [s["id"] for f in members for s in (f.get("suspects") or [])[:3]]))[:5]
    hints = _hints(members)
    L = [f"## Failure group ({g['n_tests']} failing tests, {len(g['builds'])} builds)",
         f"Builds: {', '.join(g['builds'][:12])}{' ...' if len(g['builds']) > 12 else ''}",
         f"Kinds: {json.dumps(g.get('kinds'))}; first onset {g.get('first_onset') or 'before the window'}, "
         f"last onset {g.get('last_onset') or '-'}",
         "Other failing tests in the group: " + ", ".join(sorted({res['failures'][i]['test'] for i in g['members']})[:25]),
         "", "## The tracker's conclusion",
         f"Cause: {g['type']} ({g['label']})", f"Responsible: {', '.join(g.get('ids') or []) or 'none named'}"
         f" (confidence {g.get('confidence') or 'n/a'})",
         f"Evidence for: {'; '.join(g.get('evidence') or []) or '-'}",
         f"Evidence against: {'; '.join(g.get('against') or []) or '-'}",
         f"Explanation: {_clip(g.get('why'), 900)}", f"Suggested action: {g.get('action') or '-'}", ""]
    for k, f in enumerate(members, 1):
        r = ranges.get(f.get("range") or "") or {}
        on = f.get("onset") or {}
        L += [f"## Example failure {k}: {f['test']}",
              f"Machine/build: {f['site']} / {f['buildname']} (compiler {f.get('compiler') or '?'}); kind {f['kind']}; "
              f"CDash status {f.get('status')}",
              f"Timeline, oldest to newest (F fail, P pass, N not run, . no report): {f.get('timeline') or '?'}",
              f"Onset: first failing {on.get('day') or 'before the window'}, last passing {on.get('good_day') or '-'}",
              f"Onset range: {r.get('id', '-')} on {r.get('branch', '?')}, {r.get('n_commits', '?')} commits"
              f"{', APPROXIMATE (from build times, not revisions)' if r.get('approximate') else ''}",
              "Tracker's suspects: " + ("; ".join(f"{s['id']} score {s['score']:.1f} ({', '.join(s.get('why') or [])}"
                                                   f"{'; against: ' + ', '.join(s['against']) if s.get('against') else ''})"
                                                   for s in (f.get("suspects") or [])[:3]) or "none"),
              *(["Baseline facts from CDash: " + "; ".join(f["baseline_notes"])] if f.get("baseline_notes") else []),
              *(["The range starts at the commit where the baselines were last regenerated, not at a passing build."]
                if on.get("from_bless") else []),
              "Log digest:", "```", _clip(f.get("digest") or (f.get("error") or {}).get("line") or
                                          "(no log digest; logs not available)", 2600), "```", ""]
    rng_ids = list(dict.fromkeys(c for f in members for c in (ranges.get(f.get("range") or "") or {}).get("changes", [])))
    if cand:
        L.append("## Candidate changes")
    for k, cid in enumerate(cand):
        c = changes.get(cid) or {}
        L += [f"### {cid}: {c.get('title', '?')} (by {c.get('author', '?')}, merged {c.get('merged_at', '?')})",
              f"Labels: {', '.join(c.get('labels') or []) or '-'}; {c.get('n_files', '?')} files; areas: "
              f"{', '.join(c.get('areas') or [])}",
              "Description:", _clip(c.get("summary", "").strip('"'), 1200),
              "Diff (files most related to the failure first):", "```diff",
              _relevant_patches(patches.get(cid) or {}, hints, 12000 if k == 0 else 5000) or
              "(no diff available; files: " + ", ".join(c.get("sample_files") or []) + ")", "```", ""]
    others = [c for c in rng_ids if c not in cand][:40]
    if others:
        L.append("## Other changes in the onset range")
        L += [f"- {c}: {(changes.get(c) or {}).get('title', '(not described)')}" for c in others]
    key = {"v": PROMPT_VERSION, "type": g["type"], "ids": sorted(g.get("ids") or []),
           "cand": [(c, (changes.get(c) or {}).get("head_sha")) for c in cand],
           "members": sorted({(f["test"], f["site"], signature({"class": f.get("digest_class"), "digest": f.get("digest")})
                               if f.get("digest") else f.get("kind")) for f in members})}
    return "\n".join(L), key, cand


def _call(model: str, system: str, user: str, effort: str, api_key: str, retries: int = 4) -> tuple[dict, dict]:
    body = {"model": model, "max_tokens": 6000 if effort == "low" else 12000, "system": system,
            "messages": [{"role": "user", "content": user}], "output_config": {"effort": effort}}
    last = None
    for attempt in range(retries):
        url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/") + "/v1/messages"
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
            "x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                out = json.loads(r.read().decode())
            text = "".join(b.get("text", "") for b in out.get("content", []) if b.get("type") == "text")
            return parse_answer(text), out.get("usage") or {}
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}"
            if e.code in (400, 401, 403, 404):
                raise RuntimeError(last) from None
            wait = float(e.headers.get("retry-after") or 0) or 5 * 2 ** attempt
            time.sleep(min(wait, 60))
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            last = str(e)
            time.sleep(5 * 2 ** attempt)
    raise RuntimeError(last or "no answer")


def parse_answer(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"no JSON in answer: {text[:200]!r}")
    a = json.loads(m.group(0))
    out = {"verdict": a.get("verdict") if a.get("verdict") in VERDICTS else "uncertain",
           "cause": a.get("cause") if a.get("cause") in CAUSES else "unknown",
           "culprit": a.get("culprit") if isinstance(a.get("culprit"), str) and re.fullmatch(r"#?\w[\w./-]*", a["culprit"])
           else None,
           "confidence": a.get("confidence") if a.get("confidence") in ("high", "medium", "low") else "low"}
    for k in ("summary", "reasoning", "fix", "check"):
        out[k] = str(a.get(k) or "")[:1200]
    if out["culprit"] and not out["culprit"].startswith("#") and out["culprit"].isdigit():
        out["culprit"] = "#" + out["culprit"]
    return out


def review_causes(res: dict, patches: dict, opts) -> None:
    """Attach a Claude review to the cause groups of `res` (in place) and record usage in res['meta']['review']."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    groups = sorted(res.get("causes") or [], key=lambda g: (not g.get("new"), -g["n_tests"]))
    todo, skipped = groups[: opts.review_max], max(0, len(groups) - opts.review_max)
    meta = {"model": opts.review_model, "groups": len(groups), "reviewed": 0, "cached": 0, "failed": 0,
            "skipped": skipped, "input_tokens": 0, "output_tokens": 0, "efforts": {"low": 0, "medium": 0}}
    res["meta"]["review"] = meta
    if not api_key:
        meta["note"] = "ANTHROPIC_API_KEY is not set"
        return
    cdir = Path(opts.cache_dir).expanduser() / "reviews"
    cdir.mkdir(parents=True, exist_ok=True)
    project, repo = res["meta"].get("project", ""), res["meta"].get("repo", "")
    system = SYSTEM.format(project=project, repo=repo or "unknown")

    def one(g):
        user, key, cand = build_case(res, g, patches)
        effort = effort_for(g, pick_members(res, g))
        h = hashlib.sha256(json.dumps([opts.review_model, key], sort_keys=True).encode()).hexdigest()[:24]
        path = cdir / f"{h}.json"
        if path.exists() and not opts.no_cache:
            try:
                return g, {**json.loads(path.read_text()), "cached": True}, None, effort
            except ValueError:
                pass
        try:
            ans, usage = _call(opts.review_model, system, user, effort, api_key)
        except Exception as e:  # a failed review leaves the tracker's verdict alone
            return g, None, str(e), effort
        ans.update({"model": opts.review_model, "effort": effort, "candidates": cand,
                    "reviewed_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                    "usage": {k: usage.get(k, 0) for k in ("input_tokens", "output_tokens")}})
        path.write_text(json.dumps(ans))
        return g, {**ans, "cached": False}, None, effort

    with ThreadPoolExecutor(max_workers=4) as ex:
        for g, ans, err, effort in ex.map(one, todo):
            if ans is None:
                meta["failed"] += 1
                meta.setdefault("errors", []).append(f"{g['key']}: {err[:200]}")
                continue
            g["review"] = ans
            meta["cached" if ans["cached"] else "reviewed"] += 1
            if not ans["cached"]:
                meta["efforts"][effort] += 1
                meta["input_tokens"] += ans["usage"]["input_tokens"]
                meta["output_tokens"] += ans["usage"]["output_tokens"]
    print(f"Claude review ({opts.review_model}): {meta['reviewed']} reviewed, {meta['cached']} from cache, "
          f"{meta['failed']} failed, {skipped} not reviewed; tokens in {meta['input_tokens']}, "
          f"out {meta['output_tokens']}", file=sys.stderr)
    for e in meta.get("errors", [])[:3]:
        print(f"  review error: {e}", file=sys.stderr)
