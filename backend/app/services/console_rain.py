"""Console-side rain totals carried in a reading's ``extra`` dict.

Shared by ``/api/current`` and the poller's WebSocket broadcast: the
frontend fully replaces its state on every WS tick, so a key served by
one path and not the other renders as a dash for a poll cycle.
"""

from typing import Optional

from ..models.sensor_meta import SENSOR_BOUNDS

_TOTALS = {
    "monthly": "month_rain_mm",
    "storm": "storm_rain_mm",
    "last_hour": "rain_hour_mm",
    "last_24h": "rain_24h_mm",
}


def _inches(mm) -> Optional[dict]:
    if mm is None:
        return None
    lo, hi = SENSOR_BOUNDS["rain_total"]
    if not lo <= round(mm * 10) <= hi:
        return None
    return {"value": round(mm / 25.4, 2), "unit": "in"}


def console_rain_totals(extra: Optional[dict]) -> dict:
    extra = extra or {}
    return {key: _inches(extra.get(src)) for key, src in _TOTALS.items()}
