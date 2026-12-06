"""Small JSON-over-HTTP client with retries and an optional disk cache."""
from __future__ import annotations

import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__

UA = f"cdash-tracker/{__version__}"


class Http:
    def __init__(self, cache_dir: Path | None = None, verbose: bool = False):
        self.cache_dir = cache_dir
        self.verbose = verbose
        self.calls = 0
        if cache_dir:
            cache_dir.mkdir(parents=True, exist_ok=True)

    def _cache_path(self, url: str) -> Path:
        return self.cache_dir / (hashlib.sha1(url.encode()).hexdigest() + ".json")

    def post_json(self, url, payload, headers=None, retries=2):
        last = None
        for attempt in range(retries):
            try:
                req = urllib.request.Request(
                    url, data=json.dumps(payload).encode(), method="POST",
                    headers={"User-Agent": UA, "Accept": "application/json", "Content-Type": "application/json",
                             **(headers or {})},
                )
                self.calls += 1
                if self.verbose:
                    print(f"  POST {url} {payload.get('query', '')[:70]}", file=sys.stderr)
                with urllib.request.urlopen(req, timeout=90) as r:
                    return json.loads(r.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                last = e
                if e.code in (400, 401, 403, 404, 405):
                    raise
                time.sleep(1.5 * (attempt + 1))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                last = e
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"POST {url} failed: {last}")

    def get_json(self, url, headers=None, cache=False, retries=3):
        if cache and self.cache_dir:
            p = self._cache_path(url)
            if p.exists():
                return json.loads(p.read_text())
        last = None
        for attempt in range(retries):
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": UA, "Accept": "application/json", **(headers or {})}
                )
                self.calls += 1
                if self.verbose:
                    print(f"  GET {url}", file=sys.stderr)
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = json.loads(r.read().decode("utf-8", "replace"))
                if cache and self.cache_dir:
                    self._cache_path(url).write_text(json.dumps(data))
                return data
            except urllib.error.HTTPError as e:
                last = e
                if e.code in (403, 429) and e.headers.get("X-RateLimit-Remaining") == "0":
                    raise RuntimeError(
                        "GitHub API rate limit reached. Set GITHUB_TOKEN (or run `gh auth login`) and retry."
                    ) from e
                if e.code in (401, 404, 422):
                    raise
                time.sleep(1.5 * (attempt + 1))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                last = e
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"GET {url} failed: {last}")
