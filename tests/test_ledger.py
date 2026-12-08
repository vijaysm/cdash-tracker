"""The ledger: one record per failing test on one build, across reports."""
import json

from cdash_tracker import ledger


def rep(day, fails=(), fixed=(), builds=(("m", "b"),), first="2026-11-24", stale=()):
    F = [{"site": "m", "buildname": "b", "test": t, "category": "persist", "kind": "run", "url": f"u/{t}",
          "onset": {"known": bool(o), "day": o}, "cause": {"type": "suspected", "label": "code"},
          "attribution": {"status": "candidates", "ids": ["#1"]}, **({"stale_days": 2, "ran_on": "2026-11-29"} if t in stale else {})}
         for t, o in fails]
    F += [{"site": "m", "buildname": "b", "test": t, "category": "fixed", "kind": "diff", "resolution": {"how": how}} for t, how in fixed]
    return {"meta": {"date": day, "days": [first, day], "project": "P"}, "failures": F, "changes": {},
            "builds": [{"site": s, "buildname": b, "cur": {"id": 1, "stale_days": 0, "partial": False}} for s, b in builds]}


def test_age_survives_the_history_window_and_closing_is_recorded():
    led = ledger.update(None, rep("2026-12-01", [("old", ""), ("t", "2026-11-30")]))
    for d in ("2026-12-02", "2026-12-03"):
        led = ledger.update(led, rep(d, [("old", ""), ("t", "2026-11-30")]))
    led = ledger.update(led, rep("2026-12-20", [("old", "")], first="2026-12-13", builds=()))
    # the report on the 20th no longer knows when "old" started; the ledger does (a lower bound)
    f = ledger.facts(led["entries"]["m | b | old"], "2026-12-20")
    assert (f["opened"], f["known"], f["age"]) == ("2026-11-24", False, 27)
    # "t" is not in the report and its build did not run that day: still open, then gone after two weeks
    ep = led["entries"]["m | b | t"]["episodes"][-1]
    assert ep["closed"] == "2026-12-20" and ep["how"] == "gone"
    led = ledger.update(led, rep("2026-12-21", fixed=[("old", "blessed")]))
    ep = led["entries"]["m | b | old"]["episodes"][-1]
    assert (ep["closed"], ep["how"], ep["days_open"]) == ("2026-12-21", "blessed", 27)


def test_rerunning_a_day_does_not_count_it_twice():
    led = ledger.update(None, rep("2026-12-01", [("t", "2026-12-01")]))
    led = ledger.update(led, rep("2026-12-02", [("t", "2026-12-01")]))
    again = ledger.update(led, rep("2026-12-02", [("t", "2026-12-01")]))
    assert again["entries"] == led["entries"] and led["entries"]["m | b | t"]["episodes"][-1]["days_seen"] == 2
    # new results for the same day: the test passes after all
    fixed = ledger.update(again, rep("2026-12-02", fixed=[("t", "passes")]))
    assert fixed["entries"]["m | b | t"]["episodes"][-1]["closed"] == "2026-12-02"
    # and a report for an older day changes nothing
    assert ledger.update(fixed, rep("2026-12-01", [("x", "")])) is fixed


def test_a_failure_that_comes_back_is_a_new_episode():
    led = ledger.update(None, rep("2026-12-01", [("t", "2026-12-01")]))
    led = ledger.update(led, rep("2026-12-02"))          # build ran in full without it: closed
    assert led["entries"]["m | b | t"]["episodes"][-1]["how"] == "passes"
    led = ledger.update(led, rep("2026-12-04", [("t", "2026-12-04")]))
    f = ledger.facts(led["entries"]["m | b | t"], "2026-12-04")
    assert f["episodes"] == 2 and f["regressed"] and f["prev_closed"] == "2026-12-02" and not f["flaky"]
    led = ledger.update(led, rep("2026-12-05"))
    led = ledger.update(led, rep("2026-12-06", [("t", "")]))  # onset unknown: the ledger knows it passed on the 5th
    e = led["entries"]["m | b | t"]
    assert e["episodes"][-1]["opened"] == "2026-12-06" and ledger.facts(e, "2026-12-06")["flaky"]
    res = rep("2026-12-06", [("t", "")])
    ledger.annotate(res, led)
    assert res["failures"][0]["ledger"]["episodes"] == 3


