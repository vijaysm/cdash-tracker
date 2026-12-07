"""The Claude review step, against a stand-in for the Messages API."""
import json

import mock_server

from cdash_tracker.report import to_html, to_markdown
from cdash_tracker.review import effort_for, parse_answer, review_causes


def test_review_attaches_a_second_opinion_to_every_group(run_cli, mock_url, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_url)
    mock_server.REVIEWS.clear()
    res, args, _ = run_cli("--review", "on", "--cache-dir", str(tmp_path / "cache"))
    groups = res["causes"]
    assert groups and all(g.get("review") for g in groups)
    meta = res["meta"]["review"]
    assert meta["reviewed"] == len(groups) == len(mock_server.REVIEWS) and meta["failed"] == 0
    assert meta["input_tokens"] == 1000 * len(groups)
    for r in mock_server.REVIEWS:
        assert r["key"] == "sk-test" and r["version"] == "2023-06-01"
        assert r["body"]["model"] == "claude-sonnet-5-5"
        assert r["body"]["output_config"]["effort"] in ("low", "medium")
        assert "## The tracker's conclusion" in r["body"]["messages"][0]["content"]
    assert "Claude review" in to_html(res) and "| Claude review |" in to_markdown(res)

    # unchanged cases are answered from the cache
    mock_server.REVIEWS.clear()
    args.no_cache = False
    for g in groups:
        g.pop("review")
    review_causes(res, {}, args)
    assert res["meta"]["review"]["cached"] == len(groups) and not mock_server.REVIEWS


def test_review_is_skipped_without_a_key(run_cli, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    res, _, _ = run_cli()  # --review auto
    assert "review" not in res["meta"] and not any(g.get("review") for g in res["causes"])


def test_parse_answer_is_strict_about_values():
    a = parse_answer('thinking aside\n{"verdict": "maybe", "cause": "gremlins", "culprit": "9208", "confidence": "sure",'
                     ' "summary": "s", "reasoning": "r", "fix": "f"}')
    assert (a["verdict"], a["cause"], a["culprit"], a["confidence"], a["check"]) == \
        ("uncertain", "unknown", "#9208", "low", "")


def test_effort_follows_complexity():
    plain = {"type": "expected", "ids": ["#1"], "kinds": {"diff": 3}, "against": []}
    assert effort_for(plain, []) == "low"
    assert effort_for({**plain, "type": "suspected", "ids": ["#1", "#2"]}, []) == "medium"
    assert effort_for({**plain, "against": ["fails elsewhere without it"]}, []) == "medium"
    crash = {"type": "code", "ids": ["#1"], "kinds": {"run": 2}, "against": [], "confidence": "medium"}
    assert effort_for(crash, [{"kind": "run", "attribution": {"status": "candidates"}}]) == "medium"
