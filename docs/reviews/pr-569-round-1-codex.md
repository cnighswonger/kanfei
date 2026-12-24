Codex review: round 1 — changes requested.

# Review: PR #569 — relay station timezone

Date: 2026-12-24
Reviewed: PR #569 at a2c9eaa6c3f0baf34ca1576417a6afac02e7ab24
Round: 1
Label applied: changes-requested

## What Is Correct

The sender initializes `_station_timezone` in its constructor and reloads it before identity generation. The value participates in the whole-payload hash. An independent two-upload probe confirmed that changing only New York to Chicago sends a second identity with Chicago. A config-read failure disables sending rather than transmitting a stale value.

The ingest handler requires a PublicRelayDriver. Adoption rejects nonstrings, empty values and invalid ZoneInfo names before opening a session. Insert/update commits and unchanged-value early returns all close their session in `finally`; session close also rolls back an unsuccessful transaction. Unknown names leave the existing setting intact. The HTTP endpoint remains protected by the existing shared-secret check.

Verification: full backend suite **1601 passed, 7 warnings**; py_compile passed for both production files and both changed test files.

## Blockers

**[P1] Reschedule the running midnight timer when adopting a different zone.** `backend/logger_main.py:2737` invokes adoption, but `backend/logger_main.py:2770` finishes without waking/restarting `_midnight_task`. The loop reads the zone before its potentially day-long sleep (`backend/logger_main.py:1385`) and unconditionally resets when that old sleep expires. Thus it picks up the new zone only *after one more reset at the old zone's midnight*, not before that reset. On a relay starting without station_timezone, the task can schedule UTC midnight before the first identity arrives.

Reproduced with an isolated DB and controlled clock: start at 23:00 UTC with no station zone, adopt America/New_York during the first sleep, then advance through that sleep. `_do_midnight_rain_reset` is invoked at **19:00 New York time**; only the next iteration schedules the remaining five hours to local midnight. This preserves the exact user-visible failure from #564 for the first reset after adoption (also applies to later zone changes). The reset's database lookup meanwhile uses the newly adopted zone, so its execution time and lookup boundary disagree.

Wake and recompute the pending deadline when a changed timezone is committed, without performing the stale reset. Add an asynchronous regression that starts the loop before adoption and asserts that no reset runs at the old deadline and the next reset runs at the adopted midnight.

## What Needs Attention

`tests/backend/test_relay_station_timezone.py:67` names its test `test_midnight_uses_adopted_timezone`, but exercises only `_get_station_timezone`; it never starts the midnight loop. The DB adoption and warning tests are valid, but cannot substantiate timer correctness. Also add persistent coverage of timezone-only hash invalidation and unchanged-value adoption (including unchanged updated_at).

A syntactically valid timezone is not necessarily the physical station's timezone. The sender copies station_config, without consulting station coordinates or hardware. In particular, `frontend/src/pages/Settings.tsx:1981` populates an empty setting from the browser's resolved display timezone, and `frontend/src/pages/Settings.tsx:3104` writes display-timezone selections into station_timezone. A remote operator can therefore supply a valid but geographically wrong zone, which this relay adopts. This source-setting ambiguity predates the PR; document the prerequisite that the private station setting is correct rather than claiming validity checks establish geographical correctness. Missing/invalid source values also deliberately leave the relay's existing zone untouched.

## Bloat / Non-Functional

None. The additive wire field and small adoption helper are proportionate. Load-bearing is correctly declared and the PR includes rationale and an alternative. Human sign-off remains appropriate for this wire-contract change.

## Recommendations

Fix timer adoption and add the running-loop regression before merge. Keep the existing DB/session and validation behavior.

## Bottom Line

Request changes: timezone transport and persistence are sound, but a running relay still executes one stale midnight reset after adopting the correct zone. The passing suite misses that case.

— Codex, independent review, round 1
