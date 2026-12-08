# Cross review of cdash-tracker v0.17.0

Independent, read-only review by Claude Fable 5.2 (a fresh agent that did not
write the code), 2026-12-08.  It read all of `src/cdash_tracker/`, ran the 70
tests, analysed the real E3SM report for 2026-12-07, spot-checked about 25
failures of every cause type, and compared log digests with raw logs in 8 real
build archives.  "Verified" means seen in data or code; "inferred" means
reasoned from code only.  The first two findings and the review-anchoring
figures were re-checked against the report afterwards and hold.

## Summary

1. CDash's day index carries old builds forward and the tracker treats them as
   today's: 12 of 77 matched builds have the same build id on both days, 8 of
   "today's" builds started more than 48 hours before the day ended (up to 33
   days), and the stale list is empty.  36 current failures come from them.
2. A test absent from a build's failed list counts as a pass.  One
   high-confidence "new" attribution (#9177) rests on a "last good" build with
   0 passes and 3 tests not run.
3. The contradiction rule misfires on bless-bounded DIFF ranges: 38 chrysalis
   failures say no change declares answer changes while #8814 (non-BFB, in
   range) is named for sibling builds.
4. 132 EAMxx standalone failures (about 30% of the current ones) have kind
   "unknown", no digest and approximate ranges, although their CDash output
   shows baseline differences.  One pm-cpu compiler out-of-memory incident is
   split over about 14 cause groups and four cause types.
5. The model review is useful and cheap but anchored: no "disagree" in 49
   groups although the model's cause differs from the tracker's in 14.

## 1. Correctness risks

1. **High. Carried-forward builds counted as current (verified).**
   `cdash.py` takes every build in `index.php?date=` and never compares its
   start with the testing day.  Timelines such as `PPPPPFFF` can be one build
   repeated three times.  Fix: a build that started outside the day's window is
   "." in the timeline, is listed as stale, and its failures are labelled
   "last reported N days ago".
2. **High. Absence equals pass (verified).**  `core.py` sets "P" for any test
   not in the failed or not-run sets.  Fix: "P" only when the build's pass
   count is positive and the build is complete; otherwise unknown.  Corollary
   (inferred): a build still submitting yields false "fixed" today and false
   "new" tomorrow.
3. **High. Contradiction applied to bless-bounded DIFF ranges (verified).**  A
   peer onset whose range ends at the bless commit is an earlier answer change
   that was already blessed; it must not count against a change in the
   post-bless range.  Fix: skip peers whose range ends at or before the
   failure's base, and never contradict for baseline DIFFs.
4. **High. Single-culprit naming for DIFFs decided by unrelated bonuses
   (verified).**  #9177 beats four other declared non-BFB changes only through
   generic "shared infrastructure" and "machine configuration" bonuses.  Fix:
   when two or more declared changes touch the differing component, return the
   set as "expected"; exclude generic bonuses from the margin test.
5. **Medium. Log-file evidence cannot match preprocessed sources (verified).**
   A traceback names `ocn_comp_mct.f90`; the pull requests edit
   `ocn_comp_mct.F`.  Fix: compare stems case-insensitively across
   `.F/.F90/.f90`, and weight candidates by the crashing component.
6. **Medium. Cause type depends on rule order.**  Compiler kills on pm-cpu land
   in resource, machine, preexisting and unknown.  A same-revision DIFF is
   called "machine" where "answers are not reproducible" is the honest label.
   Fix: let the digest classes `compiler-killed` and `process-killed` decide
   the type first.
7. **Medium. Machine and memory classes win before attribution.**  Four pm-cpu
   ELM BalanceCheck aborts are "machine" because the digest class is
   `mpi-network` (see 3.1).
8. **Medium. Duplicate builds across groups (verified).**  29 failures appear
   twice because two pm-cpu builds are listed under two groups on the same day;
   the copy is "no reference" despite a full history.  Fix: one build per
   identity per day.
9. **Medium. Namelist attribution is label-only and inconsistent.**  The same
   variable is blamed on different pull requests for different builds.  Fix:
   attribute per (file, variable) across builds, and require a diff mention or
   an edit of a namelist definition file.
10. **Medium. Release gate.**  "Tested" needs only a build that started and
    contains the change, not one that completed or passed.  Inferred:
    `is_ancestor` is unknown for a tip older than the shallow-clone cutoff,
    giving a false "early"; use the merge commit on the integration branch.
    Three of the six "early" rows are ghci or mappy machine files, so the
    fast-track list is probably too narrow.
11. **Low. Bless status.**  "Overdue" at two days ignores weekends.
    "Reverted" is given to every unexplained resolved DIFF when any change
    title starts with "Revert".
12. **Low. The 9-hour margin** is conservative for all US time zones and only
    widens the range.  Sound.
13. **Low.** A group's explanation and ids come from its first member.

## 2. Failure tracking gaps

