"""DMPAFT catchup — backfill sensor_readings from the Vantage console
after a poll gap.

Umbrella #472 / sub-issue #477.  The Vue console holds a rolling
ring buffer of archive records (~2560 records; ~1.7 days at
1-min interval).  When the daemon reconnects after a stall, the
LINE data ``/api/history`` charts comes from ``sensor_readings``,
which stops advancing when the poller stops.  This module drops the
gap onto the console's archive rows so the chart is continuous
across the outage.

Scope:

- Vantage-only.  Legacy stations already have their own bespoke
  backfill via ``archive_sync.py``, which walks the SRAM directly.
- Writes only to ``sensor_readings``.  ``archive_records`` is
  address-keyed (unique constraint ``archive_address``,
  ``record_time``); DMPAFT rows have no meaningful address, and
  the archive-records lens isn't what ``/api/history`` looks at.
- Idempotent — a record close to an existing reading is skipped, so
  running twice does not duplicate rows.
- Duty-cycle safe: hardware I/O is bounded by ``max_records`` and
  the caller runs this as a background task so the poll cadence
  isn't blocked.

Operational assumption:

- The console's clock and the daemon's process timezone are the same.
  ``LoggerDaemon._connect`` syncs the console from ``datetime.now()``
  on every reconnect, so this holds for a normal deployment.  A
  containerised daemon running under a different ``TZ`` than the
  physical location it manages would land backfilled records at a
  UTC offset for each ``TZ`` mismatch (Codex R1 note on #477); the
  live-poll path already has the same latent assumption, so this
  module doesn't introduce a new class of failure.

DST caveat:

- The ambiguous fall-back hour maps both wall-clock instances to the
  earlier UTC instant via ``fold=0`` (Python default); the nonexistent
  spring-forward hour is normalised by the tzinfo rather than
  rejected.  A single reconnect that crosses either boundary can
  therefore misplace up to one archive interval's worth of rows on
  the chart.  Not addressed here — the fix would need a station
  timezone setting we don't have — but a targeted test is worth adding
  if this ever becomes visible in a real trace.
"""

import bisect
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Protocol

from sqlalchemy import func

from ..models.database import SessionLocal
from ..models.sensor_reading import SensorReadingModel
from ..protocol.vantage.archive import VantageArchiveRecord
from .calculations import (
    dew_point,
    equivalent_potential_temperature,
    feels_like,
    heat_index,
    wind_chill,
)

logger = logging.getLogger(__name__)

# Hard cap on records to accept from a single DMPAFT call.  The
# console's ring holds ~2560 records; 3000 is a comfortable ceiling
# that catches the whole buffer without leaving unbounded work for a
# runaway driver bug.  Matches the guard #477 specified.
MAX_BACKFILL_RECORDS = 3000

# Fallback "after" horizon when we have no live-sample floor to key
# off (fresh install, or the DB was cleared).  3 days is well beyond
# the ring at 1-min interval; on a 30-min-interval station it grabs
# ~144 records, still well below MAX_BACKFILL_RECORDS.
FRESH_INSTALL_HORIZON = timedelta(days=3)

# A hole longer than this between consecutive readings is an outage
# worth asking the console about; live polling writes every ~10 s.
GAP_THRESHOLD = timedelta(minutes=5)
# How far back to look for a hole.  The console ring holds ~2560
# records, ~42 h at a 1-min archive interval.  A hole older than the
# ring can never be filled, and choosing it would re-request the whole
# ring on every connect.
GAP_LOOKBACK = timedelta(hours=36)
# An archive record closer than this to an existing reading describes
# a period the live poller already covered, so it is not inserted.
# Strictly closer: archive records sit exactly one interval (>= 1 min)
# apart, so a previously backfilled neighbour must not count.
COVERED_WINDOW = timedelta(seconds=60)


class _VantageBackfillDriver(Protocol):
    """Structural type for the tiny driver surface this module uses.

    Kept protocol-shaped rather than importing VantageDriver so the
    tests can pass a plain stub without dragging in the whole driver
    stack.
    """

    async def async_dmpaft(
        self, after: datetime,
    ) -> list[VantageArchiveRecord]: ...


def _local_tzinfo() -> Any:
    """Return the system's current local timezone.

    The Vantage console's clock is set to system local time (see
    ``LoggerDaemon._connect`` clock-sync block), so DMPAFT records
    come back as naive datetimes in the same local zone.  Live
    ``sensor_readings`` rows are written as UTC by ``Poller``, so
    backfilled rows need the same convention or ``/api/history``
    will chart them at the wrong hour.
    """
    return datetime.now().astimezone().tzinfo


def _to_utc_naive(local_naive: datetime) -> datetime:
    """Convert a naive local-time datetime to a naive-UTC datetime.

    Naive-in / naive-out so the storage convention matches the
    live-write path exactly — ``Poller`` writes
    ``datetime.now(timezone.utc)`` and SQLAlchemy's ``DateTime`` column
    silently drops the tz info, so what's stored is naive-UTC.
    """
    aware_local = local_naive.replace(tzinfo=_local_tzinfo())
    aware_utc = aware_local.astimezone(timezone.utc)
    return aware_utc.replace(tzinfo=None)


