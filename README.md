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
    cdash-tracker --site chrysalis --build integration --print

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

1. **Diff.** Builds are matched across `--date` and `--ref` by build group,
   site and build name, and each failed test is classed as new, still failing,
   fixed, or "no reference build".
2. **History.** For every failing test, `--lookback` days (default 7) of CDash
   give a timeline (F failed, P passed, N not run, . no report). The start of
   today's failing streak is the *onset*; the last report before it that passed
   is the *last good build*. History follows the build by site and build name,
   even when CDash files it under a different group.
3. **Onset range.** The changes merged between the source revisions of the last
   good build and the onset build. Revisions come from the build's update step,
   or from a note such as CIME's "Commit <sha>"; a build without one borrows its
   sibling's (same site and name, same day). Commits are read from a local
   commit-only clone, and merges whose branch tip was already in the last good
   build are dropped (merging one integration branch into another re-lists old
   pull requests). Without a revision the range is a time window, marked
   approximate.
4. **Read the logs.** For up to `--max-logs` failures the test output on CDash is
   searched, within the failed phase only, for a time limit, a node or file
   system error, out of memory, a missing input file, a compile or link error,
   a runtime abort or a baseline difference. The path of the machine-side log is
   kept, since CDash often holds only a pointer to it.
   **Log digests.** CDash's test output often holds only a pointer to the
   real log, so for failing builds the tracker also reads the log archive that
   E3SM uploads with each build (`<build>_logs.tar.gz`, found through CDash's
   GraphQL `files` field; a profile sets the name pattern). The archive is
   streamed once and never stored; only the failed tests' members are read,
   and CIME's gzipped logs (steps that succeeded) are skipped. For each failed
   test a digest of a few KB is kept:
   - builds: the first failed targets from ninja's `FAILED:` blocks or make's
     `*** [target]` lines with the compiler's own messages, so the error is
     found however `make -j` interleaves the output;
   - runs: the first real error of each failing log, before the storm of
     `MPI_Abort` and `SIGTERM` lines from other ranks (folded into counts),
     with the first traceback;
   - baseline comparisons: which models' history files did not match;
   - a class (compile error, link error, compiler killed, time limit, missing
     input, segfault, floating point, model abort, baseline diff, ...), the
     source files named, and missing input files.
   Digests are cached by the archive's checksum. `--digest-builds` and
   `--digest-mb` bound the downloads per run; `--no-digest` turns this off.
   Each run also writes `digests-DATE.jsonl` (digest, inferred cause and
   attribution per failure), a growing corpus for evaluation and training.

