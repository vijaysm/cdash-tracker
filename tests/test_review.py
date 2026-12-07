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
    assert '"name":"Claude"' in to_html(res).replace('": "', '":"') and "| Claude review |" in to_markdown(res)
    assert meta["api"] == "anthropic" and meta["name"] == "Claude"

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


def test_any_openai_compatible_server_can_review(run_cli, mock_url, tmp_path, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LLM_ENDPOINT", mock_url + "/v1")
    monkeypatch.setenv("LLM_MODEL", "llama-3.3-70b")
    monkeypatch.setenv("LLM_KEY", "k-123")
    mock_server.CHATS.clear()
    res, _, _ = run_cli()  # --review auto: LLM_KEY is set
    meta = res["meta"]["review"]
    groups = res["causes"]
    assert meta["api"] == "openai" and meta["model"] == "llama-3.3-70b" and meta["failed"] == 0
    assert meta["reviewed"] == len(groups) and all(g["review"]["verdict"] == "agree" for g in groups)
    assert meta["input_tokens"] == 500 * len(groups)
    ok = [c for c in mock_server.CHATS if "reasoning_effort" not in c["body"]]
    # the server refused reasoning_effort once (or once per concurrent first call); it was dropped for the rest
    assert len(ok) == len(groups) and len(mock_server.CHATS) - len(ok) <= 4
    c = ok[0]
    assert c["auth"] == "Bearer k-123" and c["path"] == "/v1/chat/completions"
    assert [m["role"] for m in c["body"]["messages"]] == ["system", "user"]
    html = to_html(res)
    assert "llama-3.3-70b" in html and "| llama-3.3-70b review |" in to_markdown(res)


def test_endpoint_and_protocol_resolution():
    from cdash_tracker.llm import LLM
    a = LLM(env={"ANTHROPIC_API_KEY": "k"})
    assert (a.api, a.url, a.model, a.name) == ("anthropic", "https://api.anthropic.com/v1/messages", "claude-sonnet-5-5", "Claude")
    o = LLM(env={"LLM_ENDPOINT": "http://localhost:11434/v1", "LLM_MODEL": "qwen2.5-coder:32b"})
    assert (o.api, o.url, o.configured, o.name) == ("openai", "http://localhost:11434/v1/chat/completions", True, "qwen2.5-coder")
    assert LLM(env={"LLM_ENDPOINT": "https://gw.lab.gov/api/chat/completions", "LLM_MODEL": "m", "LLM_KEY": "k"}).url \
        == "https://gw.lab.gov/api/chat/completions"
    assert LLM(env={"LLM_ENDPOINT": "https://proxy.lab.gov/anthropic", "LLM_KEY": "k"}).url == "https://proxy.lab.gov/anthropic/v1/messages"
    assert LLM(env={"LLM_ENDPOINT": "https://x.y/v1", "LLM_API": "anthropic", "LLM_KEY": "k"}).url == "https://x.y/v1/messages"
    assert not LLM(env={}).configured and not LLM(env={"LLM_ENDPOINT": "http://h/v1"}).configured  # no model named
