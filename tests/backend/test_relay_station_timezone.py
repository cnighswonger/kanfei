"""The relay adopts the source station's timezone from the identity push
(issue #564), and an unset timezone is reported rather than silently
falling back to the host clock."""

import asyncio
import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

import logger_main

from app.models.database import Base, SessionLocal, engine
from app.models.station_config import StationConfigModel
from logger_main import LoggerDaemon


@pytest.fixture
def clean_station_config():
    tables = [StationConfigModel.__table__]
    Base.metadata.drop_all(bind=engine, tables=tables)
    Base.metadata.create_all(bind=engine, tables=tables)
    yield
    db = SessionLocal()
    try:
        db.query(StationConfigModel).delete()
        db.commit()
    finally:
        db.close()


def _tz_row() -> str | None:
    db = SessionLocal()
    try:
        row = db.query(StationConfigModel).filter_by(key="station_timezone").first()
        return row.value if row else None
    finally:
        db.close()


def _set_tz(value: str) -> None:
    db = SessionLocal()
    try:
        db.add(StationConfigModel(
            key="station_timezone", value=value,
            updated_at=datetime.now(timezone.utc),
        ))
        db.commit()
    finally:
        db.close()


def test_adopts_upstream_timezone_when_unset(clean_station_config):
    LoggerDaemon()._adopt_upstream_timezone("America/New_York")
    assert _tz_row() == "America/New_York"


def test_replaces_a_different_timezone(clean_station_config):
    _set_tz("Etc/UTC")
    LoggerDaemon()._adopt_upstream_timezone("America/Chicago")
    assert _tz_row() == "America/Chicago"


def _tz_updated_at():
    db = SessionLocal()
    try:
        return db.query(StationConfigModel).filter_by(key="station_timezone").one().updated_at
    finally:
        db.close()


def test_unchanged_timezone_is_a_no_op(clean_station_config):
    _set_tz("America/New_York")
    before = _tz_updated_at()
    daemon = LoggerDaemon()
    daemon._adopt_upstream_timezone("America/New_York")
    assert _tz_updated_at() == before
    assert not daemon._tz_changed.is_set()


@pytest.mark.parametrize("bad", [None, "", "Not/AZone", 5])
def test_ignores_missing_or_invalid_timezone(clean_station_config, bad):
    _set_tz("America/New_York")
    LoggerDaemon()._adopt_upstream_timezone(bad)
    assert _tz_row() == "America/New_York"


def test_get_station_timezone_returns_adopted_zone(clean_station_config):
    daemon = LoggerDaemon()
    daemon._adopt_upstream_timezone("America/New_York")
    assert str(daemon._get_station_timezone()) == "America/New_York"


def test_unset_timezone_warns_once(clean_station_config, caplog):
    daemon = LoggerDaemon()
    with caplog.at_level(logging.WARNING, logger="davis.logger"):
        daemon._get_station_timezone()
        daemon._get_station_timezone()
    warnings = [r for r in caplog.records if "station_timezone is not set" in r.getMessage()]
    assert len(warnings) == 1


class _ClockAt(datetime):
    """Pins logger_main's clock 0.2 s before UTC midnight on 2026-12-24."""

    instant = datetime(2026, 12, 24, 23, 59, 59, 800000, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)


async def _run_loop_for(daemon, seconds, adopt=None):
    task = asyncio.create_task(daemon._midnight_rain_reset_loop())
    await asyncio.sleep(0.05)
    if adopt:
        daemon._adopt_upstream_timezone(adopt)
    await asyncio.sleep(seconds)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("adopt, fires", [(None, True), ("America/New_York", False)])
def test_adoption_drops_the_pending_utc_midnight(clean_station_config, monkeypatch, adopt, fires):
    """With no zone set, the loop schedules UTC midnight 0.2 s away. Adopting
    New York mid-sleep must reschedule to New York midnight (5 h away), not
    fire the stale reset at 19:00 EST. The no-adopt case proves the reset
    would otherwise fire inside the window."""
    monkeypatch.setattr(logger_main, "datetime", _ClockAt)
    daemon = LoggerDaemon()
    daemon._do_midnight_rain_reset = AsyncMock()
    asyncio.run(_run_loop_for(daemon, 0.5, adopt))
    # The clock is frozen, so an unadopted loop keeps firing at the same
    # midnight; what matters is whether it fires at all.
    assert (daemon._do_midnight_rain_reset.await_count > 0) == fires