def test_a_carried_build_keeps_the_failure_open_without_new_sightings():
    led = ledger.update(None, rep("2026-12-01", [("t", "2026-12-01")]))
    led = ledger.update(led, rep("2026-12-02", [("t", "2026-12-01")], stale=("t",), builds=()))
    ep = led["entries"]["m | b | t"]["episodes"][-1]
    assert ep["last_seen"] == "2026-12-01" and ep["carried"] and ep["days_seen"] == 1 and not ep.get("closed")


def test_skipped_days_are_read_from_the_reports_and_the_page_is_written(tmp_path):
    for d, f in (("2026-12-01", [("t", "2026-12-01"), ("u", "2026-12-01")]), ("2026-12-02", [("t", "2026-12-01")])):
        (tmp_path / f"report-{d}-vs-2026-11-30.json").write_text(json.dumps(rep(d, f)))
    led = ledger.update(None, rep("2026-12-03", [("t", "2026-12-01")]), tmp_path)
    assert led["entries"]["m | b | t"]["episodes"][-1]["days_seen"] == 3
    assert led["entries"]["m | b | u"]["episodes"][-1]["closed"] == "2026-12-02"
    ledger.save(tmp_path / "ledger.json", led)
    assert ledger.load(tmp_path / "ledger.json")["entries"] == led["entries"]
    s = ledger.summarize(led)
    assert s["stats"]["open"] == 1 and s["stats"]["closed"] == 1 and s["stats"]["median_fix"] == 1
    assert [x["open"] for x in s["series"]] == [2, 1, 1]
    page = ledger.write_history(tmp_path, led, {"#1": {"url": "https://x/1", "author": "a"}}).read_text()
    assert "__DATA__" not in page and "rerunWidget" in page and '"#1"' in page


def test_a_second_answer_change_behind_a_standing_diff_is_seen():
    def diff(day, n, rms, bless="aaa"):
        r = rep(day, [("t", "2026-12-01")])
        r["failures"][0].update(kind="diff", build=0, comps=["eam"], baseline={
            "fields_differing": n, "files_differing": 1, "bless_sha": bless, "worst_fields": [{"var": "T", "normalized_rms": rms}]})
        r["builds"][0].update(ref={"start": 1000}, cur={"id": 1, "start": 90000, "stale_days": 0})
        r["changes"] = {"#5": {"merged_at": "1970-01-01T12:00:00Z", "areas": ["eam"]},
                        "#6": {"merged_at": "1970-01-01T12:00:00Z", "areas": ["mpas-ocean"]},
                        "#7": {"merged_at": "1970-01-03T12:00:00Z", "areas": ["eam"]}}
        return r
    led = ledger.update(None, diff("2026-12-01", 12, 1e-3))
    led = ledger.update(led, diff("2026-12-02", 12, 1e-3))
    assert not led["entries"]["m | b | t"]["episodes"][-1].get("fp_changes")
    res = diff("2026-12-03", 40, 2e-2)
    led = ledger.update(led, res)
    ledger.annotate(res, led)
    ac = res["failures"][0]["ledger"]["answers_changed"]
    assert ac["day"] == "2026-12-03" and ac["from"] == "12 fields in 1 files" and ac["to"] == "40 fields in 1 files"
    # the largest differences alone are not a fingerprint: CDash shows an excerpt that varies from day to day
    assert ledger.fingerprint(diff("2026-12-03", 40, 9e-1)["failures"][0]) == ac["to"]
    assert ac["candidates"] == ["#5"]
    # new baselines explain a new difference: not a second change
    res = diff("2026-12-04", 3, 5e-6, bless="bbb")
    led = ledger.update(led, res)
    ledger.annotate(res, led)
    assert res["failures"][0]["ledger"]["answers_changed"] is None
