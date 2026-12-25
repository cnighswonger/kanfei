"""DMPAFT catchup — sub-issue #477 of umbrella #472.

Pins the reconnect-time console-archive backfill:

- Records land in ``sensor_readings`` at the timestamp shape live
  polls use (naive-UTC), so ``/api/history`` charts them continuously
  with the live samples on either side of the gap.
- Duplicate-safe: rerunning against the same DB state inserts zero.
- Empty DB uses the fresh-install horizon, not "beginning of time".
- Cap at MAX_BACKFILL_RECORDS defends against a driver bug returning
  the whole world.
- Failure inside ``async_dmpaft`` is a warning, not a raise —
  callers run this as a background task and must never crash the
  reconnect path.
"""

import time
from datetime import datetime, timedelta, timezone

import pytest

from app.models.database import Base, engine, SessionLocal
from app.models.sensor_reading import SensorReadingModel
from app.protocol.vantage.archive import VantageArchiveRecord
from app.services.dmpaft_catchup import (
    FRESH_INSTALL_HORIZON,
    GAP_LOOKBACK,
    MAX_BACKFILL_RECORDS,
    async_backfill_from_vantage,
    _floor_timestamp,
    _to_local_naive,
    _to_utc_naive,
)

STATION_TYPE_VUE = 17


@pytest.fixture(autouse=True)
def _clean_sensor_readings():
    tables = [SensorReadingModel.__table__]
    Base.metadata.drop_all(bind=engine, tables=tables)
    Base.metadata.create_all(bind=engine, tables=tables)
    yield
    db = SessionLocal()
    try:
        db.query(SensorReadingModel).delete()
        db.commit()
    finally:
        db.close()


class _FakeVantageDriver:
    """Structural stub for ``async_dmpaft``.

    ``asked_after`` records the timestamp DMPAFT was called with — the
    tests use it to prove ``_floor_timestamp`` picked the right anchor.
    """

    def __init__(self, records=None, raise_exc: Exception | None = None):
        self._records = records or []
        self._raise = raise_exc
        self.asked_after: datetime | None = None
        self.call_count = 0

    async def async_dmpaft(self, after: datetime):
        self.call_count += 1
        self.asked_after = after
        if self._raise is not None:
            raise self._raise
        return list(self._records)


def _mk_record(minutes_ago: int) -> VantageArchiveRecord:
    """One well-formed archive record whose local-time stamp is
    ``minutes_ago`` minutes before now (local)."""
    ts = datetime.now().replace(second=0, microsecond=0) - timedelta(
        minutes=minutes_ago,
    )
    return VantageArchiveRecord(
        timestamp=ts,
        outside_temp_avg=22.5,
        outside_humidity=60,
        barometer=1013.2,
        wind_speed_avg=2.5,
        wind_dir_prevailing=180,
        solar_radiation=500,
    )


class TestFreshInstall:
    pytestmark = pytest.mark.asyncio

    async def test_uses_horizon_when_no_live_samples(self):
        """DB is empty; catchup must ask the console for a bounded
        window, not "since epoch" — a 30-min-interval station would
        otherwise stream a decade of records."""
        drv = _FakeVantageDriver(records=[_mk_record(30)])
        n, _rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert n == 1
        assert drv.asked_after is not None
        expected_floor = (datetime.now() - FRESH_INSTALL_HORIZON).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        assert drv.asked_after == expected_floor

    async def test_horizon_floor_is_stable_between_calls(self):
        """The daemon runs one catchup per distinct floor.  A floor
        that moved on every call would let an interrupted catchup on
        an empty DB repeat on every reconnect (#505)."""
        assert _floor_timestamp() == _floor_timestamp()

    async def test_daemon_retries_nothing_on_empty_db(self, monkeypatch):
        """Real floor function, empty DB, a catchup that is
        interrupted before inserting anything: the next reconnect's
        catchup must be skipped."""
        import logger_main
        from unittest.mock import AsyncMock, MagicMock

        d = logger_main.LoggerDaemon.__new__(logger_main.LoggerDaemon)
        d.driver = MagicMock()
        d.driver.async_dmpaft = AsyncMock()
        d.relay_sender = MagicMock()
        d._catchup_floor = None
        backfill = AsyncMock(return_value=(0, []))
        monkeypatch.setattr(logger_main, "async_backfill_from_vantage", backfill)

        for _ in range(3):
            await d._bg_dmpaft_catchup(STATION_TYPE_VUE)

        assert backfill.await_count == 1


