# cdash-tracker

Compare the failed tests on one [CDash](https://www.cdash.org) testing day with
another day, find the code that was merged in between, and rank the changes
most likely to have caused each new failure.

For every newly failing test the report names the suspect pull requests with
their author and branch, says why each one is a suspect, and suggests a next
step.  It writes an interactive HTML page, a Markdown summary and JSON.

Status: the logic is covered by tests that run against a synthetic CDash and
GitHub server.  It has not yet been run against a live CDash server; see
"First run" below.

## Quick start

Python 3.11 or newer, no dependencies.

    pip install -e .
    export GITHUB_TOKEN=...          # or be logged in with `gh auth login`

Give it the dashboard address and the source repository address:

    cdash-tracker "https://my.cdash.org/index.php?project=E3SM" https://github.com/E3SM-Project/E3SM
    cdash-tracker "https://open.cdash.org/index.php?project=MyProject" git@github.com:owner/name.git

The project name comes from the dashboard address.  If a built-in profile was
written for that repository (currently E3SM) it is used; otherwise the generic
profile is, with the default branch read from GitHub.  With no addresses the
tool tracks E3SM.

    cdash-tracker                                   # E3SM, today vs yesterday
    cdash-tracker --date 2026-12-03 --ref 2026-11-26
    cdash-tracker --site chrysalis --group Baselines --print

Reports land in `cdash-tracker-out/`.

## First run

CDash's JSON differs a little between server versions.  Before trusting a
report from a new server, check what it returns:

    cdash-tracker --probe --date yesterday

This prints the structure of the build list, of a failed-test list and of the
update (revision) record, plus how many builds and failed tests were parsed.
If "parsed failed tests" disagrees with what CDash reports, the field names in
`src/cdash_tracker/cdash.py` need adjusting.

## How it works

1. **Diff.** Builds are matched across the two days by build group, site and
   build name.  Each failed test is classed as new, still failing, fixed, or
   "no reference build".
2. **Read the logs.** For up to `--max-logs` failing tests, the test output
   stored on CDash is scanned for the most telling error line: a batch time
   limit, a node or file system error, out of memory, a missing file, a
   compile or link error, a runtime abort, a baseline difference.
3. **Range.** For each build with new failures, the commit range is the source
   revision CDash recorded on the reference day up to today's.  If CDash has no
   revision, the range falls back to every commit on the branch between the two
   dates, with the branch guessed from the build name.
4. **Changes.** Merge commits in the range are reduced to pull requests, using
   the merge-message conventions in the profile.  Title, author, labels and
   changed files come from the GitHub API.
5. **Rank.** Each change is scored against each new failure:
   - changed paths in a component the test exercises
   - edits to machine files for the failing machine or compiler
   - shared infrastructure (build system, coupler, externals)
   - labels and merge-message tags, e.g. a non-BFB change against a baseline DIFF
   - overlap between the test name and the changed paths
6. **Cause.** Every failure that is current today gets one most-likely cause,
   and failures with the same cause are grouped:

   | Cause | Evidence |
   |---|---|
   | Code change | a merged change touches what the test exercises; stronger if the test newly fails on several sites |
   | Expected change | the top suspect declares the failure (non-BFB tag against a DIFF, NML tag against a namelist diff) |
   | Machine or environment | a system error in the output; the same source revision on both days; most of one build failing together on one site only |
   | Missing input data | the output names a missing file |
   | Intermittent | the test was fixed within the last 14 days and fails again with no matching change (needs `--state`) |
   | Failing before the window | still failing; with `--state`, the day it started and the suspects from that day |
   | No reference build | the build did not report on the reference day |
   | Unexplained | none of the above |

   Each group carries the reason and a suggested next step.
7. **History.** With `--state`, each failure carries the day it started and the
   suspects found on that day, so a test that has failed for a week still
   points at the change that probably broke it.

The causes are inferences from this evidence, not proofs.  The report is a
triage aid: confirm before blaming a person or a machine.

## Profiles

Everything project-specific is in a TOML profile:

| Table | Purpose |
|---|---|
| `[project]` | CDash server and project, GitHub repository, default branch |
| `[[branch_rules]]` | build name -> branch under test |
| `[merge]` | how merge commits name their pull request; integration branches |
| `[test_name]` | regex with named groups that splits a test name into fields |
| `[[test_rules]]` | field + regex -> components the test exercises |
| `[[path_rules]]` | changed path -> component, shared code, machine file, or ignore |
| `[[failure_kinds]]` | CDash details text -> failure kind (diff, build, run, ...) |
| `[[label_rules]]` | labels or tags that raise or lower a score for a failure kind |
| `[[error_patterns]]` | regexes that classify a line of test output (timeout, machine, input, build, ...) |
| `[hints]` | suggested next step per failure kind and per cause |
| `[scoring]` | weights and the high/medium thresholds |

Built in: `e3sm` (CIME test names, E3SM components, `next`/`master`
integration) and `generic` (treats directories as components and matches them
against words in test names).
To add a project, copy `src/cdash_tracker/profiles/e3sm.toml`, edit it, and
pass its path to `--profile`.

## Daily report with GitHub Actions

`.github/workflows/daily.yml` runs the tracker every day, stores each report
and the failure history on a `data` branch, and publishes that branch with
GitHub Pages: `index.html` is the latest report and `archive.html` lists all
of them.  The Markdown summary also appears on the workflow run page.

Setup:

1. Settings > Pages > Source: "GitHub Actions".
2. Actions > "Daily CDash report" > Run workflow with "probe" ticked, and read
   the log.
3. Run it again without "probe".  After that it runs on the schedule in the
   workflow file; move the cron time to after your nightly tests have reported.

To track a different project, set the repository variables `CDASH_ADDRESS`
and `SOURCE_REPO` (and optionally `PROFILE`); no code change is needed.

The workflow's own `GITHUB_TOKEN` is enough to read a public repository.  For a
private one, add a token with read access as a secret and export it as
`GITHUB_TOKEN`.

## Development

    pip install -e ".[test]"
    pytest

`tests/mock_server.py` serves an invented CDash project and commit range; the
end-to-end tests run the whole pipeline against it.

## Limits

- GitHub only.  GitLab or a local clone would need another change source.
- A change is only a suspect if it merged inside the build's commit range, so
  failures caused by machine or environment changes show "no code suspect".
- Causes are limited to what CDash and the repository show.  A failure caused
  by something neither records (a silent library update, bad input data that
  still reads) lands in "Unexplained" or is misattributed to a nearby change.
- Reading test output depends on the server exposing it through
  `api/v1/testDetails.php`; `--probe` reports whether it does.
