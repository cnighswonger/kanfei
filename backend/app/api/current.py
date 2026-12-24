"""GET /api/current - Latest sensor reading with derived values."""

import json
import threading
from datetime import datetime, timezone, timedelta
from typing import Optional

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..config import settings
from ..models.database import get_db
from ..models.sensor_reading import SensorReadingModel
from ..models.station_config import StationConfigModel
from ..models.sensor_meta import convert, SENSOR_BOUNDS, SENSOR_DIVISORS, SENSOR_UNITS
from ..services.console_rain import console_rain_totals
from ..services.daily_extremes import (
    get_daily_extremes,
    get_month_extremes,
    get_year_extremes,
    get_weekly_delta,
)
from ..services.solar_energy import (
    compute_daily_solar_energy_j_per_m2,
    joules_to_display_unit,
)
from ..services.station_naming import resolve_station_name
from ..services.uv_warning import classify_uv
from ..services.rain_year import compute_yearly_rain
from .config import get_effective_config

router = APIRouter()

# Cache of the two expensive period-extremes aggregates, keyed on a
# composite of (latest_reading_timestamp, month_window_start,
# year_window_start). Both the underlying sensor data (invalidated by a
# new reading) AND the window over which the callees aggregate
# (invalidated by wall-clock crossing local month/year boundaries) must
# be part of the key — otherwise a stalled logger across midnight on
# the 1st would freeze the cache on the previous window forever.
#
# Why this exists: each period-extremes call fires 5 follow-up
# "find timestamp for max/min" queries (services/daily_extremes.py:_at),
# and the column == raw filter has no supporting index. On a 900 k-row
# database, get_year_extremes cost 2 s and get_month_extremes 0.6 s,
# which on a page reload firing 15 parallel API requests turned into
# 8-11 s wall-clock on the slowest of those.
_extremes_cache_lock = threading.Lock()
_extremes_cache: dict[str, object] = {
    "key": None,
    "monthly": None,
    "yearly": None,
}


def _period_window_starts() -> tuple[datetime, datetime]:
    """Local-midnight starts of the current month and year, as UTC.

    Mirrors the window derivation inside
    ``services.daily_extremes.get_month_extremes`` and
    ``get_year_extremes`` so the cache key changes the moment those
    functions would start returning a different window.
    """
    now = datetime.now().astimezone()
    month_start = now.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0,
    ).astimezone(timezone.utc)
    year_start = now.replace(
        month=1, day=1, hour=0, minute=0, second=0, microsecond=0,
    ).astimezone(timezone.utc)
    return month_start, year_start


def _cached_period_extremes(
    db: Session, reading_ts: Optional[datetime],
) -> tuple[Optional[dict], Optional[dict]]:
    """Return (monthly, yearly) extremes, computing at most once per (reading, window)."""
    if reading_ts is None:
        # No latest-reading anchor to key against; recompute without
        # touching the cache so a transient no-data state cannot poison
        # a subsequent real request.
        return get_month_extremes(db), get_year_extremes(db)
    month_start, year_start = _period_window_starts()
    key = (reading_ts, month_start, year_start)
    with _extremes_cache_lock:
        if _extremes_cache["key"] == key:
            return _extremes_cache["monthly"], _extremes_cache["yearly"]  # type: ignore[return-value]
    monthly = get_month_extremes(db)
    yearly = get_year_extremes(db)
    with _extremes_cache_lock:
        # Two threads racing here computed against the same latest
        # reading AND the same wall-clock windows (the callees derive
        # their windows from datetime.now(); the key includes those
        # windows), so their outputs are equivalent; last-writer wins.
        _extremes_cache["key"] = key
        _extremes_cache["monthly"] = monthly
        _extremes_cache["yearly"] = yearly
    return monthly, yearly


# Cache of compute_yearly_rain, keyed on (latest_reading_timestamp,
# source_mode, season_month, reset_lookback_day_start). Same shape as
# the extremes cache above: the reading anchor invalidates on new data,
# and the wall-clock day-start invalidates the 30-day reset-detection
# lookback window as it slides forward.
#
# Why this exists: compute_yearly_rain calls detect_yearly_reset, which
# does a 30-day GROUP BY func.date(timestamp) aggregate over
# sensor_readings looking for a mid-year console reset. On a 900 k-row
# database at 10 s cadence that's ~260 k rows aggregated and the
# func.date() cast blocks an index-only path. Measured 1.93 s per call
# on the demo droplet — the largest remaining cost on /api/current
# after the extremes cache landed (#493) and the composite indexes
# landed (#496).
_yearly_rain_cache_lock = threading.Lock()
_yearly_rain_cache: dict[str, object] = {
    "key": None,
    "result": None,
}


