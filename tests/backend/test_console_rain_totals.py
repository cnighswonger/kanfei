"""Console rain totals (month, storm, last hour, last 24 h) on the live payloads.

The Vantage driver decoded month and storm rain into ``extra_json`` but
nothing served them, so the console face showed a month total of 2.67 in
that Kanfei had nowhere to display — and was read as Kanfei under-counting
the day.  These pin the decode, the conversion, and REST/WS parity.
"""

import json
import struct
from types import SimpleNamespace

import pytest

from app.protocol.crc import crc_calculate
from app.protocol.vantage.constants import LOOP2_PACKET_SIZE
from app.protocol.vantage.loop_packet import LoopData, loop_to_snapshot, parse_loop2
from app.services.console_rain import console_rain_totals
from app.services.poller import Poller

RAIN_KEYS = {"monthly", "storm", "last_hour", "last_24h"}


def _loop2(day=40, last_15=11, last_hour=25, last_24h=47) -> bytes:
    raw = bytearray(LOOP2_PACKET_SIZE)
    raw[0:3] = b"LOO"
    raw[4] = 1
    struct.pack_into("<H", raw, 50, day)
    struct.pack_into("<H", raw, 52, last_15)
    struct.pack_into("<H", raw, 54, last_hour)
    struct.pack_into("<H", raw, 58, last_24h)
    raw[95:97] = b"\n\r"
    raw[97:99] = crc_calculate(bytes(raw[:97])).to_bytes(2, "big")
    return bytes(raw)


class TestLoop2Decode:
    def test_last_24h_reads_from_58(self):
        """Distinct values in every neighbouring rain field, so an
        off-by-one lands on a different number rather than passing."""
        data = parse_loop2(_loop2(day=40, last_15=11, last_hour=25, last_24h=47))
        assert (data.day_rain, data.rain_last_15min,
                data.rain_last_hour, data.rain_last_24h) == (40, 11, 25, 47)


class TestSnapshotExtra:
    def test_storm_zero_is_stored(self):
        """No storm in progress is a real reading of zero, not an absence —
        otherwise the tile can't tell "no storm" from "not a Vantage"."""
        snap = loop_to_snapshot(LoopData(storm_rain=0, month_rain=267), None, 0.01)
        assert snap.extra["storm_rain_mm"] == 0.0

    def test_24h_rain_reaches_extra(self):
        snap = loop_to_snapshot(LoopData(), parse_loop2(_loop2(last_24h=47)), 0.01)
        assert snap.extra["rain_24h_mm"] == pytest.approx(11.94)


class TestConsoleRainTotals:
    def test_mm_to_inches(self):
        totals = console_rain_totals({
            "month_rain_mm": 67.82, "storm_rain_mm": 9.91,
            "rain_hour_mm": 6.35, "rain_24h_mm": 10.16,
        })
        assert totals == {
            "monthly": {"value": 2.67, "unit": "in"},
            "storm": {"value": 0.39, "unit": "in"},
            "last_hour": {"value": 0.25, "unit": "in"},
            "last_24h": {"value": 0.4, "unit": "in"},
        }

    @pytest.mark.parametrize("extra", [None, {}])
    def test_non_vantage_gets_every_key_as_null(self, extra):
        assert console_rain_totals(extra) == dict.fromkeys(RAIN_KEYS)

    def test_out_of_range_is_dropped(self):
        assert console_rain_totals({"month_rain_mm": -1.0})["monthly"] is None
        assert console_rain_totals({"month_rain_mm": 30000.0})["monthly"] is None


class TestRestWsParity:
    def _snapshot(self):
        snap = loop_to_snapshot(
            LoopData(storm_rain=39, month_rain=267, day_rain=40, year_rain=1547),
            parse_loop2(_loop2()), 0.01,
        )
        snap.thsw_index = None
        return snap

    def test_ws_and_rest_rain_totals_match(self):
        """WS builds from snapshot.extra; REST from the extra_json the
        poller stored.  The frontend fully replaces state on each WS tick,
        so any divergence blinks a row between polls."""
        snap = self._snapshot()
        p = Poller.__new__(Poller)
        p.driver = SimpleNamespace(station_name="Vantage Vue")
        p.rain_yesterday = 0.0
        ws_rain = p._snapshot_to_dict(
            snap, hi=None, dp=None, wc=None, fl=None, theta=None, trend=None,
        )["rain"]
        rest_rain = console_rain_totals(json.loads(Poller._build_extra_json(snap)))

        assert {k: ws_rain[k] for k in RAIN_KEYS} == rest_rain
        assert rest_rain["monthly"] == {"value": 2.67, "unit": "in"}
