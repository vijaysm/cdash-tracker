"""Evidence beyond the change's own metadata, and the rule that decides when a
single change may be named as the cause of a failure.

Evidence types (tags) and what they mean:

  component    the change edits code of a component the test exercises
  machine      the change edits machine files that name the failing machine
  log          the failing part of the test output names a file the change edits
  patch        the change's diff mentions this test's grid, compset or testmods
  input-file   the change's diff refers to an input file the test reports missing
  cross-build  the same test started failing on another build, and the change
               is in that build's onset range too
  declared     the change declares this kind of failure (non-BFB against a DIFF)

Counter-evidence lowers a score and is listed separately:

  contradicted the same test started failing on another build whose onset range
               does not contain the change
  exonerated   the same test passes on another build whose code contains the change
"""
from __future__ import annotations

import re

STRONG = {"component", "machine", "log", "patch", "input-file", "cross-build"}
CORROBORATING = {"log", "patch", "input-file", "cross-build", "machine"}
CRASH_KINDS = {"run", "build", "timeout", "unknown", "notrun"}
MARGIN = 1.5


def _word(token: str, text: str) -> bool:
    return bool(token) and re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", text) is not None


def missing_files(output: str) -> list[str]:
    """Base names of the input files a CIME log reports as missing."""
    names = []
    for m in re.finditer(r"missing file[^=\n]*=\s*'([^']+)'|No such file or directory:?\s*'?(/[\w./\-]+)", output or ""):
        p = m.group(1) or m.group(2)
        b = p.rstrip("/").rsplit("/", 1)[-1]
        if b and b not in names:
            names.append(b)
    return names[:10]


def log_path(output: str) -> str:
    """The machine-side log CIME points to ('See log file for details: ...' or 'cat ...')."""
    m = re.search(r"See log file for details:\s*(\S+)|BUILD FAIL:.*?cat\s+(\S+)", output or "")
    return (m.group(1) or m.group(2)) if m else ""


def diff_evidence(change: dict, info: dict, missing: list[str], profile) -> tuple[float, list, list, set]:
    """Evidence from the change's diff text. -> (delta, reasons for, reasons against, tags)."""
    s, why, against, tags = 0.0, [], [], set()
    patches = change.get("patches") or {}
    files = change.get("files") or []
    test_list = re.compile(profile.d["test_list_pattern"])
    relevant = {f: p for f, p in patches.items() if not test_list.search(f)}
    text = "\n".join(relevant.values())
    paths = "\n".join(f for f in files if not test_list.search(f))
    fields = info.get("fields") or {}

    # testmods directories the test uses (CIME: <comp>-<mod> -> testmods_dirs/<comp>/<mod>)
    mods = [m for m in (fields.get("mods") or "").split(".") if m]
    tm = [m.replace("-", "/", 1) for m in mods if "-" in m]
    hit_tm = [t for t in tm if f"/{t}/" in paths + "/" or f"/{t}\n" in paths + "\n"]
    if hit_tm:
        s += 2.5
        why.append(f"edits the testmods {', '.join(hit_tm)} this test uses")
        tags.add("patch")
    # grid and compset named in the diff (outside files that merely list tests)
    named = [v for v in (fields.get("grid"), fields.get("compset"))
             if v and len(v) >= 5 and (_word(v, text) or _word(v, paths))]
    # parts of the grid alias (atmosphere and ocean meshes), e.g. oQU240 in T62_oQU240
    parts = [g for g in (fields.get("grid") or "").split("_") if len(g) >= 6 and g not in named
             and (_word(g, text) or _word(g, paths))]
    if (named or parts) and not hit_tm:
        s += 1.5 if named else 1.0
        why.append(f"its diff mentions {', '.join(named + parts)}")
        tags.add("patch")

    # the directory of a failing unit test's sources (standalone tests name their source files)
    tdirs = [t for t in info.get("test_dirs") or [] if any(f"/{t}/" in f"/{f}" for f in files)]
    if tdirs:
        s += 2.5
        why.append(f"edits {tdirs[0]}, the code this unit test checks")
        tags.add("patch")

    # missing input files
    if missing:
        exact = [m for m in missing if m in text or m in paths]
        if exact:
            s += 4.0
            why.append(f"its diff refers to {exact[0]}, which the test reports missing")
            tags.add("input-file")
        else:
            for m in missing:
                parts = [p for p in re.split(r"[._\-]", m) if len(p) >= 6]
                dates = [p for p in parts if p.isdigit() and len(p) >= 8]
                others = [p for p in parts if not p.isdigit()]
                if dates and any(_word(d, text) for d in dates) and any(o in text or o in paths for o in others):
                    s += 3.0
                    why.append(f"its diff introduces the dated file version ({dates[0]}) of {m}, "
                               "which the test reports missing")
                    tags.add("input-file")
                    break

    # a component's own machine settings (e.g. HOMME's standalone machine files) for this machine
    machine = info.get("machine", "").lower()
    tcomps = {c.lower() for c in info.get("comps", ())}
    def primary(f):  # the component a path belongs to first (homme for components/homme/...)
        k, comps, _, _ = profile.classify_path(f)
        return k == "component" and comps and sorted(comps, key=lambda c: c not in f.lower())[0].lower()

    own = [f for f in files if re.search(r"machine", f, re.I) and _word(machine, f.lower()) and primary(f) in tcomps]
    if machine and own:
        s += 2.0
        why.append(f"edits the {machine} settings of a component this test builds ({own[0].rsplit('/', 1)[-1]})")
        tags.add("machine")

    # machine-file-only changes that cannot reach this machine or compiler
    kinds = [profile.classify_path(f)[0] for f in files]
    counted = [k for k in kinds if k != "ignore"]
    if counted and all(k == "machine" for k in counted):
        mtext = (paths + "\n" + text + "\n" + change.get("title", "")).lower()
        compiler = info.get("compiler", "").lower()
        mentioned = {c for c in profile.d["compilers"] if _word(c, mtext)}
        if compiler and mentioned and compiler not in mentioned and not _word(machine, mtext):
            s -= 1.5
            against.append(f"its machine-file edits mention only compiler(s) {', '.join(sorted(mentioned))}; "
                           f"this test uses {compiler}")
        elif machine and not _word(machine, mtext):
            s -= 1.0
            against.append(f"it edits machine files only, and none of its edits mention {machine}")
    return s, why, against, tags