def _reset_lookback_day_start() -> datetime:
    """Local-midnight of today, as UTC.

    ``detect_yearly_reset`` looks back ``lookback_days`` (default 30)
    from ``datetime.now(timezone.utc)`` and bins by
    ``func.date(timestamp)``. Refresh the cache once per local-day
    boundary; within a day the window's endpoints are stable enough
    for practical purposes (the far edge slides continuously but the
    detected reset-or-no-reset outcome doesn't oscillate at sub-day
    resolution — the samples driving the decision are already binned
    by day inside the callee).
    """
    now = datetime.now().astimezone()
    return now.replace(
        hour=0, minute=0, second=0, microsecond=0,
    ).astimezone(timezone.utc)


def _cached_yearly_rain(
    db: Session,
    reading_ts: Optional[datetime],
    console_raw: Optional[int],
    source_mode: str,
    season_month: Optional[int],
) -> dict:
    """Return compute_yearly_rain result, computing at most once per (reading, day)."""
    if reading_ts is None:
        # No latest-reading anchor; recompute without touching the cache
        # for the same reason as the extremes helper above.
        return compute_yearly_rain(db, console_raw, source_mode, season_month=season_month)
    day_start = _reset_lookback_day_start()
    key = (reading_ts, source_mode, season_month, day_start)
    with _yearly_rain_cache_lock:
        if _yearly_rain_cache["key"] == key:
            return _yearly_rain_cache["result"]  # type: ignore[return-value]
    result = compute_yearly_rain(db, console_raw, source_mode, season_month=season_month)
    with _yearly_rain_cache_lock:
        # Same reasoning as the extremes helper: racing threads compute
        # against the same reading + same day boundary, so their
        # results are equivalent; last-writer wins.
        _yearly_rain_cache["key"] = key
        _yearly_rain_cache["result"] = result
    return result

CARDINAL_DIRECTIONS = [
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
]


def _cardinal(degrees: int | None) -> str | None:
    if degrees is None:
        return None
    idx = round(degrees / 22.5) % 16
    return CARDINAL_DIRECTIONS[idx]


def _get_rain_yesterday(db: Session) -> dict:
    """Read rain_yesterday from station_config."""
    row = db.query(StationConfigModel).filter_by(key="rain_yesterday").first()
    value = float(row.value) if row else 0.0
    return {"value": round(value, 2), "unit": "in"}


def _val(column: str, raw: int | None) -> dict | None:
    """Convert a raw DB value to {"value": ..., "unit": ...} using sensor_meta."""
    if raw is None:
        return None
    return {"value": convert(column, raw), "unit": SENSOR_UNITS.get(column, "")}


def _yearly_val(result: dict) -> dict | None:
    """Package a compute_yearly_rain() result as the wire shape.

    Same ``{value, unit}`` shape as ``_val`` plus ``source`` and an
    optional ``detected_reset_at``.  Consumers unaware of the extra
    keys read the value + unit unchanged.
    """
    if result.get("value") is None:
        return None
    payload: dict = {
        "value": convert("rain_yearly", result["value"]),
        "unit": SENSOR_UNITS.get("rain_yearly", ""),
        "source": result.get("source", "console"),
    }
    reset_at = result.get("detected_reset_at")
    if reset_at:
        payload["detected_reset_at"] = reset_at
    return payload


def _bounded(column: str, raw: int | None) -> dict | None:
    """_val(), but discarding a RAW reading outside its declared range.

    Needed because publishing a live column is a new path to CWOP/WU, and
    the sentinel that reached findu in #230 got there through exactly this
    kind of unguarded hop.  Bounds are checked pre-conversion, in storage
    units, so the threshold does not shift with the display unit.
    """
    bounds = SENSOR_BOUNDS.get(column)
    if raw is not None and bounds is not None and not (bounds[0] <= raw <= bounds[1]):
        return None
    return _val(column, raw)


def _clamp_humidity(val: dict | None) -> dict | None:
    """Clamp humidity display to 0-100%. Raw values may exceed 100% due to sensor tolerance."""
    if val is None or val["value"] is None:
        return val
    val["value"] = max(0, min(100, val["value"]))
    return val


def _get_daily_extremes(db: Session) -> dict | None:
    """Delegate to shared implementation."""
    return get_daily_extremes(db)


