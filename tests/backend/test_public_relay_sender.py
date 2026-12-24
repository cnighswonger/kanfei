"""PublicRelaySender — the private-side relay task (issue #336 Phase 3).

Called on every poller broadcast, self-gated on config + driver type,
persists last error into ``station_config`` so the Settings UI can
surface it.  Tests here pin:

- Config gates (enabled / target_url / secret all required).
- Driver-type gate — a droplet (``public_relay``) never relays.
- Bearer header on the wire.
- Backoff triggers after N consecutive failures.
- Last-error row updates on failure and clears on success.
- Identity push fires only when the payload changes.
- The secret never appears in error messages.
"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.models.database import Base, SessionLocal, engine
from app.models.station_config import StationConfigModel
from app.protocol.base import SensorSnapshot
from app.services.public_relay_sender import (
    MAX_BACKOFF_INTERVAL,
    MAX_CONSECUTIVE_ERRORS,
    PublicRelaySender,
)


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


def _set(key: str, value: str) -> None:
    db = SessionLocal()
    try:
        row = db.query(StationConfigModel).filter_by(key=key).first()
        if row is None:
            db.add(StationConfigModel(
                key=key, value=value,
                updated_at=datetime.now(timezone.utc),
            ))
        else:
            row.value = value
        db.commit()
    finally:
        db.close()


def _get(key: str) -> str | None:
    db = SessionLocal()
    try:
        row = db.query(StationConfigModel).filter_by(key=key).first()
        return row.value if row is not None else None
    finally:
        db.close()


def _enable_relay() -> None:
    _set("public_relay_enabled", "true")
    _set("public_relay_target_url", "https://droplet.example.com")
    _set("public_relay_secret", "secret-token-abcdefghijklmnop")
    _set("station_driver_type", "vantage")


def _snapshot() -> SensorSnapshot:
    return SensorSnapshot(
        outside_temp=22.5, outside_humidity=55, barometer=1015.0,
    )


class _FakeDriver:
    """Minimal driver stand-in — the sender only reads a few attrs."""

    station_name = "Vantage Vue (fw 2.12)"
    capabilities = {"archive_sync"}
    hw_config = SimpleNamespace(
        station_type=SimpleNamespace(value=16),
        firmware_version="2.12",
        firmware_date="Mar 15 2010",
        product_sku="6555",
    )


def _install_mock_client(sender: PublicRelaySender) -> AsyncMock:
    """Replace the sender's httpx client with an AsyncMock.

    Returns the mock so tests can assert calls and set response
    behaviour.  Sender lazily creates a client on first POST; we
    install ours before that ever happens.
    """
    mock = AsyncMock()
    mock.post = AsyncMock(return_value=httpx.Response(200, json={"accepted": True}))
    mock.aclose = AsyncMock()
    sender._client = mock
    return mock


def _run(coro):
    """asyncio.run() shim so each test spins up its own loop."""
    return asyncio.run(coro)


# ---------------- Config gates ----------------


class TestConfigGates:
    def test_disabled_by_default(self, clean_station_config):
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        assert mock.post.call_count == 0, "must not push when disabled"

    def test_missing_target_url_blocks(self, clean_station_config):
        _set("public_relay_enabled", "true")
        _set("public_relay_secret", "s" * 32)
        _set("station_driver_type", "vantage")
        # target_url intentionally unset
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        assert mock.post.call_count == 0

    def test_missing_secret_blocks(self, clean_station_config):
        _set("public_relay_enabled", "true")
        _set("public_relay_target_url", "https://d.example.com")
        _set("station_driver_type", "vantage")
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        assert mock.post.call_count == 0

    def test_driver_is_public_relay_blocks(self, clean_station_config):
        """A droplet running ``public_relay`` MUST NOT relay — its own
        buffered snapshots came FROM a station, and echoing them back
        would loop."""
        _enable_relay()
        _set("station_driver_type", "public_relay")
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        assert mock.post.call_count == 0


# ---------------- Happy path ----------------


class TestPushShape:
    def test_reading_posts_with_bearer_and_snapshot(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))

        # First POST = reading, second = identity (first-time push).
        assert mock.post.call_count == 2
        reading_call = mock.post.call_args_list[0]
        url = reading_call.args[0]
        assert url == "https://droplet.example.com/api/ingest/reading"

        headers = reading_call.kwargs["headers"]
        assert headers["Authorization"] == "Bearer secret-token-abcdefghijklmnop"
        assert headers["Content-Type"] == "application/json"

        body = reading_call.kwargs["json"]
        # Flat SensorSnapshot mirror — NOT wrapped in {"snapshot": ...}.
        # The ingest endpoint's pydantic model would model_dump() a
        # wrapped body back into {"snapshot": {...}} and re-wrap for
        # IPC; the daemon's field filter then drops every real key.
        # See PublicRelaySender._push_reading for the note.
        assert "snapshot" not in body
        assert body["outside_temp"] == 22.5
        assert body["outside_humidity"] == 55

    def test_success_clears_last_error(self, clean_station_config):
        _enable_relay()
        # Pretend a prior failure was recorded.
        _set("public_relay_last_error", "HTTP 503: earlier")
        sender = PublicRelaySender()
        _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        assert _get("public_relay_last_error") == ""


# ---------------- Identity push ----------------


class TestIdentity:
    def test_identity_posts_on_first_cycle(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))

        identity_call = mock.post.call_args_list[1]
        assert identity_call.args[0] == "https://droplet.example.com/api/ingest/config"
        # Flat, not wrapped in {"config": ...} — same shape argument
        # as the reading push above.
        body = identity_call.kwargs["json"]
        assert "config" not in body
        assert body["station_name"] == "Vantage Vue (fw 2.12)"
        assert body["capabilities"] == ["archive_sync"]
        assert body["station_type_code"] == 16

    def test_identity_carries_station_timezone(self, clean_station_config):
        _enable_relay()
        _set("station_timezone", "America/New_York")
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        body = mock.post.call_args_list[1].kwargs["json"]
        assert body["station_timezone"] == "America/New_York"

    def test_identity_re_sent_when_only_timezone_changes(self, clean_station_config):
        _enable_relay()
        _set("station_timezone", "America/New_York")
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        _set("station_timezone", "America/Chicago")
        sender._last_upload = 0.0
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        identity = [c for c in mock.post.call_args_list if c.args[0].endswith("/api/ingest/config")]
        assert [c.kwargs["json"]["station_timezone"] for c in identity] == [
            "America/New_York", "America/Chicago",
        ]

    def test_identity_skipped_when_unchanged(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        driver = _FakeDriver()
        _run(sender.maybe_upload(_snapshot(), driver))
        assert mock.post.call_count == 2
        # Second cycle, same driver, same identity → only the reading
        # push fires; identity is not re-sent.
        _run(sender.maybe_upload(_snapshot(), driver))
        assert mock.post.call_count == 3

    def test_identity_re_sent_when_driver_changes(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        assert mock.post.call_count == 2

        # Simulate a firmware upgrade / driver reconnect with different name.
        class _DifferentDriver(_FakeDriver):
            station_name = "Vantage Vue (fw 3.90)"

        _run(sender.maybe_upload(_snapshot(), _DifferentDriver()))
        # 1 more reading + 1 more identity = 2 more calls.
        assert mock.post.call_count == 4


# ---------------- Failure + backoff ----------------


class TestFailureModes:
    def test_http_500_persists_last_error(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        mock.post.return_value = httpx.Response(
            500, json={"detail": "internal"},
        )
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        assert sender._consecutive_errors >= 1
        last = _get("public_relay_last_error")
        assert last is not None and "500" in last

    def test_transport_error_persists_last_error(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        mock.post.side_effect = httpx.ConnectError("Connection refused")
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        last = _get("public_relay_last_error")
        assert last is not None
        assert "transport" in last
        assert "Connection refused" in last

    def test_secret_never_leaks_into_last_error(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        # Any failure mode — the persisted message must not carry the
        # secret.  This is the "no secret in logs / DB" contract.
        mock.post.return_value = httpx.Response(401, json={"detail": "Invalid ingest credentials"})
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        last = _get("public_relay_last_error") or ""
        assert "secret-token-abcdefghijklmnop" not in last, (
            "The bearer secret must never appear in the persisted "
            "last-error row — anyone with settings-read access "
            "would then be able to lift it."
        )

    def test_backoff_kicks_in_after_N_failures(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        mock.post.return_value = httpx.Response(503, json={"detail": "down"})

        for _ in range(MAX_CONSECUTIVE_ERRORS + 1):
            _run(sender.maybe_upload(_snapshot(), _FakeDriver()))

        assert sender._effective_interval > 0
        assert sender._effective_interval <= MAX_BACKOFF_INTERVAL
        assert sender._consecutive_errors >= MAX_CONSECUTIVE_ERRORS

    def test_identity_push_shares_backoff_gate(self, clean_station_config):
        """Codex round 1 on PR #340: a failed identity push must not
        fire on every broadcast when the reading path has already
        backed off — otherwise a down droplet gets ~2x the traffic
        the operator thinks they've throttled to."""
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        mock.post.return_value = httpx.Response(503, json={"detail": "down"})

        # Drive the sender into a backoff state.
        for _ in range(MAX_CONSECUTIVE_ERRORS + 1):
            _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        assert sender._effective_interval > 0
        calls_after_backoff = mock.post.call_count

        # One more broadcast — reading push should be gated (no new
        # call), and the identity push must also be gated (otherwise
        # it would still fire because the hash never advanced past the
        # first failed attempt).
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))
        assert mock.post.call_count == calls_after_backoff, (
            "Identity push fired despite reading-path backoff being "
            "active — see Codex round 1 on PR #340."
        )