class TestInsertion:
    pytestmark = pytest.mark.asyncio

    async def test_records_land_in_sensor_readings(self):
        drv = _FakeVantageDriver(records=[
            _mk_record(30), _mk_record(20), _mk_record(10),
        ])
        n, _rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert n == 3
        db = SessionLocal()
        try:
            count = db.query(SensorReadingModel).count()
            assert count == 3
        finally:
            db.close()

    async def test_scales_temperature_to_tenths_c_like_live_poller(self):
        """Backfilled rows are charted alongside live rows.  If the
        scaling differs, the chart doubles or halves across the
        gap boundary."""
        drv = _FakeVantageDriver(records=[_mk_record(10)])
        await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        db = SessionLocal()
        try:
            row = db.query(SensorReadingModel).one()
            # VantageArchiveRecord.outside_temp_avg=22.5 → 225 tenths.
            assert row.outside_temp == 225
            # Wind 2.5 m/s → 25 tenths.
            assert row.wind_speed == 25
            # Barometer 1013.2 hPa → 10132 tenths hPa.
            assert row.barometer == 10132
        finally:
            db.close()

    async def test_derived_values_match_live_poller_helpers_exactly(self):
        """Codex R1 on #477 caught the class of bug this pins: the
        calculation helpers take TENTHS inputs, so passing raw SI
        gave `dew_point` off by two orders of magnitude and inverted
        sign.  The right shape is scale-first, call helpers on
        tenths, store the return directly.  This test computes what
        the live poller would compute for the same fixture and
        insists the catchup path stored EXACTLY that."""
        from app.services.calculations import (
            dew_point,
            equivalent_potential_temperature,
            feels_like,
            heat_index,
            wind_chill,
        )
        drv = _FakeVantageDriver(records=[_mk_record(10)])
        await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        db = SessionLocal()
        try:
            row = db.query(SensorReadingModel).one()
            # Fixture: outside_temp 22.5 °C, hum 60 %, wind 2.5 m/s,
            # baro 1013.2 hPa.  In storage tenths: 225, 60, 25, 10132.
            assert row.dew_point == dew_point(225, 60)
            assert row.heat_index == heat_index(225, 60)
            assert row.wind_chill == wind_chill(225, 25)
            assert row.feels_like == feels_like(225, 60, 25)
            assert row.theta_e == equivalent_potential_temperature(
                225, 60, 10132,
            )
        finally:
            db.close()

    async def test_flags_source_in_extra_json(self):
        """Debuggability: a chart oddity should be attributable to
        the catchup path vs a live sample without diffing timestamps."""
        drv = _FakeVantageDriver(records=[_mk_record(10)])
        await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        db = SessionLocal()
        try:
            row = db.query(SensorReadingModel).one()
            assert row.extra_json is not None
            assert "vantage_dmpaft" in row.extra_json
        finally:
            db.close()