5. **Evidence for and against each change in the onset range.**

   | Evidence | Meaning |
   |---|---|
   | component | edits code of a component the test exercises |
   | machine | edits machine files naming the failing machine (CIME machine files; a component's own machine files only for tests of that component) |
   | log | the failing output or log digest names a file the change edits, or the baseline mismatch is in a component the change edits |
   | patch | the diff mentions this test's grid, compset or testmods |
   | input-file | the diff refers to the input file the test reports missing |
   | cross-build | the same test started failing on another build just after this change reached it too |
   | declared | labels or merge tags announce this kind of failure (non-BFB against a DIFF, NML against a namelist diff) |
   | against: contradicted | the same test started failing on another build whose onset range does not contain the change |
   | against: exonerated | the same test passes on another machine whose code contains the change (crashes only) |
   | against: label scope, compiler | labels concern other components only; machine edits are for another compiler |

6. **Naming rule.** One change is named only if its score reaches the
   threshold, no other change is within 1.5 points, it has direct evidence,
   nothing contradicts it, its range is exact, and (for crashes and build
   failures, where touching a component is weak) at least one corroborating
   kind of evidence. Otherwise the close candidates are listed and nobody is
   named. A change whose own labels conflict with the failure is named with
   medium confidence at most.
7. **Cause.** Every current failure gets one cause, and failures with the same
   cause are grouped with the reason and a next step:

   | Cause | Evidence |
   |---|---|
   | Code change | one change named |
   | Expected change | the named change (or every candidate) declares this failure |
   | Probably a code change | candidates, none singled out |
   | Machine or environment | a system error in the output; same source revision in the last good and first failing build; most of one build starting to fail at once on one site only |
   | Missing input data | the output names a missing file (and the change that introduced the reference, if any) |
   | Build ran out of memory | the compiler was killed while compiling (named files listed; a change that edits them is a candidate) |
   | Intermittent | the same kind of failure came and went earlier in the window, lasting at most two reports, and no change is named |
   | Started before the window | failing on every report in the window |
   | No earlier build | the build has no other report in the window |
   | Unexplained | none of the above |

The causes are inferences from this evidence, not proofs. The report is a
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
| `[[component_sets]]` | named groups of components offered together in the report's component filter |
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
GitHub Pages: `index.html` is the latest report, `archive.html` lists all
of them, `summary.html` consolidates the causes of the last 7 reports, and
`patterns.html` groups the log digests of the last 14 days into recurring error
patterns (also as `patterns.json`).  A pattern is the first real error of a
digest with paths, addresses, ranks, job ids and times removed, plus the top
stack frame that is not abort machinery, so one error on several machines,
compilers or days is one row, with the causes and changes it was attributed to.
`history.html` is the record of every failure across reports (see "Failure
history").
Every page links each test name to its CDash page (opening in a new tab).

The daily report hides, by default, the failures of builds that did not run on
the testing day (CDash carries their last submission forward); a tick box shows
them again, and the headline and the Markdown summary count them apart.  Cause
groups that started before the history window are folded into one row.  The
filters (text, machine, build group, failure kind, component, and the tick box)
apply to every tab and its counts, and are kept in the page address, so a
filtered view can be shared as a link.  The component menu also offers the
profile's `[[component_sets]]` (E3SM: `v4` = EAMxx and Omega).  The *By change*
tab lists every change in today's onset ranges, newest merge first, with the
failing tests it was named for or is a candidate in.

Each page also has a **Re-run analysis** button (when the tracker is run with
`--rerun-url`, as both workflows do).  It opens the daily workflow's "Run
workflow" form on GitHub, so anyone with write access to the repository can
refresh the analysis when new build results arrive; tick "Recompute from
scratch" there to ignore every cache.  Next to the button the page shows how old
its data is and, from GitHub's public API, whether a run is queued or running,
and offers a reload once a newer analysis has been published.  The pages do not
start runs themselves: that would need a GitHub token stored in the browser.

### Rules tightened from Claude's reviews

* Many tests of one build starting to fail on the same day means the machine,
  unless they are baseline differences: then it is an answer-changing merge
  (an *expected* change when the range has changes declared non-BFB for them,
  otherwise a *suspected* one, with a note to check for unannounced answer
  changes or regenerated baselines).
* A build that cannot find a header, Fortran module, library or CMake package
  has a missing build dependency, never missing input data; with no candidate
  change in the range it is the machine's environment.
* *Intermittent* needs a short current failure (two reports at most) after an
  earlier recovery, and never applies to build failures or baseline diffs.  A
  long failure with a single pass, failing from the start of the window, started
  before the window.
* A test failing on other sites before the window is a known failure here only
  when nothing in this site's own onset range is a candidate; otherwise it is
  attributed normally and the older failures are mentioned.

## Baselines, namelists and blessing

CIME prints in every test's CDash output when its baselines were last
regenerated (`Most recent bless: sha:... date:...`), which namelist files and
variables differ from the baseline, and cprnc's per-field results.  The tracker
reads these (`baseline.py`) and uses them four ways:

* **Bless-bounded ranges.**  Baselines regenerated at commit S already contain
  everything up to S.  When a DIFF is seen by a build that started after the
  bless, the range of changes that can explain it starts at S, not at the last
  passing build; earlier changes are no longer suspects.
* **Bless status** of every current DIFF: blessed since the last run (it should
  pass next time), still differing after a bless, not blessed yet, or overdue
  (two days or more).  No ticket system is needed for this.
* **Namelist changes.**  A test whose namelists differ still passes on CDash
  ("NLFAIL"), so it is not among the failures.  The *Namelist changes* tab lists
  them per build and namelist file, with the variables, since when, and the
  changes in the onset range whose diff mentions a variable or that declare a
  namelist change.
* **What differs.**  The number of differing fields and the largest normalized
  RMS, or that only the list of output fields changed, are shown on the failure
  and given to the model review.

## Release view

With a `[release]` table in the profile (E3SM: `next` to `master`), the report
has a tab listing every change merged into the integration branch in the last
week: when it went in, whether and when it reached the release branch, the
impact its merge message states, and the gate.  Changes outside the fast-track
paths must be tested on the integration branch on each required site first;
"tested" means a build there whose revision contains the change and that
started before the change reached the release branch.  Each row also shows the
failures the tracker named the change for.

## Dashboard health

The Summary tab opens with the state of the dashboard itself: (test, build)
pairs persisting / new / resolved by BUILD, FAIL and DIFF; the bless status of
today's DIFFs; how DIFFs that are gone went away (blessed, reverted, or
neither); new DIFFs with no merged change; builds that stopped reporting; tests
not completed; coverage against the profile's target.  Every failure carries its
streak of consecutive failing reports and how often it failed in the last seven.

## Which builds count for a day

CDash's "Latest" build groups carry every build's last submission forward, so a
day's index lists builds that did not run that day (on E3SM, up to a month old).
The tracker compares each build's start time with the testing day's window
(from the index): a build that ran today is *fresh*; any other is shown as the
last known state, marked "build last ran <day>", and never produces a "new" or
"fixed" verdict or an entry in the history.  A build that reported fewer than
half its usual number of tests, or whose failed-test list could not be read, is
*partial*: a test absent from it is unknown, not a pass.  One build is kept per
site and build name when CDash lists it under two groups.

## Incidents

A cause group answers "why and who"; the *Incidents* tab answers "what is broken
where": one row per machine and error, however many builds, tests and cause
groups it touches.  The error is the normalized signature of the log digest.  A
compiler killed for lack of memory is one incident whichever library it was
building; one full disk is one incident for every input file that could not be
fetched; baseline differences that started on one day on one machine are one
incident.

In a run log, the first error decides the class.  MPI network errors on other
ranks after an abort, a time limit after a crash, and a launcher killing the
remaining ranks are noted as what followed, not as the failure.

## Failure history

`reports/ledger.json` (on the `data` branch) keeps one record per failing test
on one build across all reports: opened, last seen, closed and how (baselines
blessed, change reverted, passes again, build stopped running), and each earlier
episode.  `history.html` shows open failures per day, their ages, time to close
by kind, failures that came back within a week of closing, and intermittent
tests (three or more episodes in 30 days).  In the daily report a failure older
than the 8-day window shows its real age, and "came back" and "intermittent"
chips come from the record.

The ledger is a pure function of the reports, applied in date order.
Re-running the latest day starts from the state before it; a report for an older
day does not change it; `--rebuild-ledger` replays every report in `--out`.

For a test that already differs from its baseline, the ledger also keeps how it
differs (fields differing, largest normalized RMS).  When that changes against
the same baselines, the report says the answers changed again and lists the
changes merged since the reference build: a second change hidden behind the
first.

## Several answer-changing changes at once

Answers that differ after several changes declared answer-changing cannot be
divided between them from one comparison.  The declared changes in the onset
range that edit the differing component are therefore named *together*, not
ranked into one culprit.  A single declared change is named even when
undeclared changes score as high, at lower confidence.  A baseline difference
on one build is never argued against by another build's history, because each
build has its own baselines and bless time.

## Standalone (ctest) suites

Tests run directly by ctest (EAMxx's `scream_unit_tests_*` builds on E3SM) say
only "Failed" on CDash, and CDash records no revision for those builds.
`ctest.py` reads the test's output instead:

* a file comparison (cprnc): the fields that differ, and from cprnc's attribute
  lines the revision that was tested and the revision and date of the baseline
  file, so the range of changes starts at the baseline commit;
* a unit-test report (Catch2, GoogleTest): the failing assertion with file and
  line, the exception message, a missing baseline, and the directory of the
  code under test (a change that edits it is evidence);
* a crash: uncaught exception, fatal signal.

Two profile keys under `[project]` cover revisions: `shared_checkout_pattern`
(builds of a site whose names share its first group are configurations of one
checkout and ran the same revision) and `ci_build_pattern` (builds that check
out the branch head when they start; with no revision anywhere, it is read
from the commit graph at the build's start time, and the failure says so).  A
test with no baseline yet is its own cause: "generate baselines", with the
change that added the test.

## Scoped profiles

A profile can extend another and state only what differs:

    extends = "e3sm"
    [scope]
    title = "EAMxx"
    rules = [{ group = '^E3SM_EAMXX$' }, { group = '^E3SM_MustPass', test = '(?i)eamxx' }]
    [coverage]
    target = 90

`cdash-tracker --profile e3sm-eamxx` reports only those builds and tests;
`--test REGEX` narrows any run by test name.

## Model review (optional)

With a model configured, each run asks it for a second opinion on every cause
group, largest and newest first (up to `--review-max`, default 80).  The model
is shown what the tracker saw: up to three representative failures with their
log digests, pass/fail timelines, onset ranges and baseline facts, the
tracker's cause and responsible change with its evidence for and against, the
candidate changes with their descriptions and the parts of their diffs most
related to the failure, and the other changes in the range.  It answers agree /
partly / disagree / unsure, with the cause and change it thinks are
responsible, its reasoning, a fix and what to check.  The answer appears beside
the tracker's verdict (Causes and Summary tabs, the 7-day summary and the
Markdown report); it never replaces it.

Any model can do the review (`llm.py`):

| Setting | Meaning |
|---|---|
| `LLM_KEY` | the key (`ANTHROPIC_API_KEY` also works; a local server may need none) |
| `LLM_ENDPOINT` | the server: unset for Anthropic, else the base URL (`https://host/v1`) or full `.../chat/completions` URL of any OpenAI-compatible API (OpenAI, vLLM, Ollama, LiteLLM, lab gateways) |
| `LLM_MODEL` | model name on that server (default `claude-sonnet-5-5` on Anthropic) |
| `LLM_API` | `anthropic` or `openai`, only to override what the endpoint implies |
| `LLM_AUTH_HEADER` | header carrying the key when it is not `Authorization: Bearer` (e.g. `api-key`) |

In GitHub Actions set `LLM_KEY` (or `ANTHROPIC_API_KEY`) as a repository secret
and `LLM_ENDPOINT`, `LLM_MODEL` as repository variables.  Servers differ in the
optional parameters they accept (reasoning effort, JSON mode, the name of the
token limit): one that a server rejects is dropped and the call repeated.

Effort is `low` for plain cases (a declared or direct single suspect, missing
input, a killed compiler, a time limit) and `medium` when there is something to
weigh (several candidates, crashes, counter-evidence, no suspect).  Answers are
cached by the model and the case's tests, error signatures and candidate
commits, so a failure that persists for days is reviewed once; "Recompute from
scratch" reviews again.  With nothing configured the step is skipped
(`--review on|off|auto`).

## Running from cron anywhere

GitHub Actions is one way to run it.  On any machine with Python 3.11 and git:

    pip install git+https://github.com/vijaysm/cdash-tracker
    cp tools/run-cron.sh ~/bin/ && $EDITOR ~/.cdash-tracker.env    # GITHUB_TOKEN, LLM_*, SITE
    crontab -e      # 15 10 * * *  ~/bin/run-cron.sh >> ~/cdash-tracker.log 2>&1

`tools/run-cron.sh` writes the reports and the site (`index.html`,
`summary.html`, `patterns.html`, `archive.html`) to `$SITE`, for example a
`public_html` folder served by the machine's web server.  The cache
(`~/.cache/cdash-tracker`: CDash answers of past days, log digests, the commit
graph, model reviews) makes later runs short.

The digest also adopts the triage rules of E3SM-Project/automation's EAMxx
report: the message the aborting rank printed just before `MPI_Abort`, floods
of one repeated warning, how far the atmosphere got, jobs killed after the model
had finished, what a failed `COMPARE_*` phase means for each test type (ERS:
the restart does not match; PEM: results change with the task count; ...) with
the number of differing fields, and disk-full, file-system, module and MPI
network errors as machine problems.

Besides build and run logs, the digest reads what CIME reports only in
`TestStatus.log`: the exception at the end of a Python traceback (with the frame
that raised it), ensemble statistical tests (RCS/MVK/PGN-style
Kolmogorov-Smirnov summaries), memory-leak checks and testmods that cannot be
found.  A run where every rank that printed anything was killed by SIGTERM is
reported as a silent failure: which ranks stopped without a message and where
the killed ranks were waiting.  Cached digests are keyed by `DIGEST_VERSION`
in `digest.py`; bump it when the digest format changes.  The Markdown summary also appears on the workflow run page.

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
