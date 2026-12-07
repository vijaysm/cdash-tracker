import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
os.environ.setdefault("GITHUB_TOKEN", "test-token")


@pytest.fixture(scope="session")
def mock_url():
    import mock_server

    srv, url = mock_server.start()
    yield url
    srv.shutdown()


@pytest.fixture
def run_cli(mock_url, tmp_path):
    from cdash_tracker.cli import build_parser, load_profile
    from cdash_tracker.core import run

    def _run(*extra, profile="e3sm", clone=False):
        argv = ["--profile", profile, "--date", "2026-12-03", "--ref", "2026-12-02", "--cdash-url", mock_url,
                "--no-cache", "--out", str(tmp_path / "out"), "--cache-dir", str(tmp_path / "cache"),
                *([] if clone else ["--no-clone"]), *extra]
        args = build_parser().parse_args(argv)
        prof = load_profile(args)
        prof.github_api = mock_url
        return run(prof, args), args, prof

    return _run
