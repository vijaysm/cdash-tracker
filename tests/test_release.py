"""The next -> master view: where each change merged to next stands, and whether the gate was respected."""
import mock_server


def _landing(branch, pr, when):
    c = mock_server.commit("f" * 39 + str(pr % 10), f"Merge branch '{branch}' (PR #{pr})", "integrator1")
    c["commit"]["committer"]["date"] = when
    return c


def test_release_view(run_cli, monkeypatch):
    import cdash_tracker.core as core
    A, B, D = mock_server.A, mock_server.B, mock_server.D_
    on_next = {c["sha"] for c in mock_server.COMMITS}
    master = [_landing("bob/atm/sl-transport", 7002, "2026-12-02T20:30:00Z"),      # same evening: before any test
              _landing("erin/eamxx/shoc-refactor", 7005, "2026-12-02T21:00:00Z")]  # EAMxx only: allowed

    class FakeGit:
        def __init__(self, *a, **k):
            self.ok = True

        def fetch(self, branches, since):
            return True

        def has(self, sha):
            return True

        def head(self, branch):
            return "m" * 40

        def first_parent(self, branch, since):
            return mock_server.COMMITS if branch == "next" else master

        def is_ancestor(self, a, b):
            if a in on_next:
                return b == B  # the builds of 2026-12-03 contain every merge of the window
            order = [D, A, B]
            return a in order and b in order and order.index(a) <= order.index(b)

        def commits_between(self, base, head):
            return mock_server.COMMITS

    monkeypatch.setattr(core, "LocalGit", FakeGit)
    res, _, _ = run_cli(clone=True)
    rel = res["release"]
    assert (rel["from"], rel["to"], rel["required_sites"]) == ("next", "master", ["chrysalis", "pm-cpu"])
    rows = {r["id"]: r for r in rel["rows"]}
    assert "#7004" in rows and len(rows) == 6  # five pull requests and one unnumbered merge
    # reached master the same evening although it edits HOMME and EAM: before overnight testing
    assert rows["#7002"]["state"] == "early" and rows["#7002"]["on_dst"]
    assert "before next testing on chrysalis, pm-cpu" in rows["#7002"]["gate"] and rows["#7002"]["n_outside"] == 2
    # EAMxx only: the same day is allowed
    assert rows["#7005"]["state"] == "landed" and rows["#7005"]["gate"].startswith("fast-track")
    # still on next: tested on chrysalis (build 301), no next build on pm-cpu in the window
    assert rows["#7001"]["state"] == "waiting" and rows["#7001"]["tested_on"] == ["chrysalis"]
    assert rows["#7001"]["gate"] == "waiting for next testing on pm-cpu"
    assert rows["#7001"]["impact"] == ["non-BFB"] and rows["#7001"]["named"] >= 1
    assert rel["counts"]["early"] == 1 and rel["counts"]["landed"] == 1


def test_release_view_needs_a_commit_graph(run_cli):
    res, _, _ = run_cli()  # --no-clone
    assert res["release"] is None