@router.get("/current")
def get_current(db: Session = Depends(get_db)):
    """Return the most recent sensor reading plus all derived values."""
    reading = (
        db.query(SensorReadingModel)
        .order_by(SensorReadingModel.timestamp.desc())
        .first()
    )

    if reading is None:
        return {"error": "No data available", "timestamp": datetime.now(timezone.utc).isoformat()}

    station_name = resolve_station_name(reading.station_type, db)

    # ET fields graduated from `extra_json` to dedicated columns in the
    # beta30 migration (see database.py and sensor_reading.py).  Read
    # from the columns; convert tenths-mm to the operator's rain unit.
    # None on stations that don't compute ET.
    def _et_display(tenths_mm: int | None) -> dict | None:
        if tenths_mm is None:
            return None
        mm = tenths_mm / 10.0
        if settings.units_rain == "mm":
            return {"value": round(mm, 2), "unit": "mm"}
        return {"value": round(mm / 25.4, 3), "unit": "in"}

    # Cumulative daily solar energy — trapezoid integration of today's
    # samples in J/m², converted to the operator's preferred display unit.
    solar_j_per_m2 = compute_daily_solar_energy_j_per_m2(db)
    cfg = get_effective_config(db)
    solar_energy_unit = str(cfg.get("solar_energy_unit") or settings.units_solar_energy)
    # Yearly rain — pick between the console counter and an
    # archive-derived sum, per operator preference and reset detection.
    # See services/rain_year.py.  ``rain_year_start`` isn't cached
    # server-side today (it lives in the Vue's EEPROM); treat as None
    # for now, which falls back to January 1 as the season boundary.
    rain_yearly_source_mode = str(cfg.get("rain_yearly_source") or "auto")
    yearly_result = _cached_yearly_rain(
        db, reading.timestamp, reading.rain_yearly, rain_yearly_source_mode, season_month=None,
    )
    solar_energy_daily_value = joules_to_display_unit(solar_j_per_m2, solar_energy_unit)
    solar_energy_daily = (
        {"value": solar_energy_daily_value, "unit": solar_energy_unit}
        if solar_energy_daily_value is not None else None
    )

    # UV Index → WHO warning band.  Uses the same live UV value that
    # ``uv_index`` above publishes, so consumers can render the label
    # without re-classifying.  None when the reading is missing.
    uv_value = None
    if reading.uv_index is not None:
        # sensor_readings.uv_index is tenths — see convert() call below.
        uv_value = reading.uv_index / 10.0
    uv_warning = classify_uv(uv_value)

    monthly_extremes, yearly_extremes = _cached_period_extremes(
        db, reading.timestamp,
    )

    return {
        "timestamp": reading.timestamp.isoformat() if reading.timestamp else None,
        "station_type": station_name,
        "temperature": {
            "inside": _val("inside_temp", reading.inside_temp),
            "outside": _val("outside_temp", reading.outside_temp),
        },
        "humidity": {
            "inside": _clamp_humidity(_val("inside_humidity", reading.inside_humidity)),
            "outside": _clamp_humidity(_val("outside_humidity", reading.outside_humidity)),
        },
        "wind": {
            "speed": _val("wind_speed", reading.wind_speed),
            "direction": _val("wind_direction", reading.wind_direction),
            "cardinal": _cardinal(reading.wind_direction),
            # The station's own gust, where the hardware reports one.  Left
            # out of the payload until now, which is why cwop.py and
            # wunderground.py both fall back to daily_extremes.wind_speed_hi
            # — there was nothing else to reach for.
            "gust": _bounded("wind_gust", reading.wind_gust),
        },
        "barometer": {
            "value": convert("barometer", reading.barometer),
            "unit": "inHg",
            "trend": reading.pressure_trend,
        },
        "rain": {
            "daily": _val("rain_total", reading.rain_total),
            # Yearly carries provenance so the UI can annotate when
            # the value is an archive-derived recomputation rather
            # than what the console currently shows.  Shape is
            # ``{value, unit, source, detected_reset_at?}``.
            "yearly": _yearly_val(yearly_result),
            "rate": _val("rain_rate", reading.rain_rate),
            "yesterday": _get_rain_yesterday(db),
            "weekly": get_weekly_delta(db, SensorReadingModel.rain_yearly, "rain_yearly"),
            **console_rain_totals(json.loads(reading.extra_json) if reading.extra_json else None),
        },
        "derived": {
            "heat_index": _val("heat_index", reading.heat_index),
            "dew_point": _val("dew_point", reading.dew_point),
            "wind_chill": _val("wind_chill", reading.wind_chill),
            "feels_like": _val("feels_like", reading.feels_like),
            "theta_e": _val("theta_e", reading.theta_e),
            # Station-computed; None unless the station has a solar sensor.
            "thsw_index": _bounded("thsw_index", reading.thsw_index),
        },
        "solar_radiation": _val("solar_radiation", reading.solar_radiation),
        "uv_index": _val("uv_index", reading.uv_index),
        "uv_warning": uv_warning,
        "solar_energy_daily": solar_energy_daily,
        "et_daily": _et_display(reading.et_daily),
        "et_monthly": _et_display(reading.et_monthly),
        "et_yearly": _et_display(reading.et_yearly),
        "et_weekly": get_weekly_delta(db, SensorReadingModel.et_yearly, "et_yearly"),
        "daily_extremes": _get_daily_extremes(db),
        "monthly_extremes": monthly_extremes,
        "yearly_extremes": yearly_extremes,
    }
