"""Regression test for #505 — DMPAFT catchup fires once per distinct
floor.

Before the gate, ``_bg_dmpaft_catchup`` ran on every connect (initial
plus every watchdog-forced reconnect), took ~77 s to walk a full
513-page archive on a Vantage over 19200 baud, and got its serial
port closed by the next 30 s poll-stall watchdog mid-page-read.
Every reconnect fired another catchup, holding the ``_io_lock`` past
the poll-stall threshold again — infinite loop, poller never runs,
no rows ever inserted.

The gate: ``LoggerDaemon._catchup_floor`` records the floor BEFORE the
service-function await.  In the loop above no row is written, so the
floor stays put and the repeat is skipped, success or failure.  A new
outage moves the floor and gets its own catchup — the 2026-12-25
vsits-02 outage went unfilled because the old once-per-process gate
had already been spent at startup.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

FLOOR_A = datetime(2026, 12, 24, 23, 53, 7)
FLOOR_B = datetime(2026, 12, 25, 9, 0, 0)


def _make_daemon():
    """Build a LoggerDaemon with the wiring the test cares about.

    ``LoggerDaemon.__init__`` reads ``settings.db_path`` for the
    state-file path, which drags in the full config surface.  Bypass
    it via ``__new__`` (same pattern as
    ``test_firmware_status.py`` / ``test_console_location.py``) and
    hand-wire the fields ``_bg_dmpaft_catchup`` reads.
    """
    from logger_main import LoggerDaemon

    d = LoggerDaemon.__new__(LoggerDaemon)
    d.driver = MagicMock()
    d.driver.async_dmpaft = AsyncMock()
    d.relay_sender = MagicMock()
    d.relay_sender.push_backfill = AsyncMock()
    d._catchup_floor = None
    return d


def _run(d, floors, backfill):
    with patch("logger_main._floor_timestamp", side_effect=floors), patch(
        "logger_main.async_backfill_from_vantage", new=backfill,
    ):
        for _ in floors:
            asyncio.run(d._bg_dmpaft_catchup(station_type_code=17))


def test_same_floor_fires_once_on_success() -> None:
    d = _make_daemon()
    backfill = AsyncMock(return_value=(3, [{"timestamp": "2026-08-26T10:00:00"}]))
    _run(d, [FLOOR_A, FLOOR_A, FLOOR_A], backfill)

    assert backfill.await_count == 1
    assert backfill.await_args.kwargs["after_local"] == FLOOR_A
    assert d._catchup_floor == FLOOR_A


def test_new_floor_fires_again() -> None:
    """A second outage in the same process gets its own catchup."""
    d = _make_daemon()
    backfill = AsyncMock(return_value=(0, []))
    _run(d, [FLOOR_A, FLOOR_B], backfill)

    assert backfill.await_count == 2
    assert backfill.await_args.kwargs["after_local"] == FLOOR_B


def test_gate_burns_on_failure_too() -> None:
    """A failed attempt still claims its floor — otherwise the loop
    we're fixing rearms on the next reconnect."""
    d = _make_daemon()
    backfill = AsyncMock(side_effect=RuntimeError("boom from driver"))
    _run(d, [FLOOR_A, FLOOR_A], backfill)

    assert backfill.await_count == 1
    assert d._catchup_floor == FLOOR_A


def test_gate_burns_on_service_return_empty() -> None:
    """The service function catches driver exceptions internally and
    returns ``(0, [])``.  The gate still claims the floor — the
    poll-stall lockup that motivated #505 happens BEFORE the service
    function returns, whether or not any rows made it through."""
    d = _make_daemon()
    backfill = AsyncMock(return_value=(0, []))
    _run(d, [FLOOR_A] * 4, backfill)

    assert backfill.await_count == 1


def test_no_driver_no_gate_burn() -> None:
    """Guard: a call before the driver is wired must not claim a
    floor.  Otherwise a startup race would silently skip the first
    real catchup."""
    d = _make_daemon()
    d.driver = None
    backfill = AsyncMock()
    _run(d, [FLOOR_A], backfill)

    assert backfill.await_count == 0
    assert d._catchup_floor is None


def test_driver_missing_async_dmpaft_no_gate_burn() -> None:
    """Same as above for a LinkDriver / legacy path that doesn't have
    async_dmpaft — the call is a no-op AND leaves the gate un-burned."""
    d = _make_daemon()
    d.driver = MagicMock(spec=[])  # spec=[] gives NO attributes
    backfill = AsyncMock()
    _run(d, [FLOOR_A], backfill)

    assert backfill.await_count == 0
    assert d._catchup_floor is None
