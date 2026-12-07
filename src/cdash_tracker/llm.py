"""One chat call to whichever model the site has: Anthropic's Messages API or an OpenAI-compatible one.

Settings (environment):
  LLM_ENDPOINT   base URL or full URL of the API.  Default https://api.anthropic.com.  For an OpenAI-compatible
                 server give its base (https://host/v1) or the full .../chat/completions URL: OpenAI, Azure-style
                 gateways, vLLM, Ollama, LiteLLM, lab gateways.
  LLM_MODEL      model name as that server knows it (default claude-sonnet-5-5 for Anthropic).
  LLM_KEY        the key; a local server that needs none may leave it unset.
  LLM_API        "anthropic" or "openai" to force the protocol; otherwise it follows the endpoint.
  LLM_AUTH_HEADER  header that carries the key on an OpenAI-compatible server when it is not
                 "Authorization: Bearer" (for example "api-key").
ANTHROPIC_API_KEY and ANTHROPIC_BASE_URL keep working as before.

Servers differ in the optional parameters they accept (reasoning effort, token-limit name, JSON mode).  A
parameter a server rejects with HTTP 400 is dropped and the call repeated, and it stays dropped for the run.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

DEFAULT_MODEL = "claude-sonnet-5-5"


class LLM:
    def __init__(self, model: str | None = None, env=os.environ):
        self.key = env.get("LLM_KEY") or env.get("ANTHROPIC_API_KEY") or env.get("OPENAI_API_KEY") or ""
        endpoint = (env.get("LLM_ENDPOINT") or env.get("ANTHROPIC_BASE_URL") or "").rstrip("/")
        api = (env.get("LLM_API") or "").lower()
        if api not in ("anthropic", "openai"):
            if endpoint:
                api = "anthropic" if "anthropic" in endpoint or endpoint.endswith("/messages") else "openai"
            else:
                api = "openai" if env.get("OPENAI_API_KEY") and not env.get("ANTHROPIC_API_KEY") and not env.get("LLM_KEY") \
                    else "anthropic"
            if env.get("ANTHROPIC_BASE_URL") and not env.get("LLM_ENDPOINT"):
                api = "anthropic"
        self.api = api
        if api == "anthropic":
            base = endpoint or "https://api.anthropic.com"
            self.url = base if base.endswith("/messages") else base + ("/messages" if base.endswith("/v1") else "/v1/messages")
        else:
            base = endpoint or "https://api.openai.com/v1"
            self.url = base if base.endswith("/completions") else \
                base + ("/chat/completions" if base.rsplit("/", 1)[-1].startswith("v") and base.rsplit("/", 1)[-1][1:].isdigit()
                        else "/v1/chat/completions")
        self.model = model or env.get("LLM_MODEL") or (DEFAULT_MODEL if api == "anthropic" else "")
        self.auth_header = env.get("LLM_AUTH_HEADER", "")
        self.explicit_endpoint = bool(endpoint)
        self.dropped: set[str] = set()
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        """A key, or an explicitly named endpoint (local servers need no key), and a model."""
        return bool(self.model) and bool(self.key or self.explicit_endpoint)

    @property
    def name(self) -> str:
        return "Claude" if "claude" in self.model.lower() else self.model.split("/")[-1].split(":")[0] or "AI"

    def _request(self, system: str, user: str, effort: str, max_tokens: int):
        d = self.dropped
        if self.api == "anthropic":
            body = {"model": self.model, "max_tokens": max_tokens, "system": system,
                    "messages": [{"role": "user", "content": user}]}
            if "effort" not in d:
                body["output_config"] = {"effort": effort}
            headers = {"x-api-key": self.key, "anthropic-version": "2023-06-01"}
        else:
            body = {"model": self.model, "messages": [{"role": "system", "content": system},
                                                      {"role": "user", "content": user}]}
            body["max_completion_tokens" if "max_tokens" in d else "max_tokens"] = max_tokens
            if "token_limit" in d:
                body.pop("max_tokens", None)
                body.pop("max_completion_tokens", None)
            if "effort" not in d:
                body["reasoning_effort"] = effort
            if "json_mode" not in d:
                body["response_format"] = {"type": "json_object"}
            headers = {self.auth_header: self.key} if self.auth_header else \
                ({"Authorization": f"Bearer {self.key}"} if self.key else {})
        return body, {**headers, "content-type": "application/json"}

    def _drop_for(self, message: str, sent: dict) -> bool:
        """Drop the optional parameter a 400 answer complains about. -> whether a retry can differ."""
        m = message.lower()
        had = {"effort": "reasoning_effort" in sent or "output_config" in sent, "json_mode": "response_format" in sent,
               "max_tokens": "max_tokens" in sent, "token_limit": "max_completion_tokens" in sent}
        order = [("effort", ("reasoning_effort", "output_config", "effort")),
                 ("json_mode", ("response_format", "json_object", "json mode")),
                 ("max_tokens", ("max_completion_tokens", "max_tokens"))]
        with self._lock:
            for name, words in order:
                if any(w in m for w in words):
                    if name == "max_tokens" and not had["max_tokens"]:
                        name = "token_limit"
                    if not had[name]:
                        return False  # it was not in this request: the complaint is about something else
                    self.dropped.add(name)  # another call may already have dropped it: retry either way
                    return True
            for name in ("effort", "json_mode"):  # an unspecific 400: shed the extras one at a time
                if had[name]:
                    self.dropped.add(name)
                    return True
        return False

    def chat(self, system: str, user: str, effort: str = "low", max_tokens: int = 6000, retries: int = 4):
        """-> (text, {"input_tokens", "output_tokens"}).  Raises RuntimeError when the model cannot be reached."""
        last, attempt = None, 0
        while attempt < retries:
            body, headers = self._request(system, user, effort, max_tokens)
            req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=600) as r:
                    out = json.loads(r.read().decode())
                return self._text(out), self._usage(out)
            except urllib.error.HTTPError as e:
                msg = e.read()[:600].decode("utf-8", "replace")
                last = f"HTTP {e.code} from {self.url}: {msg[:300]}"
                if e.code in (400, 422) and self._drop_for(msg, body):
                    continue  # same attempt, without the parameter the server refused
                if e.code in (400, 401, 403, 404, 422):
                    raise RuntimeError(last) from None
                time.sleep(min(float(e.headers.get("retry-after") or 0) or 5 * 2 ** attempt, 60))
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
                last = f"{self.url}: {e}"
                time.sleep(5 * 2 ** attempt)
            attempt += 1
        raise RuntimeError(last or "no answer")

    def _text(self, out: dict) -> str:
        if self.api == "anthropic":
            return "".join(b.get("text", "") for b in out.get("content", []) if b.get("type") == "text")
        msg = (out.get("choices") or [{}])[0].get("message") or {}
        c = msg.get("content")
        if isinstance(c, list):  # content parts
            c = "".join(p.get("text", "") for p in c if isinstance(p, dict))
        return c or ""

    def _usage(self, out: dict) -> dict:
        u = out.get("usage") or {}
        return {"input_tokens": u.get("input_tokens", u.get("prompt_tokens", 0)) or 0,
                "output_tokens": u.get("output_tokens", u.get("completion_tokens", 0)) or 0}