1. **High. EAMxx standalone (ctest) builds**: 132 failures with no kind, no
   digest and no revision, although `baseline.parse` already finds the
   differing fields.
2. **High. One incident, many rows**: no roll-up by (site, error signature).
3. **Medium. Tests not run** (118, 63 of them new on one build) are counted
   but never explained or tied to the build failure that caused them.
4. **Medium. Sticky DIFFs hide later answer changes**: the day-to-day change in
   the differing fields is available and unused.
5. **Medium. Time limits**: test durations and model throughput are not used to
   tell a slow machine from a slow change.
6. **Medium.** Performance checks, weekly tests and long-lived failures have no
   age beyond the 8-day window and no owner.
7. **Unused data**: CDash build-error counts; in the archives
   `run_environment.txt`, `memory.*.log`, `preview_run.log`, `*.cprnc.out`, and
   multi-instance logs (`cpl_0001.log.*`).

## 3. Digest quality

1. **High. Follow-on MPI errors decide the class.**  Rank 732 prints `ENDRUN`
   at e3sm.log:16876; `PTLTE_NOT_FOUND` from other ranks starts at 16908; the
   class becomes `mpi-network`.  Fix: classify from the earliest primary error.
2. **Medium. Context before the abort is lost** (column index, step, error
   values).  Keep the same rank's last few warning or error lines before
   ENDRUN.
3. **Medium. Killed linker or compiler classed as compile-error**:
   `collect2: fatal error: ld terminated with signal 9 [Killed]` and
   `ifx: error #10106 ... terminated by kill signal`.
4. **Medium. `time-limit` outranks everything**, including a segfault on 1021
   ranks beside the cancel line.  Order by log position and report both.
5. **Low.** `NaN` keeps benign lines as errors.
6. **Low.** Interleaved `make -j` output is kept garbled; external headers
   appear among the sources.

## 4. The model review

1. **High. Anchoring.**  The tracker's verdict precedes the evidence and
   `verdict` is the first field of the answer.  Fix: evidence first, ask for
   cause and culprit, and compute agreement in code.
2. **Medium.** The culprit is not checked against the range or candidates.
3. **Medium.** The cache key omits the timeline, group size, range and the
   prompt text; expire "uncertain" answers after a few days.
4. **Medium.** Evidence gaps: members picked by site order, no peer data, other
   range changes shown without labels.
5. **Low. Cost**: about 14.5k input tokens per fresh review; skip groups where
   rules and model always agree, batch, cap diffs to files named in digests.
6. **Feedback**: record tracker and model cause in the digest files, publish a
   weekly confusion matrix, turn each stable disagreement into a rule test.
7. **Low.** Pull-request text and logs are untrusted prompt input; page output
   is escaped (spot-checked).

## 5. Robustness and operations

1. **Medium (inferred).** A failed day query on a history day reads as
   all-pass and is cached permanently.
2. **Medium.** A CDash outage fails the run and the site silently keeps the old
   page.
3. **Medium.** Reviews and digests live only in the Actions cache; URL caches
   are never pruned.  Store reviews and digests on the data branch.
4. **Low.** Cache writes are not atomic.
5. **Low.** The data-branch push has no pull or retry.
6. **Low.** Model error strings, with the endpoint address, are published.
7. Time-window range ids embed relative dates, so re-runs differ.

## 6. Code quality

1. `run()` is about 600 lines of closures over shared state; split it into
   stages passing a small state object.
2. Make the cause rules an ordered list of small functions, so rule order is
   data that tests can assert.
3. Move the page script out of `template.html` into a file inlined at render
   time, and add one headless smoke test.
4. Missing tests: carried-forward builds; an absent test in a zero-pass build;
   contradiction with a bless-bounded range; several declared non-BFB changes;
   class precedence; `.F` versus `.f90`; a failed history-day query; review
   cache invalidation; a golden test replaying a trimmed real report.

## 7. Opportunities, ranked

| # | Improvement | Benefit | Size |
|---|---|---|---|
| 1 | Build freshness and completeness model | Removes false new / fixed / persisting; a real stale list | S |
| 2 | Incident roll-up by (site, signature) | One row for "pm-cpu build out of memory" instead of 14 | S |
| 3 | A failure as an entity over time (opened, acknowledged, blessed, fixed, regressed) | Age beyond 8 days, time to fix, regressions, stable links | M |
| 4 | Set-valued DIFF attribution with field fingerprints | Honest "bless needed for these changes"; sees a second answer change | M |
| 5 | EAMxx standalone support | Explains 30% of failures | M |
| 6 | Ownership and notification | Every incident has a named person to act | M |
| 7 | Flakiness statistics per test and machine over 30-90 days | Separates intermittent from new | S |
| 8 | Bisection helper | Ready commands for range midpoints or reverts | S |
| 9 | Per-change pages, optional pull-request comment | Authors see every failure tied to their change | M |
| 10 | Rule evaluation harness from digests, reviews and outcomes | Measured accuracy per rule; safe rule changes | M-L |
