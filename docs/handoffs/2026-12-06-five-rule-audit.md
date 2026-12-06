# Handoff: five-rule audit remediation (issue #12)

Umbrella: gaia-research/gaia-skill-tree#2668. Audit issue: #12 (Refs only).

## Findings addressed
- **F1** (rule 1): force-push recovery failed open on every error. Now only an
  inaccessible fork (404/403/410 that is not a rate limit, or a deleted head
  repo) is non-fatal: it raises `ForcePushHistoryUnavailable`, `main()` warns on
  stderr and sets `force_push_history: "unavailable"` (JSON key, plus a warning
  block in the text report). Rate limits and any other error, and unexpected
  response shapes, raise `RuntimeError`; `main()` exits 2 with no stdout report,
  matching the `get_runs_for_sha` handling from #11. Successful lookups set
  `force_push_history: "available"`.
- **F2** (rule 5): added regression tests for `cluster_runs_by_round`
  (window split, configurable window, unsorted input, empty timestamp, empty
  list), `get_force_pushed_shas` (replaced SHA recovery, zero SHA, current SHA,
  other branch, duplicates, message fallback, error classification), the
  `replaced` branch of `calculate_churn` (100% avoidable) and clustered
  wall-clock, and the `main()` exit/flag behaviour. All mocked, no network.
- **F3** (rule 2): three small real-shaped fixtures (PR #10 commits, actions
  runs for run 42298186570, one PushEvent) captured from this public repo on
  2026-12-06; author/committer/actor personal data removed. Source noted in a
  comment in `test_ci_churn.py`.

## Implementation
`ci_churn.py`: `ForcePushHistoryUnavailable`, `_is_inaccessible_error`,
`get_force_pushed_shas` (blanket `except Exception` and `return []` paths
removed; body dedented, so use `git diff -w`), `main()` and `format_text`.
`test_ci_churn.py`: new test classes. No new files besides this handoff.
`install.sh` fetches individual files from raw, so `docs/` is not installed.

## Validation evidence
- `python -m unittest discover` (3.13): 29 tests OK (existing 11-test suite
  plus 18 new).
- Same suite with the pre-fix `ci_churn.py` restored: FAILED (failures=5,
  errors=6), i.e. the new tests fail without the fix.
- Mutation of the clustering window (`> window_s` to `> window_s * 100`): FAILED
  (failures=2); reverted, suite OK. Confirms F2 clustering tests bite.
- CLI with a fake `gh` on PATH: 404 on fork events -> stderr WARNING, text
  report shows `force_push_history: unavailable`; "API rate limit exceeded
  (HTTP 403)" -> exit 2, 0 bytes on stdout, ERROR on stderr.

## Real-usage exercise
Run through the real CLI with a stub `gh` executable (above). Running against
the live repo was not possible here: `gh auth status` returns non-zero in this
sandbox, so the tool's own auth preflight exits 1 before any API call (that is
existing, correct behaviour). The fixtures were captured with `gh api` itself.
Tested only on Python 3.13 locally; 3.8 is not installed (CI matrix covers it;
the change uses no new syntax).

## Not addressed
None; all three findings reproduced by reading the code and were fixed.

## Limitations
- Inaccessible-fork detection is string matching on `gh` stderr; an unfamiliar
  wording for a private fork would be treated as fatal (exit 2), which fails
  safe.
- A failed per-commit message lookup for a replaced SHA still degrades to a
  placeholder message (display only; the SHA and its CI runs are still counted).

## Owner decisions
- None blocking. Confirm that exit 2 for non-access force-push errors (instead
  of a degraded report) is the desired policy, as decided by the campaign lead.

Independent review: pending (separate reviewer, recorded by campaign lead).