# ---------------- Edge cases ----------------


class TestRoundTripWireShape:
    """End-to-end: what the sender POSTs must be what the ingest endpoint
    can decode + forward through IPC to the daemon's push_snapshot /
    push_config methods.

    Regression: shipped Phase 3 with the sender wrapping bodies in
    ``{"snapshot": ...}`` / ``{"config": ...}`` while the ingest endpoint
    expects a flat mirror of ``SensorSnapshot``.  Sender unit tests
    asserted the wrapped shape; endpoint unit tests asserted the flat
    shape; neither round-tripped and the two disagreed silently for a
    full deploy cycle.  This test class stitches both halves together
    on a synthetic Starlette request.
    """

    def _endpoint_shape(self, body: dict) -> dict:
        """Simulate what the ingest endpoint does with an incoming body.

        Mirrors ``backend/app/api/ingest.py::ingest_reading`` /
        ``ingest_config``: pydantic model with ``extra=allow`` → model_dump
        → wrap under the IPC key.
        """
        from app.api.ingest import IngestReadingPayload
        payload = IngestReadingPayload(**body)
        return {"cmd": "ingest_reading", "snapshot": payload.model_dump(exclude_none=False)}

    def test_reading_body_decodes_to_populated_snapshot(self, clean_station_config):
        """The daemon-side field filter in ``_h_ingest_reading`` must be
        able to pull SensorSnapshot fields directly out of the IPC
        message the endpoint constructs from the sender's HTTP body."""
        from dataclasses import fields
        from app.protocol.base import SensorSnapshot

        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))

        # First POST is the reading (identity is second on first cycle).
        sent_body = mock.post.call_args_list[0].kwargs["json"]
        ipc_msg = self._endpoint_shape(sent_body)

        # Now replicate the daemon-side filter.
        allowed = {f.name for f in fields(SensorSnapshot)}
        cleaned = {k: v for k, v in ipc_msg["snapshot"].items() if k in allowed}
        assert cleaned, (
            "Daemon-side field filter would drop every key — the sender's "
            "wire shape does not match the endpoint's flat SensorSnapshot "
            "mirror. Almost certainly the sender is wrapping the body in "
            "{'snapshot': ...}. See PublicRelaySender._push_reading."
        )
        snap = SensorSnapshot(**cleaned)
        assert snap.outside_temp == 22.5
        assert snap.outside_humidity == 55

    def test_identity_body_decodes_to_populated_upstream_info(self, clean_station_config):
        """Same round-trip check for the config push — a wrapped body
        would leave ``PublicRelayDriver.station_name`` returning the
        bare 'Public Relay' label because ``_upstream_info['station_name']``
        would be missing."""
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(_snapshot(), _FakeDriver()))

        identity_body = mock.post.call_args_list[1].kwargs["json"]
        # Endpoint side: pydantic (extra=allow) round-trip.
        from app.api.ingest import IngestConfigPayload
        parsed = IngestConfigPayload(**identity_body).model_dump(exclude_none=False)
        assert parsed.get("station_name") == "Vantage Vue (fw 2.12)", (
            "Endpoint-decoded body is missing station_name at top level. "
            "The sender is almost certainly wrapping the identity payload "
            "in {'config': ...}."
        )