def _floor_timestamp() -> datetime:
    """Timestamp to ask the console for records AFTER.

    The start of the most recent hole in ``sensor_readings`` within
    ``GAP_LOOKBACK``, where the stretch from the newest reading to now
    counts as a hole too.  Keying off the hole rather than the newest
    reading means a catchup that runs after the poller has resumed (a
    restart, or a reconnect whose catchup was skipped) still finds the
    outage.  With no hole, the newest reading; with no readings, a
    fixed horizon so a fresh install doesn't pull the entire ring.
    Returned in the console's local zone as a naive datetime, since
    that is what DMPAFT compares against.
    """
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    db = SessionLocal()
    try:
        recent = [
            ts for (ts,) in db.query(SensorReadingModel.timestamp)
            .filter(SensorReadingModel.timestamp >= now_utc - GAP_LOOKBACK)
            .order_by(SensorReadingModel.timestamp)
        ]
        newest_utc = recent[-1] if recent else db.query(
            func.max(SensorReadingModel.timestamp),
        ).scalar()
    finally:
        db.close()

    if newest_utc is None:
        local_naive = (
            datetime.now(timezone.utc) - FRESH_INSTALL_HORIZON
        ).astimezone().replace(tzinfo=None)
        return local_naive

    floor_utc = newest_utc
    points = recent + [now_utc]
    for i in range(len(points) - 1, 0, -1):
        if points[i] - points[i - 1] > GAP_THRESHOLD:
            floor_utc = points[i - 1]
            break

    # sensor_readings.timestamp is stored as naive UTC (see
    # ``_to_utc_naive`` note).  Attach UTC, convert to local, strip tz.
    return (
        floor_utc.replace(tzinfo=timezone.utc)
        .astimezone(_local_tzinfo())
        .replace(tzinfo=None)
    )


async def async_backfill_from_vantage(
    driver: _VantageBackfillDriver,
    station_type_code: int,
    max_records: int = MAX_BACKFILL_RECORDS,
    after_local: Optional[datetime] = None,
) -> tuple[int, list[dict]]:
    """Pull archive records after the last-known live sample and
    insert them into ``sensor_readings``.  Returns
    ``(count_inserted, inserted_row_dicts)`` — the count for logging
    / back-compat callers, and the list of freshly-inserted rows
    projected to plain dicts so downstream fan-out
    (public_relay_sender's backfill push, issue #502) can ship them
    without touching a closed session.

    Why dicts, not ORM instances (Codex R1 on PR #503): SessionLocal
    uses SQLAlchemy's default ``expire_on_commit=True``, so ORM
    instances have their attributes expired on ``db.commit()`` and
    become fully detached when the session closes here. A caller
    that then reads ``row.timestamp`` gets ``DetachedInstanceError``.
    Projecting to dicts inside the ``try`` block, before commit +
    close, keeps the ownership boundary clean: DB layer persists,
    relay layer receives serializable data.

    Insert is one commit for the whole batch: the ``max_records``
    cap (3000) is well within SQLite's transaction size, and an
    atomic accept/reject keeps the sender's fan-out honest — the
    dict list is exactly what committed.

    Safe to call redundantly — a record within ``COVERED_WINDOW`` of
    an existing reading is skipped, so overlap with live samples or a
    prior backfill drops silently to a no-op for those rows.  Asking
    from the start of an older hole returns the live-covered stretch
    after it too; this is what keeps those records out.
    """
    if after_local is None:
        after_local = _floor_timestamp()
    logger.info(
        "DMPAFT catchup: requesting archive records after %s (local)",
        after_local.isoformat(),
    )
    try:
        records = await driver.async_dmpaft(after=after_local)
    except Exception as exc:
        logger.warning("DMPAFT catchup failed: %s", exc)
        return 0, []

    if not records:
        logger.info("DMPAFT catchup: no records returned")
        return 0, []

    if len(records) > max_records:
        logger.warning(
            "DMPAFT catchup: driver returned %d records; capping to %d",
            len(records), max_records,
        )
        records = records[:max_records]

    inserted = 0
    skipped = 0
    row_dicts: list[dict] = []
    db = SessionLocal()
    try:
        stamps = [_to_utc_naive(rec.timestamp) for rec in records]
        taken = [
            ts for (ts,) in db.query(SensorReadingModel.timestamp)
            .filter(SensorReadingModel.timestamp >= min(stamps) - COVERED_WINDOW)
            .order_by(SensorReadingModel.timestamp)
        ]
        for rec, ts_utc in zip(records, stamps):
            i = bisect.bisect_right(taken, ts_utc - COVERED_WINDOW)
            if i < len(taken) and taken[i] < ts_utc + COVERED_WINDOW:
                skipped += 1
                continue
            row = _project_to_sensor_reading(rec, ts_utc, station_type_code)
            db.add(row)
            # Project to a plain dict while the row is still bound
            # to the live session. See docstring for the why.
            row_dicts.append(_row_to_wire_dict(row, ts_utc))
            inserted += 1
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.error("DMPAFT catchup insert failed: %s", exc, exc_info=True)
        # Nothing was committed; drop the projected list too so the
        # sender can't push rows the droplet would then have that
        # aren't in the private-side DB.
        return 0, []
    finally:
        db.close()

    logger.info(
        "DMPAFT catchup: %d inserted, %d skipped (already present)",
        inserted, skipped,
    )
    return inserted, row_dicts


