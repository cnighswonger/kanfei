"""The relay adopts the source station's timezone from the identity push
(issue #564), and an unset timezone is reported rather than silently
falling back to the host clock."""

import logging
from datetime import datetime, timezone

import pytest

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


@pytest.mark.parametrize("bad", [None, "", "Not/AZone", 5])
def test_ignores_missing_or_invalid_timezone(clean_station_config, bad):
    _set_tz("America/New_York")
    LoggerDaemon()._adopt_upstream_timezone(bad)
    assert _tz_row() == "America/New_York"


def test_midnight_uses_adopted_timezone(clean_station_config):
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