def decide(ranked: list, kind: str, profile) -> dict:
    """Name one change only when the evidence singles it out.

    A change is named when its score reaches the 'high' threshold, no other
    change in the range scores within MARGIN of it, it has at least one kind
    of direct evidence, nothing contradicts it, and, for crashes and build
    failures (where touching a component is weak evidence), at least one
    corroborating kind of evidence.  Otherwise the close candidates are
    listed and no one is named.
    """
    medium, high = profile.w["medium"], profile.w["high"]
    ranked = sorted(ranked, key=lambda x: -x["score"])
    if not ranked or ranked[0]["score"] < medium:
        return {"status": "none", "ids": [], "confidence": "", "reason": "no change in the range scores above the "
                "suspect threshold"}
    top = ranked[0]
    rivals = [x for x in ranked[1:] if x["score"] >= max(medium, top["score"] - MARGIN)]
    strong = top["tags"] & STRONG
    crash = kind in CRASH_KINDS
    blockers = []
    if top["score"] < high:
        blockers.append(f"its score ({top['score']}) is below the naming threshold ({high})")
    if rivals:
        blockers.append(f"{len(rivals)} other change(s) score within {MARGIN} of it")
    if not strong:
        blockers.append("it has no direct evidence (only labels or shared code)")
    if top.get("contradicted"):
        blockers.append("other builds contradict it")
    if crash and not (top["tags"] & CORROBORATING):
        blockers.append("for a crash or build failure, touching the component alone is not enough, and there is "
                        "no log, diff or cross-site evidence")
    if not blockers:
        conflict = "label-conflict" in top["tags"]
        return {"status": "named", "ids": [top["id"]],
                "confidence": "high" if len(strong) >= 2 and not conflict else "medium",
                "reason": "Confidence lowered: the change's own labels say it should not cause this kind of failure."
                if conflict else ""}
    return {"status": "candidates", "ids": [top["id"]] + [r["id"] for r in rivals][:4], "confidence": "low",
            "reason": "Not named because " + "; ".join(blockers) + "."}


def decide_diff(a: dict, ranked: list, diff_comps: list, profile) -> dict:
    """The decision for a baseline difference.

    Answers that differ after several changes declared answer-changing cannot be divided between those
    changes from one comparison: every one of them moves the fields.  So the declared changes that edit
    the component whose output differs (or, when the differing component is not known, a component the
    test runs) are returned together, however their scores compare; scores only order them.  One such
    change is named even when undeclared changes score as high, with lower confidence.
    """
    medium = profile.w["medium"]
    part = [s for s in ranked if s.get("declared") and s["score"] >= medium and not s.get("contradicted")
            and (s.get("hits_diff") if diff_comps else "component" in s["tags"])]
    where = ", ".join(diff_comps) or "the components this test runs"
    if len(part) >= 2:
        ids = [s["id"] for s in part]
        return {"status": "set", "ids": ids[:6], "confidence": "medium",
                "reason": f"{len(ids)} changes in the onset range declare answer changes and edit {where}; the "
                          "difference is expected from them together and one comparison cannot divide it between them."}
    if len(part) == 1 and a["status"] != "named":
        others = [s["id"] for s in ranked if s["id"] != part[0]["id"] and s["score"] >= part[0]["score"] - MARGIN
                  and s["score"] >= medium][:3]
        return {"status": "named", "ids": [part[0]["id"]], "confidence": "medium" if not others else "low",
                "reason": f"The only change in the onset range that declares answer changes and edits {where}."
                          + (f" Also scoring close, without declaring answer changes: {', '.join(others)}." if others else "")}
    return a
