Codex review: Changes requested.

# Review: PR #574 — DMPAFT gap catchup

Date: 2026-12-25
Reviewed: backend catchup, logger watchdog, and regression tests at b968c8720e40e0e8bd19bb27a609dbf2bbe7ed60 (verified using gh)
Round: 1
Label applied: changes-requested

## What Is Correct

The reverse gap scan selects the latest internal or trailing gap exceeding five minutes among the loaded timestamps. UTC-naive comparisons match database storage. bisect_right at the lower boundary and strict comparison at the upper boundary correctly allow archive neighbours exactly 60 seconds apart. The watchdog allowance is bounded and disappears when the task finishes.

Both timestamp queries can use idx_sensor_timestamp. At the documented approximately ten-second live cadence, 36 hours is about 12,960 timestamps; loading just that indexed column is reasonable. No demonstrated performance blocker.

Verification: 56 focused tests passed; full backend suite 1617 passed with seven deprecation warnings; py_compile passed on all five changed Python files. Additional isolated reproductions used a temporary test database.

## Blockers

1. **[P1] Empty-database retries rearm the #505 loop** — `backend/logger_main.py:833` and `backend/app/services/dmpaft_catchup.py:163`. With no readings, the floor is now minus three days, including microseconds. Two consecutive real calls returned different floors against the same empty database. A transfer that exceeds 180 seconds and is interrupted before insertion therefore gets another attempt on every reconnect, with the same serial starvation the old process gate prevented. The allowance postpones that loop; it does not prevent it. Keep a stable empty-database attempt identity or retain a process-level fallback until a real reading exists. Test failed reconnects using the real floor function and an empty database; the mocked constant floors currently conceal this case.

2. **[P2] Historical floors use today's offset across DST** — `backend/app/services/dmpaft_catchup.py:179`. The new historical-gap selection passes the floor through `_local_tzinfo()`, which returns a fixed current offset. Reproduction with system TZ America/New_York, now 2026-11-01 12:00 UTC, and a hole starting 2026-10-31 12:00 UTC returns 07:00 local instead of 08:00. Across spring-forward the error goes the other direction and requests an hour too late, omitting recoverable records. Convert using the system timezone rules at the timestamp, and ensure archive-to-UTC conversion uses the corresponding historical rules. Add spring/fall tests with fixed clocks. These are ordinary unambiguous timestamps, beyond the documented ambiguous-hour caveat.

## What Needs Attention

The PR's Load-bearing: no declaration deserves correction: the logger/service call contract and liveness/reconnect behavior are dependencies of the daemon. Retain the rationale and obtain the required human assessment before merge.

## Bloat / Non-Functional

None demonstrated.

## Recommendations

Keep the exact-minute coverage regression; add real-floor integration coverage for the failed empty-database attempt and DST transitions.

## Bottom Line

Request changes for the unstable fresh-install gate and historical timezone conversion. Passing tests do not exercise those failures.