class TestIdempotence:
    pytestmark = pytest.mark.asyncio

    async def test_second_run_inserts_zero_new_rows(self):
        """The exact "safe to call redundantly" claim in the module
        docstring — the watchdog may fire this on top of a prior
        catchup while the /api/health monitor is still flapping."""
        records = [_mk_record(30), _mk_record(20)]
        drv = _FakeVantageDriver(records=records)
        first, _r1 = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert first == 2
        second, _r2 = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert second == 0
        db = SessionLocal()
        try:
            assert db.query(SensorReadingModel).count() == 2
        finally:
            db.close()

    async def test_asks_after_newest_live_sample_when_present(self):
        """Once live samples exist, we anchor the ``after`` at the
        newest of them, not the fresh-install horizon.  This is
        what makes the tight-reconnect case cheap."""
        # Seed a "live" row a few minutes ago.
        seed_utc = datetime.now(timezone.utc).replace(
            second=0, microsecond=0,
        ) - timedelta(minutes=5)
        db = SessionLocal()
        try:
            db.add(SensorReadingModel(
                timestamp=seed_utc.replace(tzinfo=None),
                station_type=STATION_TYPE_VUE,
                outside_temp=200,
            ))
            db.commit()
        finally:
            db.close()

        drv = _FakeVantageDriver(records=[_mk_record(2)])
        await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert drv.asked_after is not None
        # DMPAFT wants local time; we seeded UTC, so convert.  The
        # anchor is minutes-ago, not hours-ago (fresh-install horizon
        # is 3 days).
        assert (
            datetime.now() - drv.asked_after
        ).total_seconds() < 3600  # < 1h