class TestNoSnapshot:
    def test_none_snapshot_skips_reading_but_pushes_identity(self, clean_station_config):
        """First cycle after connect — driver may not have polled yet.
        Identity push should still fire so the droplet knows who the
        upstream station is before data starts flowing."""
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.maybe_upload(None, _FakeDriver()))
        # Exactly one call, and it must be the identity push.
        assert mock.post.call_count == 1
        assert mock.post.call_args_list[0].args[0].endswith("/api/ingest/config")


# ─────────────────────────────────────── push_backfill (#502)


from app.services.public_relay_sender import BACKFILL_CHUNK


def _wire_row(ts: datetime, **fields) -> dict:
    """A wire dict matching what dmpaft_catchup._row_to_wire_dict
    would build for a freshly-inserted row. The sender's contract is
    a list of these — ORM instances would break with
    DetachedInstanceError since the catchup closes its session
    before handing the list off (Codex R1 on PR #503)."""
    row: dict = {
        "timestamp": ts.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
        "station_type": 17,
    }
    row.update(fields)
    return row


class TestBackfillPushGates:
    """push_backfill honours the same config/driver short-circuits as
    the live push. Otherwise a droplet relaying its own catchup rows
    back to itself would spin an infinite loop, and a private station
    with the relay toggled off would leak data to an unconfigured
    endpoint."""

    def test_disabled_relay_skips_push(self, clean_station_config):
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.push_backfill([_wire_row(datetime(2026, 8, 26, 10, 0))]))
        assert mock.post.call_count == 0

    def test_missing_target_url_skips(self, clean_station_config):
        _set("public_relay_enabled", "true")
        _set("public_relay_secret", "secret-token-abcdefghijklmnop")
        _set("station_driver_type", "vantage")
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.push_backfill([_wire_row(datetime(2026, 8, 26, 10, 0))]))
        assert mock.post.call_count == 0

    def test_public_relay_driver_skips_push(self, clean_station_config):
        """A droplet fanning its own catchup rows back to itself is a
        broadcast loop — same gate the live push uses."""
        _enable_relay()
        _set("station_driver_type", "public_relay")
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.push_backfill([_wire_row(datetime(2026, 8, 26, 10, 0))]))
        assert mock.post.call_count == 0

    def test_empty_rows_is_noop(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        _run(sender.push_backfill([]))
        assert mock.post.call_count == 0


class TestBackfillPushShape:
    def test_single_chunk_posts_once(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        rows = [
            _wire_row(datetime(2026, 8, 26, 10, 0), outside_temp=850),
            _wire_row(datetime(2026, 8, 26, 10, 5), outside_temp=852),
        ]
        _run(sender.push_backfill(rows))
        assert mock.post.call_count == 1
        call = mock.post.call_args_list[0]
        assert call.args[0] == "https://droplet.example.com/api/ingest/backfill"
        assert call.kwargs["headers"]["Authorization"].startswith("Bearer ")
        body = call.kwargs["json"]
        assert isinstance(body["rows"], list)
        assert len(body["rows"]) == 2
        assert body["rows"][0]["outside_temp"] == 850
        assert body["rows"][0]["timestamp"].endswith("Z")

    def test_chunks_when_over_cap(self, clean_station_config):
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        rows = [_wire_row(datetime(2026, 8, 26, 0, 0)) for _ in range(BACKFILL_CHUNK + 5)]
        _run(sender.push_backfill(rows))
        # (chunk cap + 5) → 2 requests: [chunk], [5]
        assert mock.post.call_count == 2
        assert len(mock.post.call_args_list[0].kwargs["json"]["rows"]) == BACKFILL_CHUNK
        assert len(mock.post.call_args_list[1].kwargs["json"]["rows"]) == 5

    def test_chunk_failure_stops_fanout(self, clean_station_config):
        """A persistently down droplet gets ONE loud row per catchup,
        not one per chunk — matches the sender's overall backoff shape."""
        _enable_relay()
        sender = PublicRelaySender()
        mock = _install_mock_client(sender)
        mock.post = AsyncMock(return_value=httpx.Response(503, json={"detail": "down"}))
        rows = [_wire_row(datetime(2026, 8, 26, 0, 0)) for _ in range(BACKFILL_CHUNK + 5)]
        _run(sender.push_backfill(rows))
        assert mock.post.call_count == 1, "must stop after the first failure"
        assert _get("public_relay_last_error") != ""