def _row_to_wire_dict(row: SensorReadingModel, ts_utc: datetime) -> dict:
    """Project a session-bound SensorReadingModel to a plain dict for
    the /api/ingest/backfill wire. Must be called BEFORE session
    commit/close so column attributes are still fresh (Codex R1 on
    PR #503 flagged the DetachedInstanceError this dodges).

    Timestamp is emitted as an ISO 8601 string with a Z suffix —
    the droplet endpoint parses it back to a tz-aware datetime and
    normalises to naive-UTC for the column write, matching the
    poller's convention. ``id`` is dropped so the droplet's own
    autoincrement decides.
    """
    payload: dict = {
        "timestamp": ts_utc.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    for col in row.__table__.columns:
        if col.key in ("id", "timestamp"):
            continue
        val = getattr(row, col.key, None)
        payload[col.key] = val
    return payload


def _tenths(value: Optional[float]) -> Optional[int]:
    """Scale to storage tenths, matching the live-poller convention."""
    if value is None:
        return None
    return round(value * 10)


def _project_to_sensor_reading(
    rec: VantageArchiveRecord,
    ts_utc: datetime,
    station_type_code: int,
) -> SensorReadingModel:
    """Project a VantageArchiveRecord onto SensorReadingModel columns.

    Field choices follow the live poller (``Poller._process_reading``)
    so a backfilled row displays identically to a live one on the
    chart.  The averaged fields on VantageArchiveRecord map to the
    ``sensor_readings`` snapshot columns; the hi/lo companions
    aren't stored in the live path so they're dropped here too.

    The calculation helpers (``heat_index``, ``dew_point`` etc.) each
    require **tenths-scale** inputs to match the storage convention;
    scale first, then pass tenths in, then store the helper's return
    directly.  Getting this wrong writes visibly wrong derived
    columns (see Codex R1 on #477: passing raw SI gave ``dew_point``
    off by two orders of magnitude and inverted sign).  Rain fields
    are intentionally NULL for the same reason
    ``archive_sync._project_to_sensor_reading`` leaves them NULL:
    ``rain_total`` is a daily-cumulative counter with no meaningful
    baseline reconstructible from period deltas across a gap.
    """
    # Storage-scale (tenths) copies of every input the helpers use.
    # These ARE the values that go into the DB row too — one scale
    # step, not two.
    outside_temp = _tenths(rec.outside_temp_avg)
    inside_temp = _tenths(rec.inside_temp)
    outside_hum = rec.outside_humidity
    inside_hum = rec.inside_humidity
    wind_speed = _tenths(rec.wind_speed_avg)
    wind_gust = _tenths(rec.wind_speed_hi)
    wind_dir = rec.wind_dir_prevailing
    barometer = _tenths(rec.barometer)

    hi = dp = wc = fl = theta = None
    if outside_temp is not None and outside_hum is not None:
        hi = heat_index(outside_temp, outside_hum)
        dp = dew_point(outside_temp, outside_hum)
        if barometer is not None:
            theta = equivalent_potential_temperature(
                outside_temp, outside_hum, barometer,
            )
    if outside_temp is not None and wind_speed is not None:
        wc = wind_chill(outside_temp, wind_speed)
    if (outside_temp is not None
            and outside_hum is not None
            and wind_speed is not None):
        fl = feels_like(outside_temp, outside_hum, wind_speed)

    # Backfilled rows are flagged in extra_json so a debugger tracing
    # a chart anomaly can tell "this cell came from DMPAFT catchup"
    # from "this cell came from the live poller."  The rest of the
    # app treats them identically.
    extra = json.dumps({"backfill_source": "vantage_dmpaft"})

    return SensorReadingModel(
        timestamp=ts_utc,
        station_type=station_type_code,
        inside_temp=inside_temp,
        outside_temp=outside_temp,
        inside_humidity=inside_hum,
        outside_humidity=outside_hum,
        wind_speed=wind_speed,
        wind_gust=wind_gust,
        wind_direction=wind_dir,
        barometer=barometer,
        solar_radiation=rec.solar_radiation,
        uv_index=_tenths(rec.uv_index),
        heat_index=hi,
        dew_point=dp,
        wind_chill=wc,
        feels_like=fl,
        theta_e=theta,
        extra_json=extra,
    )