def _seed_utc(*minutes_ago: float) -> list[datetime]:
    """Insert live-style rows ``minutes_ago`` before now; return their
    naive-UTC stamps."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    stamps = [now - timedelta(minutes=m) for m in minutes_ago]
    db = SessionLocal()
    try:
        for ts in stamps:
            db.add(SensorReadingModel(
                timestamp=ts, station_type=STATION_TYPE_VUE, outside_temp=200,
            ))
        db.commit()
    finally:
        db.close()
    return stamps


def _local(utc_naive: datetime) -> datetime:
    return (
        utc_naive.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    )


class TestGapFloor:
    """The floor is the start of the most recent hole, so a catchup
    that runs after live polling resumed still finds the outage."""

    def test_finds_hole_after_polling_resumed(self):
        """The 2026-12-25 vsits-02 shape: readings up to the outage,
        none for hours, then live readings again."""
        before = [480 - i * 0.2 for i in range(10)]
        after = [20 - i * 0.2 for i in range(100)]
        stamps = _seed_utc(*before, *after)
        assert _floor_timestamp() == _local(stamps[len(before) - 1])

    def test_trailing_hole_uses_newest_reading(self):
        stamps = _seed_utc(30, 29.8, 29.6)
        assert _floor_timestamp() == _local(stamps[-1])

    def test_no_hole_uses_newest_reading(self):
        stamps = _seed_utc(*[3 - i * 0.2 for i in range(15)])
        assert _floor_timestamp() == _local(stamps[-1])

    def test_ignores_hole_older_than_lookback(self):
        """A hole older than the console ring can never be filled;
        choosing it would re-request the whole ring every connect."""
        old = GAP_LOOKBACK.total_seconds() / 60 + 60
        recent = [GAP_LOOKBACK.total_seconds() / 60 - 1 - i * 0.2 for i in range(5)]
        _seed_utc(old)
        stamps = _seed_utc(*recent, *[3 - i * 0.2 for i in range(15)])
        # recent[-1] to the next block is a hole inside the window.
        assert _floor_timestamp() == _local(stamps[len(recent) - 1])


class TestCoverage:
    pytestmark = pytest.mark.asyncio

    async def test_skips_records_in_live_covered_periods(self):
        """Asking from an older hole's start returns the live-covered
        stretch after it too; only the hole gets archive rows."""
        _seed_utc(*[10 - i * 0.2 for i in range(50)])  # live from 10 min ago
        drv = _FakeVantageDriver(records=[
            _mk_record(m) for m in range(40, 0, -1)
        ])
        n, _rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        # Records at 40..11 min ago are in the hole (11 is at least a
        # minute before the first live row); 10..1 sit among live rows.
        assert n == 30

    async def test_backfilled_neighbour_does_not_cover(self):
        """Archive records sit exactly one interval apart, so a row
        backfilled on an earlier run must not hide the next one."""
        drv = _FakeVantageDriver(records=[_mk_record(30)])
        assert (await async_backfill_from_vantage(drv, STATION_TYPE_VUE))[0] == 1
        drv = _FakeVantageDriver(records=[_mk_record(30), _mk_record(29)])
        assert (await async_backfill_from_vantage(drv, STATION_TYPE_VUE))[0] == 1

class TestGuards:
    pytestmark = pytest.mark.asyncio

    async def test_caps_at_max_backfill_records(self):
        """A driver bug returning the whole ring (or worse) must not
        translate into an unbounded write burst."""
        drv = _FakeVantageDriver(
            records=[_mk_record(m) for m in range(MAX_BACKFILL_RECORDS + 50)],
        )
        n, _rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert n == MAX_BACKFILL_RECORDS

    async def test_cap_preserves_oldest_records_drops_newest_tail(self):
        """DMPAFT streams pages from the first-new-record forward, so
        ``records[:max_records]`` keeps the OLDEST records and drops
        the newest tail if the driver returns more than the cap
        (Codex R1 on #477 asked for this explicit).  Losing older
        data would put a hole in the middle of the reconnect gap;
        losing newer data means the next successful poll fills that
        edge instead.  The less-harmful failure mode."""
        # Each fixture record's timestamp is its unique tag; steps of
        # one minute keep them all distinct, and DMPAFT semantically
        # returns them in oldest-first order.  Newest-first index 0
        # corresponds to the OLDEST wall-clock instant.
        recs = [_mk_record(MAX_BACKFILL_RECORDS + 2 - m) for m in range(
            MAX_BACKFILL_RECORDS + 3,
        )]
        drv = _FakeVantageDriver(records=recs)
        n, _rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert n == MAX_BACKFILL_RECORDS

        db = SessionLocal()
        try:
            rows = db.query(SensorReadingModel.timestamp).all()
            stored_ts = {r[0] for r in rows}
            # Oldest is recs[0] (minutes_ago = MAX+2).  Must be kept.
            oldest_utc = _to_utc_naive(recs[0].timestamp)
            assert oldest_utc in stored_ts, (
                "Cap dropped the OLDEST record; should drop the newest tail"
            )
            # Newest three are recs[-3:].  Must be dropped.
            for rec in recs[-3:]:
                dropped_utc = _to_utc_naive(rec.timestamp)
                assert dropped_utc not in stored_ts, (
                    f"Cap kept newest record (ts {dropped_utc}); should drop"
                )
        finally:
            db.close()

    async def test_dmpaft_raise_becomes_warning_not_crash(self):
        """Called from a background task in `_bg_dmpaft_catchup`; a
        raise here would take down the reconnect path.  Caller
        expects a return value it can log."""
        drv = _FakeVantageDriver(raise_exc=ConnectionError("wire ate it"))
        n, _rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert n == 0
        db = SessionLocal()
        try:
            assert db.query(SensorReadingModel).count() == 0
        finally:
            db.close()

    async def test_empty_result_is_zero_not_error(self):
        drv = _FakeVantageDriver(records=[])
        n, _rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert n == 0
        assert drv.call_count == 1


class TestTimestampConversion:
    def test_naive_local_round_trips_to_naive_utc(self):
        """The convention that live rows and backfill rows share:
        naive-UTC in the DB, local-from-console in the wire read.
        Getting this wrong offsets the whole gap on the chart by
        the local UTC offset."""
        now_local = datetime.now().replace(microsecond=0)
        utc = _to_utc_naive(now_local)
        # Reversing via wall-clock delta should equal the local
        # zone's UTC offset.
        aware_local = datetime.now().astimezone()
        expected_offset = aware_local.utcoffset() or timedelta(0)
        assert now_local - utc == expected_offset

    def test_floor_uses_local_zone_representation(self):
        """DMPAFT compares against the console's local clock; the
        floor must be a naive local datetime, not naive UTC."""
        seed_utc = datetime.now(timezone.utc).replace(
            microsecond=0,
        ) - timedelta(hours=1)
        db = SessionLocal()
        try:
            db.add(SensorReadingModel(
                timestamp=seed_utc.replace(tzinfo=None),
                station_type=STATION_TYPE_VUE,
            ))
            db.commit()
        finally:
            db.close()

        floor = _floor_timestamp()
        # Naive.
        assert floor.tzinfo is None
        # Recognisable as an hour ago in LOCAL time; if the code
        # stored naive-UTC-shape instead, this delta would equal the
        # UTC offset plus 1 hour.
        aware_now_local = datetime.now().astimezone().replace(tzinfo=None)
        delta = aware_now_local - floor
        assert timedelta(minutes=55) <= delta <= timedelta(minutes=65)


import json


class TestCatchupToRelayHandoff:
    """The critical hand-off between async_backfill_from_vantage and
    PublicRelaySender.push_backfill (Codex R1 on PR #503 caught the
    original DetachedInstanceError here — ORM instances went stale
    when the session closed before the sender read them).

    The module-level autouse ``clean_sensor_readings`` fixture takes
    care of DB state.
    """

    pytestmark = pytest.mark.asyncio

    async def test_returned_rows_are_json_serialisable_dicts(self):
        """The whole point of the R1 fix: sender receives plain dicts,
        not ORM instances. json.dumps must succeed with no session."""
        drv = _FakeVantageDriver(records=[_mk_record(30), _mk_record(20)])
        n, rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert n == 2
        assert len(rows) == 2
        assert all(isinstance(r, dict) for r in rows)
        # Round-trip through JSON — DetachedInstanceError would raise
        # before we get here if we still had ORM instances.
        json.dumps(rows, default=str)

    async def test_row_dicts_carry_the_wire_shape_the_endpoint_expects(self):
        """The dict shape the sender POSTs to /api/ingest/backfill.
        Must include timestamp as ISO-Z and every non-id column."""
        drv = _FakeVantageDriver(records=[_mk_record(30)])
        _n, rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert len(rows) == 1
        row = rows[0]
        assert isinstance(row["timestamp"], str)
        assert row["timestamp"].endswith("Z")
        assert "id" not in row, "id must not ride the wire"
        assert "outside_temp" in row
        assert "station_type" in row

    async def test_no_rows_returned_when_all_dupes(self):
        """Re-catchup of an already-inserted record returns 0 and an
        empty list — the sender's fan-out then correctly no-ops."""
        drv = _FakeVantageDriver(records=[_mk_record(30)])
        first_n, first_rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert first_n == 1
        assert len(first_rows) == 1
        second_n, second_rows = await async_backfill_from_vantage(drv, STATION_TYPE_VUE)
        assert second_n == 0
        assert second_rows == []


@pytest.fixture
def new_york(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


class TestDstConversion:
    """Conversions use the offset in force at the timestamp, not
    today's.  A hole that began before a DST change would otherwise be
    requested an hour off — in spring, an hour late, losing records."""

    def test_summer_and_winter_floors_use_their_own_offsets(self, new_york):
        assert _to_local_naive(datetime(2026, 7, 1, 12)) == datetime(2026, 7, 1, 8)
        assert _to_local_naive(datetime(2026, 1, 15, 12)) == datetime(2026, 1, 15, 7)

    def test_archive_stamps_use_their_own_offsets(self, new_york):
        assert _to_utc_naive(datetime(2026, 7, 1, 8)) == datetime(2026, 7, 1, 12)
        assert _to_utc_naive(datetime(2026, 1, 15, 7)) == datetime(2026, 1, 15, 12)

    def test_either_side_of_fall_back(self, new_york):
        """2026-11-01 06:00 UTC is 01:00 EST, after the change; one
        day earlier the same UTC hour is 02:00 EDT."""
        assert _to_local_naive(datetime(2026, 10, 31, 6)) == datetime(2026, 10, 31, 2)
        assert _to_local_naive(datetime(2026, 11, 1, 12)) == datetime(2026, 11, 1, 7)
