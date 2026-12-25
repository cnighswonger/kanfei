Codex review: Request changes — shutdown can strand the adapter disabled.

# Review: PR #573

Date: 2026-12-25
Reviewed: logger recovery, udev rule, and watchdog tests at 01d2c93b28586e57c92d40de609cbd13dd09b399 (head verified)
Round: 2
Label applied: changes-requested

## What Is Correct
The ladder triggers resets at prior failure streaks 3–5 and power cycles at 6, 36, 66. The cached hub directory survives loss of the tty. Blocking work runs in a worker while reconnect holds its lock. udev 255 accepts the rule; DEVTYPE selects devices, %p supplies the device path, and $$ preserves shell variable expansion per the [udev documentation](https://www.freedesktop.org/software/systemd/man/latest/udev.html). The bounded wait addresses late port-link creation, though physical-device timing remains unverified.

## Blockers
P1 — backend/logger_main.py:831–839: cancellation does not wait for the worker to restore power. shutdown() cancels the watchdog and calls os._exit(0), terminating the sleeping worker before its finally block writes 0. A routine service stop/restart during the three-second off interval therefore leaves the hub port disabled; a fresh process has neither a tty nor the cached port needed to recover it. Reproduced in a subprocess using the real cycle and shutdown methods with a temporary disable file and unrelated teardown stubbed: exit status 0, final attribute contents 1. Track and drain the active cycle before process exit, including cancellation, and add a subprocess regression test for shutdown during the off interval.

## What Needs Attention
The new tests verify normal writes and cached fallback, but all complete the cycle before shutdown; they cannot detect this failure. Hardware permission grants and port-link timing still require deployment verification.

## Bloat / Non-Functional
None.

## Recommendations
Preserve the nonblocking worker while ensuring shutdown cannot exit before restoration completes.

## Bottom Line
Request changes for the reproduced recovery regression. Round 1 was clean and uncommitted; this round's artifact is docs/reviews/pr-573-round-2-codex.md. Focused watchdog tests: 31 passed; both Python files compile; udev rule verification passes.
