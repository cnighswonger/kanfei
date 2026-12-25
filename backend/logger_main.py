#!/usr/bin/env python3
"""Weather station data logger daemon.

Owns the station connection, polls sensors via the StationDriver interface,
writes to the database, and exposes an IPC server so the web application
can query status and send hardware commands.

Start:  python logger_main.py
Stop:   Ctrl-C or SIGTERM
"""

import asyncio
import json
import logging
import os
import signal
import sys
from dataclasses import asdict
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Ensure the backend package is importable when running from the backend/ dir
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.config import settings
from app.logging_setup import configure_logging
from app.models.database import init_database, SessionLocal, engine
from app.models.sensor_reading import SensorReadingModel
from app.models.station_config import StationConfigModel
from app.protocol.base import (
    StationDriver,
    CAP_ARCHIVE_PERIOD_RW,
    CAP_SAMPLE_PERIOD_RW,
    CAP_CALIBRATION_RW,
    CAP_BAROMETER_CAL,
    CAP_RAIN_RESET,
    CAP_HILOWS,
    CAP_LOCATION_RW,
    CAP_RAIN_SEASON_RW,
)
from app.protocol.link_driver import LinkDriver, CalibrationOffsets
from app.protocol.serial_port import list_serial_ports
from app.protocol.constants import STATION_NAMES, DAVIS_LEGAL_ARCHIVE_PERIODS
from app.services.poller import Poller
from app.services.archive_sync import async_sync_archive
from app.services.dmpaft_catchup import _floor_timestamp, async_backfill_from_vantage
from app.ipc.server import IPCServer
from app.ipc import protocol as ipc
from app.services.wunderground import WundergroundUploader
from app.services.cwop import CwopUploader
from app.services.public_relay_sender import PublicRelaySender

logger = logging.getLogger("davis.logger")


# --------------- Driver Factory ---------------

# Persisted in sensor_readings.station_type for drivers that have no numeric
# model code of their own (IP/cloud drivers, or a driver whose detection
# failed).  Deliberately outside both StationModel (0-15) and VantageModel
# (16-17) so it can never be mistaken for a real station.
STATION_TYPE_UNKNOWN = -1


def _driver_model_code(driver: StationDriver) -> int:
    """Numeric model code to persist alongside each reading.

    Serial drivers expose a station type they detected from the hardware;
    everything else has no meaningful code.  Return STATION_TYPE_UNKNOWN
    rather than 0 in that case — 0 is Weather Wizard III, so defaulting to
    it makes an unknown station claim to be a specific real one (#215).
    """
    hw = getattr(driver, "hw_config", None)
    model = getattr(hw, "station_type", None) if hw is not None else None
    value = getattr(model, "value", None)
    if isinstance(value, int):
        return value
    return STATION_TYPE_UNKNOWN


def _supports_hilows(driver: StationDriver | None) -> bool:
    """Whether this driver can actually answer a HILOWS request.

    Both halves are load-bearing, and one predicate serves both the
    capability report and the command gate so they cannot drift: a
    `supported` map that says yes while the handler says 501 renders the
    panel and then makes it vanish.

    The capability alone is not enough: a driver can declare CAP_HILOWS
    without implementing the method, which reaches an AttributeError
    rather than a clean 501.  LinkDriver did exactly that from the initial
    commit until #270 withdrew the flag — fixed at the source now, but the
    check stays because nothing prevents it recurring.

    The method alone is not enough either, and that case is still live: a
    VP1 has no LOOP2, so VantageDriver omits CAP_HILOWS while the method
    remains present on the class.
    """
    if driver is None or not driver.connected:
        return False
    try:
        declared = set(driver.capabilities)
    except Exception:          # pragma: no cover — defensive
        return False
    return CAP_HILOWS in declared and hasattr(driver, "async_hilows")


def _supports_signal_quality(driver: StationDriver | None) -> bool:
    """Whether this driver can answer an RXCHECK request.

    There is no capability flag for reception diagnostics, so unlike
    _supports_hilows this is a method check alone.  It still exists as a
    named predicate rather than an inline hasattr because the capability
    report and the command gate must not drift — #268 was exactly that
    divergence, and a shared predicate is what prevents it recurring here.

    RECEIVERS is deliberately not part of the test: a Vue answers it with
    an empty list and the handler treats that as non-fatal, so requiring
    it would withdraw the panel from stations that can serve most of it.
    """
    if driver is None or not driver.connected:
        return False
    return hasattr(driver, "async_rxcheck")


def _create_driver(driver_type: str, config: dict) -> StationDriver:
    """Create a StationDriver instance based on config.

    Args:
        driver_type: One of: legacy, vantage, weatherlink_ip,
            weatherlink_live, ecowitt, tempest, ambient.
        config: Effective station config dict.
    """
    port = str(config.get("serial_port", settings.serial_port))
    baud = int(config.get("baud_rate", settings.baud_rate))
    timeout = float(config.get("serial_timeout", settings.serial_timeout))

    if driver_type == "public_relay":
        # Public droplet demo — no wire, no socket.  Selecting this
        # driver also puts the app into read-only mode (issue #336, see
        # app/services/public_mode.py).  Ingest arrives via HTTP push
        # (Phase 2), which calls the driver's push_snapshot buffer.
        from app.protocol.public_relay.driver import PublicRelayDriver
        return PublicRelayDriver()

    if driver_type == "legacy":
        return LinkDriver(port=port, baud_rate=baud, timeout=timeout)

    elif driver_type == "vantage":
        from app.protocol.vantage.driver import VantageDriver
        return VantageDriver(port=port, baud_rate=baud)

    elif driver_type == "weatherlink_ip":
        from app.protocol.weatherlink_ip.driver import WeatherLinkIPDriver
        ip = str(config.get("weatherlink_ip", ""))
        wl_port = int(config.get("weatherlink_port", 22222))
        if not ip:
            raise ValueError("weatherlink_ip is required for WeatherLink IP driver")
        return WeatherLinkIPDriver(ip=ip, port=wl_port)

    elif driver_type == "weatherlink_live":
        from app.protocol.weatherlink_live.driver import WeatherLinkLiveDriver
        ip = str(config.get("weatherlink_ip", ""))
        if not ip:
            raise ValueError("weatherlink_ip is required for WeatherLink Live driver")
        return WeatherLinkLiveDriver(ip=ip)

    elif driver_type == "ecowitt":
        from app.protocol.ecowitt.driver import EcowittDriver
        ip = str(config.get("ecowitt_ip", ""))
        if not ip:
            raise ValueError("ecowitt_ip is required for Ecowitt driver")
        return EcowittDriver(ip=ip)

    elif driver_type == "tempest":
        from app.protocol.tempest.driver import TempestDriver
        hub_sn = str(config.get("tempest_hub_sn", ""))
        elevation_ft = float(config.get("elevation", 0))
        tz = str(config.get("station_timezone", ""))
        return TempestDriver(hub_sn=hub_sn, elevation_ft=elevation_ft, timezone_name=tz)

    elif driver_type == "ambient":
        from app.protocol.ambient.driver import AmbientDriver
        listen_port = int(config.get("ambient_listen_port", 8080))
        return AmbientDriver(port=listen_port)

    raise ValueError(f"Unknown driver type: {driver_type!r}")


# --------------- Logger Daemon ---------------


# Poll-stall watchdog thresholds (sub-issue #475 of umbrella #472).
# Kept module-level (not inside LoggerDaemon) so tests can monkey-patch
# them to accelerate the recovery path without spinning real time.
#
# Multiplier over the poller's configured interval: a single slow poll
# (archive sync taking a few seconds, momentary serial contention) must
# not trip the watchdog.  Same 3× threshold as /api/health so an
# external monitor's paging boundary matches the daemon's self-recovery
# boundary — a 503 that clears on its own means the watchdog did its
# job.
POLL_STALL_MULTIPLIER = 3
# How often the watchdog wakes to re-evaluate.  10 s is well below a
# typical 10 s poll interval's 3× threshold; picking a shorter tick
# doesn't buy earlier detection because ``poll_stall_seconds`` is
# monotonic between poller completions.
WATCHDOG_TICK_SECONDS = 10
# Hard ceiling on how long we wait for ``driver.disconnect()`` after a
# stall.  The whole point of the watchdog is to recover from a wedged
# _io_lock; if disconnect itself waits on that same lock (which the
# vantage driver does — see #476), we must not wait indefinitely.  A
# timeout here is the trigger for the exit-for-systemd backstop.
FORCED_DISCONNECT_TIMEOUT = 5.0
# A DMPAFT catchup holds the serial lock, so the poller stalls behind it.
# A full 513-page ring takes ~77 s at 19200 baud; tolerate the stall up
# to this while the catchup is still running, instead of reconnecting
# and killing it mid-transfer (#505).
CATCHUP_STALL_ALLOWANCE = 180

# CP210x wedge recovery (#501).  After N consecutive _forced_reconnect
# failures assume the CP2102N inside the Vue console is in the AN571
# errata state: the device enumerates fine, but every ``cp210x_open``
# fails with ``-71`` (EPROTO) or ``-110`` (ETIMEDOUT) on the SET_UART
# control transfer.  USBDEVFS_RESET on the raw usb node is roughly
# equivalent to a physical cable reseat without cutting Vbus — the
# only recovery short of a human walking to the bench.  Give up after
# a higher cap so a truly dead cable doesn't trigger a reset storm.
USB_RESET_AFTER_FAILURES = 3
USB_RESET_GIVE_UP_AFTER = 6
# <linux/usbdevice_fs.h> _IO('U', 20).  Hard-coded so the daemon has
# no runtime dependency on linux/usbdevice_fs.h headers.
_USBDEVFS_RESET = 0x5514
# After the ioctl the kernel re-enumerates the device; give xhci a
# brief grace period before the next ``_connect`` call tries to
# open the port.  0.5 s matches what a cable reseat sees empirically.
_USB_REENUMERATE_GRACE_SECONDS = 0.5
# Last tier, once the resets have run out: switch the hub port off and
# on.  This cuts Vbus where the hub supports per-port power, and it is
# what recovered vsits-02 on 2026-12-25 after USBDEVFS_RESET left the
# chip refusing SET_CONFIGURATION (-71).  Repeats every N further
# failures (~5 min at the 10 s tick) rather than giving up, because a
# wedged chip left alone stays wedged until a human visits.
USB_POWER_CYCLE_EVERY = 30
_USB_POWER_OFF_SECONDS = 3.0
# Re-enumeration plus the cp210x bind took ~4 s on vsits-02.
_USB_POWER_ON_GRACE_SECONDS = 6.0


class LoggerDaemon:
    """Main logger daemon — station owner, poller, IPC server."""

    def __init__(self) -> None:
        self.driver: Optional[StationDriver] = None
        self.poller: Optional[Poller] = None
        self.poller_task: Optional[asyncio.Task] = None
        self._midnight_task: Optional[asyncio.Task] = None
        self._warned_tz_fallback = False
        # Set when a relay adopts a new upstream timezone, so the midnight
        # loop drops a deadline computed in the old zone.
        self._tz_changed = asyncio.Event()
        # Poll-stall watchdog (sub-issue #475 of umbrella #472).
        # Started alongside the daemon's stop_event wait; cancelled in
        # shutdown().  Its liveness signal is ``poll_stall_seconds``
        # from Poller.stats (added in #473).  See ``_watchdog_loop``
        # for the recovery action and why it may os._exit on a stuck
        # disconnect.
        self._watchdog_task: Optional[asyncio.Task] = None
        # Prevents two watchdog ticks racing into overlapping
        # reconnects if the tick cadence is faster than a reconnect
        # takes to run.  Also blocks an operator-initiated reconnect
        # via IPC from colliding with a watchdog-initiated one.
        self._reconnect_lock = asyncio.Lock()
        self.ipc_server: Optional[IPCServer] = None
        self.state_file = Path(settings.db_path).parent / ".logger_state.json"
        # Cached hardware config (read at connect, updated on write)
        self._archive_period: Optional[int] = None
        self._sample_period: Optional[int] = None
        self.wu_uploader = WundergroundUploader()
        self.cwop_uploader = CwopUploader()
        # Public-droplet relay (issue #336 Phase 3).  Third uploader
        # alongside WU/CWOP; self-gated inside ``maybe_upload`` on
        # driver type and config-enabled.
        self.relay_sender = PublicRelaySender()
        # DMPAFT catchup runs once per distinct floor (#505).  A reconnect
        # loop where the poller never writes a row asks for the same
        # floor again and is skipped; a new outage moves the floor.
        self._catchup_floor: Optional[datetime] = None
        self._catchup_task: Optional[asyncio.Task] = None
        # CP210x wedge recovery escalation state (#501).  Streak resets
        # on a successful _connect; the ioctl counter is cumulative
        # across the daemon's lifetime so /api/health can surface a
        # "serial adapter unstable" signal across reconnects.
        self._reconnect_fail_streak: int = 0
        self._usb_reset_count: int = 0
        self._last_usb_reset_at: Optional[datetime] = None
        # Hub port directory of the serial adapter, remembered at the
        # last good connect.  A wedged or half-reset adapter can lose
        # its tty, after which the port can no longer be found from
        # the device path; the hub's port directory survives that.
        self._usb_port_dir: Optional[Path] = None
        self._usb_power_cycle_count: int = 0

    # ---- helpers for LinkDriver-specific operations ----

    @property
    def _link(self) -> Optional[LinkDriver]:
        """Return the driver as LinkDriver if it is one, else None."""
        return self.driver if isinstance(self.driver, LinkDriver) else None

    # ---- public entry point ----

    async def run(self) -> None:
        """Initialise and run until SIGTERM / SIGINT."""
        init_database()

        self.ipc_server = IPCServer(settings.ipc_port)
        self._register_handlers()
        await self.ipc_server.start()

        if self._is_setup_complete():
            port, baud = self._get_serial_config()
            try:
                await self._connect(port, baud)
            except Exception as exc:
                logger.error("Auto-connect failed: %s", exc)
        else:
            logger.info("Setup not complete — waiting for connect command via IPC")

        # Wait for shutdown signal
        stop_event = asyncio.Event()
        loop = asyncio.get_event_loop()
        if sys.platform != "win32":
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stop_event.set)
        else:
            # Windows: signal handlers work differently
            signal.signal(signal.SIGINT, lambda *_: stop_event.set())
            signal.signal(signal.SIGTERM, lambda *_: stop_event.set())

        # Poll-stall watchdog — runs for the daemon's lifetime, not per
        # driver connection.  It handles the "no driver connected" case
        # internally so it's safe to start even if auto-connect above
        # failed; the same instance recovers when a subsequent operator
        # connect fires.
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())

        logger.info("Logger daemon ready (IPC port %d)", settings.ipc_port)
        await stop_event.wait()
        await self.shutdown()

    async def shutdown(self) -> None:
        logger.info("Shutting down logger daemon...")
        if self._watchdog_task:
            self._watchdog_task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._watchdog_task), timeout=2.0,
                )
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            self._watchdog_task = None
        await self._teardown_driver()
        if self.ipc_server:
            await self.ipc_server.stop()
        # Release the relay sender's httpx client so we don't leave
        # sockets in TIME_WAIT.  Safe even if the sender never opened
        # a connection.
        await self.relay_sender.close()
        logger.info("Logger daemon stopped")
        # Exit directly — asyncio.run() cleanup hangs on executor threads
        logging.shutdown()
        os._exit(0)

    # ---- connection lifecycle ----

    async def _connect(self, port: str, baud: int) -> None:
        """Create driver, connect, sync hardware, start poller."""
        config = self._get_effective_config()
        driver_type = str(config.get("station_driver_type", "legacy"))
        logger.info("Connecting (driver: %s)...", driver_type)

        self.driver = _create_driver(driver_type, config)
        # See the ``except`` block at the bottom of this method for why
        # the ENTIRE initialization window after ``_create_driver`` is
        # wrapped — a stale ``self.driver`` after ANY of these awaits
        # raises would strand the watchdog exactly as documented in
        # #484 / #482.
        try:
            await self.driver.connect()
            logger.info("Station: %s", self.driver.station_name)

            # LinkDriver-specific post-connect: cache hardware config, archive sync.
            # Clock sync used to live here too — it now runs below, gated on the
            # capability rather than on driver type (#296, same class as #215/#220).
            link = self._link
            # Default to the driver's own model code where it has one.  This used
            # to be a bare `= 0`, only overwritten inside the `link is not None`
            # branch below — i.e. only for legacy stations.  Vantage stations
            # therefore persisted station_type=0, which is a *valid* legacy enum
            # member (Weather Wizard III), so /api/current reported a
            # confidently wrong model rather than an unknown one (#215).
            station_type_code = _driver_model_code(self.driver)
            if link is not None:
                self._archive_period = await link.async_read_archive_period()
                self._sample_period = await link.async_read_sample_period()
                logger.info("Archive period: %s min, Sample period: %s sec",
                             self._archive_period, self._sample_period)

                # Reconcile the link's actual registers against the canonical row
                # in station_config (issue #147).  Must run before archive sync so
                # it operates on the canonical archive_period.
                try:
                    await self._reconcile_wl_settings(link)
                except Exception as exc:
                    logger.warning(
                        "WeatherLink settings reconciliation failed: %s "
                        "(continuing with link's reported values)",
                        exc,
                    )

                # Archive sync in background (shares _io_lock with poller)
                asyncio.create_task(self._bg_archive_sync())

                station_type_code = link.station_model.value if link.station_model else 0

            # Vantage-side console-archive catchup (sub-issue #477 of umbrella
            # #472).  Legacy stations run their own SRAM-walking backfill via
            # ``_bg_archive_sync`` above; Vantage exposes ``async_dmpaft`` and
            # gets its own bridge that writes into ``sensor_readings`` so the
            # /api/history chart is continuous across a poll gap.  Runs in the
            # background so a re-connect after a stall (or a fresh startup)
            # doesn't block on the archive round-trip.  Same call site works
            # for both the initial connect AND the watchdog-forced reconnect
            # from #475 — no separate wiring needed in ``_forced_reconnect``.
            if hasattr(self.driver, "async_dmpaft"):
                self._catchup_task = asyncio.create_task(
                    self._bg_dmpaft_catchup(station_type_code),
                )

            # Sync station clock to system time — gated on capability, not on
            # driver type.  Before #296 this was inside the `link is not None`
            # block above, so Vantage never got an on-connect sync and had to
            # wait for the frontend to poll `GET /api/station` (~5 min) to
            # catch clock drift.  The auto-sync path in `api/station.py` still
            # runs for both; this just closes the on-connect gap so the first
            # sync fires immediately, matching the LinkDriver behaviour.
            #
            # This block MUST NOT dereference `link` — Vantage's `link is None`
            # and would crash.  #300 R1 caught exactly that.  The regression
            # test in `test_onconnect_clock_sync.py` greps this branch for
            # `link.` and fails if it reappears.
            if hasattr(self.driver, "async_write_station_time"):
                now = datetime.now()
                if await self.driver.async_write_station_time(now):
                    logger.info("Station clock synced to %s", now.strftime("%H:%M:%S"))
                else:
                    logger.warning("Failed to sync station clock")

            poll_interval = int(config.get("poll_interval", settings.poll_interval_sec))
            self.poller = Poller(
                self.driver,
                poll_interval=poll_interval,
                station_type_code=station_type_code,
            )
            self.wu_uploader.reload_config()
            self.cwop_uploader.reload_config()

            async def _broadcast_and_upload(msg: dict) -> None:
                await self.ipc_server.broadcast_to_subscribers(msg)
                if msg.get("type") == "sensor_update":
                    await self.wu_uploader.maybe_upload(msg["data"])
                    await self.cwop_uploader.maybe_upload(msg["data"])
                    # Public-droplet relay.  Uses the raw SensorSnapshot
                    # (attached by ``poller._process_reading``) so the
                    # ingest payload mirrors the dataclass 1:1 without
                    # reverse-engineering the REST-shaped ``data`` dict.
                    await self.relay_sender.maybe_upload(
                        msg.get("snapshot"), self.driver,
                    )

            self.poller.set_broadcast_callback(_broadcast_and_upload)

            # Restore rain state from a previous run
            self._restore_rain_state()

            self.poller_task = asyncio.create_task(self.poller.run())
            logger.info("Poller started (%ds interval)", poll_interval)
            self._remember_usb_port(port)

            self._midnight_task = asyncio.create_task(self._midnight_rain_reset_loop())
        except Exception:
            # Any raise in the initialization window above leaves this
            # daemon in a state where the watchdog's automatic-recovery
            # branches both silently skip (Codex R1 on #484): State A
            # has no poller stall clock to trip when the poller_task
            # never got created; State B skips whenever ``self.driver``
            # is not None, which is true from ``_create_driver`` onward.
            # Tear down every partial component before re-raising so
            # the next watchdog tick sees a clean driverless state and
            # State B fires.  ``_teardown_driver`` is null-safe on
            # every field so it works regardless of how far this
            # method got before the raise.
            await self._teardown_driver()
            raise

    # ---- Poll-stall watchdog (sub-issue #475) ----

    async def _watchdog_loop(self) -> None:
        """Periodically check the poller's liveness clock; force a
        driver reconnect when it stops advancing.

        The signal is ``poll_stall_seconds`` on ``Poller.stats``,
        introduced in #473.  It is populated as soon as the poller's
        run loop enters (age-since-start until the first cycle
        completes, then age-since-last-completion), so this catches
        both a startup wedge and a mid-run stall with one check.
        """
        logger.info(
            "Watchdog started (tick %ds, stall threshold %d × poll_interval)",
            WATCHDOG_TICK_SECONDS, POLL_STALL_MULTIPLIER,
        )
        try:
            while True:
                await asyncio.sleep(WATCHDOG_TICK_SECONDS)
                try:
                    await self._watchdog_tick()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A watchdog whose own logic can crash and take
                    # itself out is worse than a wedge it's supposed
                    # to catch.  Log and keep ticking.
                    logger.exception("Watchdog tick raised — continuing")
        except asyncio.CancelledError:
            logger.info("Watchdog stopped")
            raise

    async def _watchdog_tick(self) -> None:
        """One evaluation of the poller's liveness clock, or — when the
        driver is torn down after a failed prior reconnect — a
        keep-trying-to-reconnect trigger.

        The 2026-08-23 vsits-02 smoke test (umbrella #472) surfaced the
        second branch as a real gap: after a stall-triggered reconnect
        where ``_connect`` fails (USB not yet re-attached, permissions,
        transient hardware fault), ``_teardown_driver`` has already
        cleared ``self.poller``.  Every subsequent tick used to fall
        through the ``poller is None`` guard and do nothing — the
        daemon sat idle until an operator hit ``reconnect`` over IPC.
        The reconnect-when-driverless branch below closes that hole
        without changing the stall-detection semantics.
        """
        # State A: driver is up and poller is running — the stall
        # detector this method was originally written for.  This must
        # run first so a live poller isn't accidentally torn down by
        # the state-B path when its stall clock hasn't tripped yet.
        driver = self.driver
        poller = self.poller
        if poller is not None and driver is not None and driver.connected:
            stats = poller.stats
            stall = stats.get("poll_stall_seconds")
            if stall is None:
                return  # brief window before poller.run() is scheduled
            threshold = POLL_STALL_MULTIPLIER * max(1, poller.poll_interval)
            if stall <= threshold:
                return
            if (
                self._catchup_task is not None
                and not self._catchup_task.done()
                and stall <= CATCHUP_STALL_ALLOWANCE
            ):
                return
            logger.warning(
                "Poll stall detected: %.0fs since last completion "
                "(threshold %ds); forcing reconnect",
                stall, threshold,
            )
            await self._forced_reconnect()
            return

        # State B: no driver connected (or driver present but not yet
        # connected).  If setup is complete, keep trying to reconnect
        # on the tick cadence so a failed prior recovery eventually
        # heals when the underlying hardware is back.  The
        # ``_reconnect_lock`` guard prevents overlapping with a
        # concurrent operator connect / a prior tick that is still
        # running its own teardown+connect.
        if self.driver is not None:
            return  # driver mid-init inside _connect; skip
        if not self._is_setup_complete():
            return  # fresh install waiting for setup wizard
        if self._reconnect_lock.locked():
            return  # another reconnect is already in flight
        logger.info(
            "Watchdog: driver not connected; attempting reconnect",
        )
        await self._forced_reconnect()

    async def _forced_reconnect(self) -> None:
        """Tear the driver down with a bounded disconnect and reconnect
        on the same port/baud.  Called from the watchdog on stall.

        Serialises against operator-initiated reconnects via the shared
        ``_reconnect_lock`` — two clients (watchdog + human) both
        trying to swing the driver's state at once is a broken
        invariant, and the loser silently does nothing rather than
        double-teardown.
        """
        if self._reconnect_lock.locked():
            logger.warning(
                "Reconnect already in progress; watchdog tick skipped",
            )
            return
        async with self._reconnect_lock:
            # Read port/baud from the current DB config.  These params
            # are recorded on the reconnect but not authoritative:
            # ``_connect`` re-reads the full effective config and
            # ``_create_driver`` uses that (driver_type + its own
            # port/baud), so an operator config edit between the
            # stall and the watchdog tick takes effect on recovery.
            # That is intentional — recovery should honour the latest
            # committed intent, not the stale intent that was running
            # when the poll wedged (Codex R1 clarification on #475).
            try:
                port, baud = self._get_serial_config()
            except Exception as exc:
                logger.error(
                    "Watchdog cannot read serial config for reconnect: %s",
                    exc,
                )
                return

            # Bounded teardown.  ``_teardown_driver`` cancels the
            # poller task and calls ``driver.disconnect()`` without a
            # timeout; a wedged _io_lock (the class of failure #472
            # captured, driver work in #476) means disconnect itself
            # blocks forever.  Wrap the whole teardown in a hard
            # timeout so the watchdog can't hang on the recovery it
            # was meant to perform.
            try:
                await asyncio.wait_for(
                    self._teardown_driver(),
                    timeout=FORCED_DISCONNECT_TIMEOUT,
                )
            except asyncio.TimeoutError:
                # Teardown itself is stuck — the driver's close path
                # is broken.  Reconnecting on the same port with an fd
                # that may still be held by the wedged thread would
                # give a fresh handshake that also wedges.  systemd
                # restarts us cleanly on non-zero exit; that IS the
                # backstop this watchdog exists to hand off to.
                logger.critical(
                    "Forced disconnect exceeded %.1fs — driver close is "
                    "wedged; exiting so systemd restarts the daemon",
                    FORCED_DISCONNECT_TIMEOUT,
                )
                logging.shutdown()
                os._exit(1)

            # CP210x wedge escalation (#501).  If prior attempts have
            # failed enough times to suggest the AN571 errata state,
            # issue USBDEVFS_RESET on the raw usb node BEFORE the next
            # open — the equivalent of a cable reseat without cutting
            # Vbus.  Give up above the upper cap: continuing to ioctl
            # a truly dead cable just floods the log.
            if (
                USB_RESET_AFTER_FAILURES
                <= self._reconnect_fail_streak
                < USB_RESET_GIVE_UP_AFTER
            ):
                await self._attempt_usbdevfs_reset(port)
            elif (
                self._reconnect_fail_streak >= USB_RESET_GIVE_UP_AFTER
                and (self._reconnect_fail_streak - USB_RESET_GIVE_UP_AFTER)
                % USB_POWER_CYCLE_EVERY == 0
            ):
                await self._attempt_usb_port_power_cycle(port)

            try:
                await self._connect(port, baud)
                # ``_connect`` schedules the DMPAFT catchup task (#477)
                # for Vantage drivers as part of its post-handshake
                # sequence, so the recovered daemon fills the gap from
                # the console's ring buffer automatically — no
                # additional wiring needed here.
                self._reconnect_fail_streak = 0
                logger.info("Watchdog reconnect complete")
            except Exception as exc:
                self._reconnect_fail_streak += 1
                logger.error(
                    "Watchdog reconnect failed (streak=%d): %s — daemon "
                    "will keep retrying via the watchdog's driverless-"
                    "recovery branch (State B in _watchdog_tick, #482)",
                    self._reconnect_fail_streak, exc,
                )

    def _usb_device_dir(self, port: str, quiet: bool = False) -> Optional[Path]:
        """Return the sysfs directory of the USB device backing *port*,
        or None when it cannot be found (not USB, or the tty is gone)."""
        log = logger.debug if quiet else logger.warning
        # A /dev/serial/by-id/ symlink must be resolved first: its own
        # basename is not a name under /sys/class/tty.
        tty_name = os.path.basename(os.path.realpath(port))
        # /sys/class/tty/ttyUSB0 →
        #   /sys/devices/.../usb1/1-5/1-5.3/1-5.3:1.0/ttyUSB0/tty/ttyUSB0
        # Walk up to the first ancestor directory with busnum+devnum
        # — that is the USB device node, which may be several levels
        # above the tty depending on the hub topology.
        sys_tty = Path("/sys/class/tty") / tty_name
        try:
            # ``Path.resolve()`` raises ``RuntimeError`` (not ``OSError``)
            # on an infinite symlink loop on Python 3.10-3.12 — this
            # was aligned to ``OSError`` only in 3.13.  Catch both so a
            # broken sysfs tree returns soft, otherwise the raise
            # escapes the whole ``_forced_reconnect`` and the watchdog
            # loses its retry cadence (Codex PR 557 R1 blocker).
            real = sys_tty.resolve()
        except (OSError, RuntimeError) as exc:
            log(
                "USB recovery: cannot resolve %s under /sys/class/tty: %s",
                port, exc,
            )
            return None

        usb_dir: Optional[Path] = None
        for ancestor in (real, *real.parents):
            if (ancestor / "busnum").exists() and (ancestor / "devnum").exists():
                usb_dir = ancestor
                break
        if usb_dir is None:
            log(
                "USB recovery: no USB device ancestor for %s (resolved to %s)",
                port, real,
            )
            return None
        return usb_dir

    async def _attempt_usbdevfs_reset(self, port: str) -> None:
        """Issue USBDEVFS_RESET on the USB device backing *port*.

        The CP2102N inside the Vue console enters an AN571 errata
        state where every subsequent ``cp210x_open`` fails on the
        SET_UART control transfer with ``-71`` (EPROTO) or ``-110``
        (ETIMEDOUT).  The device stays enumerated and the ``tty``
        node persists, so a tty-layer retry loop can never recover
        it; only a USB-layer reset or a physical replug does.  This
        ioctl is the former — it goes through the host controller
        and is roughly equivalent to a cable reseat that leaves Vbus
        up (#501 §1).

        Requires ``kanfei`` write access on ``/dev/bus/usb/BBB/DDD``,
        which the ``debian/kanfei.udev`` rule grants via the
        ``dialout`` group.  On EACCES we log and return — the next
        reconnect falls through to the plain driver-layer attempt
        rather than crash.
        """
        import fcntl

        usb_dir = self._usb_device_dir(port)
        if usb_dir is None:
            return

        try:
            bus = int((usb_dir / "busnum").read_text().strip())
            dev = int((usb_dir / "devnum").read_text().strip())
        except (OSError, ValueError) as exc:
            logger.warning(
                "USB reset: cannot read busnum/devnum under %s: %s",
                usb_dir, exc,
            )
            return

        node = f"/dev/bus/usb/{bus:03d}/{dev:03d}"

        def _do_reset() -> None:
            fd = os.open(node, os.O_WRONLY)
            try:
                fcntl.ioctl(fd, _USBDEVFS_RESET, 0)
            finally:
                os.close(fd)

        try:
            await asyncio.to_thread(_do_reset)
        except PermissionError:
            logger.error(
                "USB reset: EACCES on %s — udev rule from #501 §2 not "
                "installed, or kanfei not in dialout?",
                node,
            )
            return
        except OSError as exc:
            logger.warning(
                "USB reset: ioctl on %s failed: %s", node, exc,
            )
            return

        self._usb_reset_count += 1
        self._last_usb_reset_at = datetime.now(timezone.utc)
        logger.warning(
            "USB reset ioctl issued on %s (bus=%d dev=%d, count=%d) — "
            "waiting %.1fs for kernel re-enumeration before next reconnect",
            node, bus, dev, self._usb_reset_count,
            _USB_REENUMERATE_GRACE_SECONDS,
        )
        await asyncio.sleep(_USB_REENUMERATE_GRACE_SECONDS)

    def _remember_usb_port(self, port: str) -> None:
        usb_dir = self._usb_device_dir(port, quiet=True)
        if usb_dir is None:
            return
        try:
            self._usb_port_dir = (usb_dir / "port").resolve(strict=True)
        except (OSError, RuntimeError):
            pass

    async def _attempt_usb_port_power_cycle(self, port: str) -> None:
        """Switch the adapter's hub port off and back on.

        Needs ``kanfei`` write access on the port's ``disable``
        attribute, which the ``debian/kanfei.udev`` rule grants to
        ``dialout``.  Like the reset, every failure logs and returns so
        the watchdog keeps its retry cadence.
        """
        self._remember_usb_port(port)
        port_dir = self._usb_port_dir
        if port_dir is None:
            logger.warning(
                "USB power cycle: hub port for %s unknown (not seen "
                "connected over USB in this process)", port,
            )
            return
        disable = port_dir / "disable"

        try:
            disable.write_text("1")
        except PermissionError:
            logger.error(
                "USB power cycle: EACCES on %s — kanfei udev rule not "
                "installed, or kanfei not in dialout?", disable,
            )
            return
        except OSError as exc:
            logger.warning("USB power cycle on %s failed: %s", disable, exc)
            return
        # The writes stay synchronous and the wait stays on the loop so
        # that a cancellation (service stop) restores power before the
        # task ends.  A fresh process cannot find a port left off: the
        # adapter has no tty and nothing is cached yet.
        try:
            await asyncio.sleep(_USB_POWER_OFF_SECONDS)
        finally:
            try:
                disable.write_text("0")
            except OSError as exc:
                logger.error(
                    "USB power cycle: could not re-enable %s: %s",
                    disable, exc,
                )

        self._usb_power_cycle_count += 1
        logger.warning(
            "USB port power-cycled via %s (count=%d) — waiting %.1fs for "
            "re-enumeration before next reconnect",
            disable, self._usb_power_cycle_count, _USB_POWER_ON_GRACE_SECONDS,
        )
        await asyncio.sleep(_USB_POWER_ON_GRACE_SECONDS)

    async def _teardown_driver(self) -> None:
        if self._midnight_task:
            self._midnight_task.cancel()
            self._midnight_task = None
        if self.poller:
            self._save_rain_state()
            self.poller.stop()
        if self.poller_task:
            self.poller_task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self.poller_task), timeout=6.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        if self.driver:
            try:
                await self.driver.disconnect()
            except Exception:
                pass
        self.driver = None
        self.poller = None
        self.poller_task = None

    async def _bg_archive_sync(self) -> None:
        link = self._link
        if link is None:
            return
        try:
            n = await async_sync_archive(link)
            logger.info("Archive sync: %d new records", n)
        except Exception as exc:
            logger.warning("Archive sync failed: %s", exc)

    async def _bg_dmpaft_catchup(self, station_type_code: int) -> None:
        """Background wrapper for the Vantage-side console-archive
        catchup (sub-issue #477).  Kept as a thin adapter around the
        service function so the catchup logic stays out of the
        daemon's lifecycle file — same shape as ``_bg_archive_sync``
        above.

        Runs **once per distinct floor** (#505).  On a Vantage with a
        full 513-page archive the paged transfer takes ~77s over 19200
        baud, longer than the 30s poll-stall threshold.  Before the
        gate, every watchdog-forced reconnect fired another catchup,
        held the serial ``_io_lock``, got its port closed by the next
        reconnect mid-parse, and died — an infinite loop that never
        let the poller run.  In that loop no row is written, so the
        floor never moves and the repeat is skipped; a later outage
        moves the floor and gets its own catchup.  The watchdog also
        tolerates the stall while this task runs
        (``CATCHUP_STALL_ALLOWANCE``).

        Failure is logged and swallowed: a busted backfill must never
        take down a healthy connect or a watchdog-forced reconnect.
        """
        drv = self.driver
        if drv is None or not hasattr(drv, "async_dmpaft"):
            return
        floor = _floor_timestamp()
        if floor == self._catchup_floor:
            logger.debug(
                "DMPAFT catchup: skipping (already attempted after %s)",
                floor.isoformat(),
            )
            return
        # Record BEFORE the await so a failure below still counts as the
        # attempt for this floor.
        self._catchup_floor = floor
        try:
            n, rows = await async_backfill_from_vantage(
                drv, station_type_code, after_local=floor,
            )
            if n:
                logger.info("DMPAFT catchup: %d records inserted", n)
            # Fan the freshly-inserted rows out to the public-relay
            # droplet, if one is configured. Same enable/config
            # short-circuits as the live push in ``maybe_upload``, so
            # this is a no-op when the operator has no relay wired up.
            # Issue #502: without this the outage window becomes a
            # permanent gap on the droplet even though it's now
            # present in the private-side DB.
            if rows:
                try:
                    await self.relay_sender.push_backfill(rows)
                except Exception as exc:
                    logger.warning("relay_sender.push_backfill errored: %s", exc)
        except Exception as exc:
            logger.warning("DMPAFT catchup errored: %s", exc)

    # ---- rain state persistence ----

    def _save_rain_state(self) -> None:
        if self.poller is None:
            return
        state = {
            "last_rain_daily": self.poller._last_rain_daily,
            "last_rain_tip_time": (
                self.poller._last_rain_tip_time.isoformat()
                if self.poller._last_rain_tip_time else None
            ),
            "rain_rate_in_per_hr": self.poller._rain_rate_in_per_hr,
        }
        try:
            self.state_file.write_text(json.dumps(state))
            logger.info("Rain state saved to %s", self.state_file)
        except Exception as exc:
            logger.warning("Failed to save rain state: %s", exc)

    def _restore_rain_state(self) -> None:
        if self.poller is None:
            return
        # Load rain_yesterday from persistent config
        db = SessionLocal()
        try:
            row = db.query(StationConfigModel).filter_by(key="rain_yesterday").first()
            if row:
                self.poller.rain_yesterday = float(row.value)
        except Exception:
            pass
        finally:
            db.close()

        if not self.state_file.exists():
            return
        try:
            state = json.loads(self.state_file.read_text())
            if "last_rain_daily" in state:
                self.poller._last_rain_daily = state["last_rain_daily"]
            elif "last_rain_total" in state and state["last_rain_total"] is not None:
                # Legacy click-based format from before the poller switched
                # to inches (#149 predecessor). The migration path here used
                # a hardcoded ``* 0.01`` which is only correct at rain_cal=100
                # (#172). Drop the migration: the state file is rewritten on
                # every clean shutdown, and the poller path re-seeds
                # ``_last_rain_daily`` from the next hardware read regardless.
                # Users who upgraded through PR #149 restarted at least once
                # in the interim, so this branch is functionally dead.
                logger.warning(
                    "Legacy 'last_rain_total' in %s ignored; state will be "
                    "rewritten in the new format on next clean shutdown",
                    self.state_file,
                )
            tip = state.get("last_rain_tip_time")
            if tip:
                self.poller._last_rain_tip_time = datetime.fromisoformat(tip)
            self.poller._rain_rate_in_per_hr = state.get("rain_rate_in_per_hr", 0.0)
            logger.info("Restored rain state from %s", self.state_file)
        except Exception as exc:
            logger.warning("Failed to restore rain state: %s", exc)

    # ---- config helpers ----

    # Key in station_config holding the user's canonical WeatherLink settings.
    # The link processor's actual registers are reconciled against this row at
    # every connect (see _reconcile_wl_settings).  When this row is missing
    # (first run after the feature lands), the daemon seeds it from whatever
    # the link is currently reporting — the user's existing setup becomes the
    # baseline without any explicit action.
    _CANONICAL_KEY = "weatherlink_canonical"

    @staticmethod
    def _load_canonical_wl_config() -> Optional[dict]:
        """Return the canonical WeatherLink settings dict, or None if unset."""
        db = SessionLocal()
        try:
            row = db.query(StationConfigModel).filter_by(
                key=LoggerDaemon._CANONICAL_KEY,
            ).first()
            if row is None or not row.value:
                return None
            try:
                return json.loads(row.value)
            except (json.JSONDecodeError, ValueError) as exc:
                logger.warning(
                    "Canonical WL config row is unparseable, treating as missing: %s",
                    exc,
                )
                return None
        finally:
            db.close()

    @staticmethod
    def _save_canonical_wl_config(values: dict) -> None:
        """Upsert the canonical WeatherLink settings row."""
        db = SessionLocal()
        try:
            row = db.query(StationConfigModel).filter_by(
                key=LoggerDaemon._CANONICAL_KEY,
            ).first()
            payload = json.dumps(values)
            if row is None:
                db.add(StationConfigModel(
                    key=LoggerDaemon._CANONICAL_KEY,
                    value=payload,
                ))
            else:
                row.value = payload
            db.commit()
        finally:
            db.close()

    # Marker recording that the legacy-link-period bank-typo migration has
    # run.  See _migrate_legacy_link_period_v1 below and issue #174.
    #
    # Versioned: v1 (PR #175) only repaired the canonical row.  v2 (PR #176)
    # also repairs archive_records.archive_interval rows poisoned by the
    # same bug.  An install carrying the v1 marker must still run the v2
    # migration to get the records repair, so the key string is bumped to
    # force a re-run; the v1 marker row, if present, is harmless.
    _LEGACY_LINK_PERIOD_MIGRATION_KEY = "legacy_link_period_migration_v2"

    def _migrate_legacy_link_period_v1(self) -> None:
        """One-time migration: repair canonical.archive_period AND the
        archive_records.archive_interval rows poisoned by the bank typo.

        Issue #174 fixed a memory_map.py bank typo that made
        read_archive_period return a different garbage byte on every
        call for every legacy Davis station (Monitor/Wizard/Perception/
        GroWeather/Energy/Health).  Garbage seeded the canonical on
        first connect, then got pushed back to the station register on
        every restart via set_archive_period (which used to accept any
        1..120 value).  Each archive_sync batch was tagged with whatever
        garbage byte read_archive_period returned at the start of the
        run, so historical archive_records hold ``archive_interval``
        values like 255, 68, 102, 221 — values that no Davis station
        actually emits.

        Two repairs in one shot:

        1. Canonical row: if ``archive_period`` is outside the Davis-
           legal set, replace it with the freshly-read
           ``self._archive_period`` (correct post-fix).  If the fresh
           read also returned None, defer (no marker, retry next
           restart) so canonical is never left permanently incomplete —
           the reconcile path only re-seeds when the *whole* canonical
           row is missing, not individual fields.
        2. archive_records rows: any row whose ``archive_interval`` is
           not in the Davis-legal set is rewritten to the target value
           (whichever of fresh-read / already-legal-canonical we pulled
           in step 1).  No-op when no bogus rows exist.

        sample_period and calibration are intentionally left alone in
        both steps.
        """
        # Need self._archive_period to be populated by _connect() before
        # this runs; defer otherwise.
        fresh_ap = getattr(self, "_archive_period", None)

        db = SessionLocal()
        try:
            marker = db.query(StationConfigModel).filter_by(
                key=self._LEGACY_LINK_PERIOD_MIGRATION_KEY,
            ).first()
            if marker is not None and marker.value:
                return  # already migrated

            # --- Step 1: canonical row ---
            row = db.query(StationConfigModel).filter_by(
                key=self._CANONICAL_KEY,
            ).first()
            canonical_outcome: str = "no-canonical"
            # The repair target for archive_records.archive_interval —
            # whichever value the daemon will end up reconciling against
            # the station.  Starts at fresh_ap and is overridden below if
            # canonical already holds a legal value.
            target_ap: Optional[int] = fresh_ap
            if row is not None and row.value:
                try:
                    canonical = json.loads(row.value)
                except (json.JSONDecodeError, ValueError):
                    canonical = None
                if canonical is not None:
                    ap = canonical.get("archive_period")
                    if ap is not None and ap not in DAVIS_LEGAL_ARCHIVE_PERIODS:
                        if fresh_ap is None:
                            # Post-fix read still failing — leave canonical
                            # as-is and retry on the next restart.  Do NOT
                            # set the marker.
                            logger.warning(
                                "legacy-link-period migration: canonical "
                                "archive_period=%s is bogus but the fresh "
                                "register read also failed; deferring "
                                "migration until next restart (issue #174)",
                                ap,
                            )
                            return
                        canonical["archive_period"] = fresh_ap
                        row.value = json.dumps(canonical)
                        logger.info(
                            "legacy-link-period migration: replaced bogus "
                            "canonical archive_period=%s with %s "
                            "(issue #174)",
                            ap, fresh_ap,
                        )
                        canonical_outcome = f"replaced:{ap}->{fresh_ap}"
                    else:
                        canonical_outcome = "valid"
                        if ap in DAVIS_LEGAL_ARCHIVE_PERIODS:
                            # Prefer the already-legal canonical value
                            # over fresh_ap when both exist — that's
                            # what the reconciler will push to the
                            # station register, so historical rows
                            # should match.
                            target_ap = ap

            # --- Step 2: archive_records rows ---
            records_outcome = "records-clean"
            if target_ap is not None:
                # Late import to keep the existing import surface small;
                # the model lives in app.models and isn't needed
                # elsewhere in this file.
                from app.models.archive_record import ArchiveRecordModel
                bogus_filter = (
                    ArchiveRecordModel.archive_interval.isnot(None),
                    ArchiveRecordModel.archive_interval.notin_(
                        DAVIS_LEGAL_ARCHIVE_PERIODS
                    ),
                )
                bogus_count = db.query(ArchiveRecordModel).filter(*bogus_filter).count()
                if bogus_count > 0:
                    updated = db.query(ArchiveRecordModel).filter(*bogus_filter).update(
                        {ArchiveRecordModel.archive_interval: target_ap},
                        synchronize_session=False,
                    )
                    logger.info(
                        "legacy-link-period migration: repaired %d "
                        "archive_records rows (archive_interval -> %s) "
                        "(issue #174)",
                        updated, target_ap,
                    )
                    records_outcome = f"records-repaired:{updated}->{target_ap}"

            outcome = f"{canonical_outcome};{records_outcome}"
            if marker is None:
                db.add(StationConfigModel(
                    key=self._LEGACY_LINK_PERIOD_MIGRATION_KEY,
                    value=outcome,
                ))
            else:
                marker.value = outcome
            db.commit()
        finally:
            db.close()

    # Marker recording that the bar_cal-sign migration has run.  See
    # _migrate_bar_cal_sign_v1 below and issue #154.
    _BAR_CAL_SIGN_MIGRATION_KEY = "bar_cal_sign_migration_v1"

    def _migrate_bar_cal_sign_v1(self) -> None:
        """One-time migration: flip the sign of the canonical row's
        barometer calibration entry.

        Issue #154 changed kanfei's in-memory barometer cal sign from
        "subtract from raw" (Davis BAR_CAL register convention) to
        "add to raw" (user-facing convention).  Existing users who
        calibrated via the UI before that fix have their canonical
        station_config row storing the *old* sign — typically the
        negated value they had to enter as a workaround for the sign-
        inversion bug.

        If we just shipped the link_driver.py negate-on-I/O change
        without migrating the canonical row, the first post-fix
        reconcile would see canonical (old sign) ≠ link cal (new sign)
        and force-write the canonical's negated value back through the
        new negate-on-write path, putting the register at the opposite
        of where the user wanted it.  That would silently break every
        working barometer calibration.

        This runs at the top of _reconcile_wl_settings before any
        compare/write, idempotent via a station_config marker.
        """
        db = SessionLocal()
        try:
            marker = db.query(StationConfigModel).filter_by(
                key=self._BAR_CAL_SIGN_MIGRATION_KEY,
            ).first()
            if marker is not None and marker.value:
                return  # already migrated

            row = db.query(StationConfigModel).filter_by(
                key=self._CANONICAL_KEY,
            ).first()
            if row is not None and row.value:
                try:
                    canonical = json.loads(row.value)
                except (json.JSONDecodeError, ValueError):
                    canonical = None
                if canonical is not None:
                    cal = canonical.get("calibration") or {}
                    if "barometer" in cal and cal["barometer"] != 0:
                        old = int(cal["barometer"])
                        cal["barometer"] = -old
                        canonical["calibration"] = cal
                        row.value = json.dumps(canonical)
                        logger.info(
                            "bar_cal sign migration: canonical barometer "
                            "%d -> %d (issue #154)",
                            old, -old,
                        )

            # Record outcome regardless — once we've passed this check,
            # future restarts skip it.  The value field records whether
            # we flipped anything for audit.
            outcome = "flipped" if (
                row is not None and row.value
            ) else "no-canonical"
            if marker is None:
                db.add(StationConfigModel(
                    key=self._BAR_CAL_SIGN_MIGRATION_KEY,
                    value=outcome,
                ))
            else:
                marker.value = outcome
            db.commit()
        finally:
            db.close()

    async def _reconcile_wl_settings(self, link: LinkDriver) -> None:
        """Force the link's settings to match the canonical row in station_config.

        Drift between the user's intent (recorded in station_config when they
        Save via the UI) and the link's actual registers is the bug shape from
        issue #147.  Without active reconciliation, the link can sit on a
        different value indefinitely — e.g. the link's ArcPeriod register
        showing 51 minutes while the user's saved canonical value is 1.

        First run: no canonical row exists.  Seed it from the link's current
        values so the user's existing setup becomes the baseline.

        Subsequent runs: compare each field.  Mismatches get pushed to the
        link via SAP/SSP/WWR-cal.  A failed write is logged but is not fatal;
        the daemon's cached values fall back to the link's actual state.
        """
        # One-time migration of the canonical row's archive_period field
        # to drop legacy bank-typo garbage.  See _migrate_legacy_link_period_v1
        # docstring and issue #174.
        self._migrate_legacy_link_period_v1()

        # One-time migration of the canonical row's barometer cal sign.
        # See _migrate_bar_cal_sign_v1 docstring and issue #154.  This
        # MUST run before _load_canonical_wl_config below so the post-
        # migration value is what gets compared against the link cal.
        self._migrate_bar_cal_sign_v1()

        canonical = self._load_canonical_wl_config()
        link_cal = link.calibration
        link_state = {
            "archive_period": self._archive_period,
            "sample_period": self._sample_period,
            "calibration": {
                "inside_temp": link_cal.inside_temp,
                "outside_temp": link_cal.outside_temp,
                "barometer": link_cal.barometer,
                "outside_humidity": link_cal.outside_hum,
                "rain_cal": link_cal.rain_cal,
            },
        }

        if canonical is None:
            self._save_canonical_wl_config(link_state)
            logger.info(
                "Seeded canonical WeatherLink settings from link "
                "(archive_period=%s, sample_period=%s)",
                link_state["archive_period"], link_state["sample_period"],
            )
            return

        # Archive period — write, then read-back to verify the register
        # actually took the new value.  Codex review on PR #148 flagged that
        # SAP ACK alone doesn't guarantee persistence: the link may ACK and
        # then keep the old value, in which case trusting the ACK would put
        # cache != register and silently re-introduce drift.  Trust the
        # readback as the post-write truth.
        target_arc = canonical.get("archive_period")
        if (target_arc is not None
                and self._archive_period is not None
                and target_arc != self._archive_period):
            logger.info(
                "Reconciling archive_period: link reports %s, canonical is %s",
                self._archive_period, target_arc,
            )
            if await link.async_set_archive_period(target_arc):
                actual = await link.async_read_archive_period()
                if actual == target_arc:
                    self._archive_period = actual
                else:
                    logger.warning(
                        "SAP ACKed but link still reports %s after write (wanted %s)",
                        actual, target_arc,
                    )
                    if actual is not None:
                        self._archive_period = actual
            else:
                logger.warning(
                    "SAP failed during reconciliation; leaving link at %s",
                    self._archive_period,
                )

        # Sample period — same read-back discipline.
        target_samp = canonical.get("sample_period")
        if (target_samp is not None
                and self._sample_period is not None
                and target_samp != self._sample_period):
            logger.info(
                "Reconciling sample_period: link reports %s, canonical is %s",
                self._sample_period, target_samp,
            )
            if await link.async_set_sample_period(target_samp):
                actual = await link.async_read_sample_period()
                if actual == target_samp:
                    self._sample_period = actual
                else:
                    logger.warning(
                        "SSP ACKed but link still reports %s after write (wanted %s)",
                        actual, target_samp,
                    )
                    if actual is not None:
                        self._sample_period = actual
            else:
                logger.warning(
                    "SSP failed during reconciliation; leaving link at %s",
                    self._sample_period,
                )

        # Calibration — write_calibration covers all five fields atomically,
        # so a mismatch on any single field triggers a full re-write.  Read
        # back the calibration registers after a successful write to confirm
        # the link actually persisted the values; on mismatch, the readback
        # becomes link.calibration (read_calibration mutates it in place) so
        # the daemon sees the link's real state, not the requested state.
        target_cal = canonical.get("calibration") or {}
        live_cal = link_state["calibration"]
        if target_cal and target_cal != live_cal:
            logger.info(
                "Reconciling calibration: link=%s, canonical=%s",
                live_cal, target_cal,
            )
            offsets = CalibrationOffsets(
                inside_temp=int(target_cal.get("inside_temp", live_cal["inside_temp"])),
                outside_temp=int(target_cal.get("outside_temp", live_cal["outside_temp"])),
                barometer=int(target_cal.get("barometer", live_cal["barometer"])),
                outside_hum=int(target_cal.get("outside_humidity", live_cal["outside_humidity"])),
                rain_cal=int(target_cal.get("rain_cal", live_cal["rain_cal"])),
            )
            if await link.async_write_calibration(offsets):
                fresh = await link.async_read_calibration()
                if fresh != offsets:
                    logger.warning(
                        "WWR-cal ACKed but readback differs: wanted=%s, got=%s",
                        offsets, fresh,
                    )
            else:
                logger.warning(
                    "WWR-cal failed during reconciliation; leaving link calibration unchanged",
                )

    @staticmethod
    def _is_setup_complete() -> bool:
        db = SessionLocal()
        try:
            row = db.query(StationConfigModel).filter_by(key="setup_complete").first()
            return row is not None and row.value == "true"
        finally:
            db.close()

    @staticmethod
    def _get_serial_config() -> tuple[str, int]:
        db = SessionLocal()
        try:
            from app.api.config import get_effective_config
            cfg = get_effective_config(db)
            return str(cfg.get("serial_port", settings.serial_port)), int(cfg.get("baud_rate", settings.baud_rate))
        finally:
            db.close()

    @staticmethod
    def _get_effective_config() -> dict:
        """Get the full effective config (DB values merged with defaults)."""
        db = SessionLocal()
        try:
            from app.api.config import get_effective_config
            return get_effective_config(db)
        finally:
            db.close()

    @staticmethod
    def _get_driver_type() -> str:
        db = SessionLocal()
        try:
            row = db.query(StationConfigModel).filter_by(key="station_driver_type").first()
            return row.value if row else "legacy"
        finally:
            db.close()

    # ---- midnight rain reset ----

    def _get_station_timezone(self):
        """Return the station's timezone as a ZoneInfo, falling back to system local."""
        db = SessionLocal()
        try:
            row = db.query(StationConfigModel).filter_by(key="station_timezone").first()
            if row and row.value:
                return ZoneInfo(row.value)
        except Exception:
            pass
        finally:
            db.close()
        # A cloud host is typically UTC, which puts every station-local day
        # boundary hours off; say so once rather than drift silently.
        if not self._warned_tz_fallback:
            self._warned_tz_fallback = True
            logger.warning(
                "station_timezone is not set; using the host timezone (%s) "
                "for station-local midnight",
                datetime.now().astimezone().tzname(),
            )
        return datetime.now().astimezone().tzinfo

    async def _midnight_rain_reset_loop(self) -> None:
        """At station-local midnight, save daily rain as yesterday and clear."""
        while True:
            self._tz_changed.clear()
            tz = self._get_station_timezone()
            now = datetime.now(tz)
            next_midnight = (now + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0,
            )
            wait_seconds = (next_midnight - now).total_seconds()
            logger.info(
                "Midnight rain reset scheduled in %.0f seconds (%s)",
                wait_seconds, next_midnight.strftime("%Y-%m-%d %H:%M %Z"),
            )

            try:
                await asyncio.wait_for(self._tz_changed.wait(), timeout=wait_seconds)
                continue  # zone changed: recompute the deadline, no reset
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break

            await self._do_midnight_rain_reset()

    def _last_reading_before_local_midnight_mm(self) -> float:
        """Return the last-known rain_total from before today's local midnight
        as millimetres.  Driver-agnostic — reads ``sensor_readings`` which
        every driver's poll path writes to.  Falls back to 0.0 when no
        pre-midnight reading exists (fresh install, extended outage, first
        day online) or when the last reading had a null ``rain_total``.
        """
        tz = self._get_station_timezone()
        today_local_midnight = datetime.now(tz).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        # ``sensor_readings.timestamp`` is stored as naive UTC (SQLAlchemy
        # strips tzinfo on the naive ``DateTime`` column); compare against a
        # naive UTC datetime derived from the local wall clock.
        today_local_midnight_utc_naive = (
            today_local_midnight.astimezone(timezone.utc).replace(tzinfo=None)
        )
        db = SessionLocal()
        try:
            row = (
                db.query(SensorReadingModel)
                .filter(SensorReadingModel.timestamp < today_local_midnight_utc_naive)
                .order_by(SensorReadingModel.timestamp.desc())
                .first()
            )
        finally:
            db.close()
        if row is None or row.rain_total is None:
            return 0.0
        # sensor_readings.rain_total is stored in tenths of mm
        # (see SENSOR_BOUNDS in app/models/sensor_meta.py).
        return row.rain_total / 10.0

    async def _do_midnight_rain_reset(self) -> None:
        """Save today's final rain total as yesterday, and (Davis only) clear
        the hardware counter.

        Driver-agnostic in two halves:

          - **Snapshot**: today's terminal ``rain_total`` comes from the
            latest pre-midnight ``sensor_readings`` row, so any driver whose
            poll writes to that table gets a correct ``rain_yesterday``
            value.  See ``_last_reading_before_local_midnight_mm``.

          - **Hardware clear**: only Davis (LinkDriver) needs an explicit
            counter reset — its daily register keeps accumulating until
            told to zero.  Non-Davis drivers (Tempest ``_check_day_rollover``
            et al.) self-zero their internal state on the first post-midnight
            poll, so nothing to do here for them.

        Order matters on Davis: clear hardware BEFORE persisting yesterday.
        If the clear fails, leave both the in-config ``rain_yesterday`` row
        and the poller's cached value untouched — otherwise the next
        midnight reads an un-cleared station counter (today's total +
        tomorrow's rainfall) and rolls that pile into ``rain_yesterday``,
        double-counting today's rain.
        """
        driver = self.driver
        if driver is None:
            logger.warning("Midnight rain reset skipped — no driver")
            return

        link = self._link  # LinkDriver iff Davis, else None

        # Snapshot yesterday's terminal total from the DB (driver-agnostic).
        try:
            daily_mm = self._last_reading_before_local_midnight_mm()
        except Exception as exc:
            logger.warning(
                "Midnight rain reset: DB read failed (%s) — skipping", exc,
            )
            return
        daily_inches = round(daily_mm / 25.4, 2)

        # Davis: clear hardware first.  A failed clear must skip the persist
        # so tomorrow's midnight doesn't double-count.  For non-Davis, skip
        # this whole block — the driver has already or will shortly zero
        # its own internal state.
        if link is not None:
            if not link.connected:
                logger.warning(
                    "Midnight rain reset skipped — Davis link not connected",
                )
                return
            try:
                ok = await link.async_clear_rain_daily()
            except Exception as exc:
                logger.warning(
                    "Midnight rain reset: hardware clear raised (%s) — "
                    "yesterday NOT updated",
                    exc,
                )
                return
            if not ok:
                logger.warning(
                    "Midnight rain reset: hardware clear failed — "
                    "yesterday NOT updated",
                )
                return

        # Persist yesterday.
        db = SessionLocal()
        try:
            row = db.query(StationConfigModel).filter_by(key="rain_yesterday").first()
            if row:
                row.value = str(daily_inches)
            else:
                db.add(StationConfigModel(
                    key="rain_yesterday",
                    value=str(daily_inches),
                    updated_at=datetime.now(timezone.utc),
                ))
            db.commit()
        except Exception as exc:
            logger.warning("Failed to save rain_yesterday: %s", exc)
        finally:
            db.close()

        if self.poller:
            self.poller.rain_yesterday = daily_inches

        # Only Davis needs the poller-cache refresh — it exists to reset
        # ``_last_rain_daily`` after a hardware clear so the next poll's
        # rain_rate calculation doesn't see a phantom drop.  Non-Davis
        # drivers manage their own daily-rain state internally.
        if link is not None:
            await self._refresh_after_rain_clear()

        logger.info(
            "Midnight rain reset: yesterday=%.2f in%s",
            daily_inches,
            ", daily cleared" if link is not None else " (non-Davis, driver self-zeros)",
        )

    # ---- IPC handler registration ----

    def _register_handlers(self) -> None:
        h = self.ipc_server.register_handler
        h(ipc.CMD_STATUS, self._h_status)
        h(ipc.CMD_PROBE, self._h_probe)
        h(ipc.CMD_AUTO_DETECT, self._h_auto_detect)
        h(ipc.CMD_CONNECT, self._h_connect)
        h(ipc.CMD_RECONNECT, self._h_reconnect)
        h(ipc.CMD_READ_STATION_TIME, self._h_read_station_time)
        h(ipc.CMD_SYNC_STATION_TIME, self._h_sync_station_time)
        h(ipc.CMD_READ_CONFIG, self._h_read_config)
        h(ipc.CMD_WRITE_CONFIG, self._h_write_config)
        h(ipc.CMD_CLEAR_RAIN_DAILY, self._h_clear_rain_daily)
        h(ipc.CMD_CLEAR_RAIN_YEARLY, self._h_clear_rain_yearly)
        h(ipc.CMD_FORCE_ARCHIVE, self._h_force_archive)
        h(ipc.CMD_BAROMETER_CAL, self._h_barometer_cal)
        h(ipc.CMD_SET_BAROMETER, self._h_set_barometer)
        h(ipc.CMD_SIGNAL_QUALITY, self._h_signal_quality)
        h(ipc.CMD_RADIO_STATE, self._h_radio_state)
        h(ipc.CMD_RAIN_PREFLIGHT, self._h_rain_preflight)
        h(ipc.CMD_SET_YEARLY_RAIN, self._h_set_yearly_rain)
        h(ipc.CMD_ARCHIVE_PREFLIGHT, self._h_archive_preflight)
        h(ipc.CMD_CLEAR_ARCHIVE, self._h_clear_archive)
        h(ipc.CMD_HIGHS_LOWS, self._h_highs_lows)
        h(ipc.CMD_READ_VANTAGE_CAL, self._h_read_vantage_cal)
        h(ipc.CMD_WRITE_VANTAGE_CAL, self._h_write_vantage_cal)
        h(ipc.CMD_CLEAR_VANTAGE_CAL, self._h_clear_vantage_cal)
        h(ipc.CMD_READ_LOCATION, self._h_read_location)
        h(ipc.CMD_SET_LOCATION, self._h_set_location)
        h(ipc.CMD_READ_RAIN_SEASON, self._h_read_rain_season)
        h(ipc.CMD_SET_RAIN_SEASON, self._h_set_rain_season)
        h(ipc.CMD_INGEST_READING, self._h_ingest_reading)
        h(ipc.CMD_INGEST_CONFIG, self._h_ingest_config)

    # ---- IPC handlers ----

    async def _h_status(self, _msg: dict) -> dict[str, Any]:
        connected = self.driver.connected if self.driver else False
        stats = self.poller.stats if self.poller else {}
        link = self._link

        # Firmware info comes from whatever the driver cached at connect —
        # every driver that has a firmware version has a `hw_config` object
        # with the attributes.  Legacy stations have neither, so both fields
        # are None on those and the UI hides the row.  Reading from cache
        # rather than issuing a VER/NVER per status query keeps this cheap.
        hw = getattr(self.driver, "hw_config", None)
        firmware_version = getattr(hw, "firmware_version", None) if hw else None
        firmware_date = getattr(hw, "firmware_date", None) if hw else None
        product_sku = getattr(hw, "product_sku", None) if hw else None
        # firmware_date starts as "" (dataclass default) on Vantage before
        # detection completes.  Report an empty string as None so the UI
        # treats it the same as an unsupported driver rather than showing
        # a blank row.
        if firmware_date == "":
            firmware_date = None

        return {
            "connected": connected,
            "type_code": link.station_model.value if link and link.station_model else -1,
            "type_name": self.driver.station_name if self.driver else "Not connected",
            "link_revision": ("E" if link.is_rev_e else "D") if link else "unknown",
            "firmware_version": firmware_version,
            "firmware_date": firmware_date,
            "product_sku": product_sku,
            "poll_interval": self.poller.poll_interval if self.poller else 0,
            **stats,
        }

    async def _h_probe(self, msg: dict) -> dict[str, Any]:
        port, baud = msg["port"], msg["baud"]

        # If we're already connected to this port, return current info
        link = self._link
        if (link and link.connected
                and link.serial and link.serial.port == port):
            return {
                "success": True,
                "station_type": link.station_name,
                "station_code": link.station_model.value if link.station_model else None,
                "driver_type": "legacy",
            }

        tmp = LinkDriver(port=port, baud_rate=baud, timeout=3.0)
        tmp.open()
        try:
            station = await tmp.async_detect_station_type()
            return {
                "success": True,
                "station_type": STATION_NAMES.get(station, "Unknown"),
                "station_code": station.value,
                "driver_type": "legacy",
            }
        finally:
            tmp.close()

    async def _h_auto_detect(self, _msg: dict) -> dict[str, Any]:
        # Already connected? Return immediately
        link = self._link
        if link and link.connected and link.station_model:
            return {
                "found": True,
                "port": link.serial.port,
                "baud_rate": link.serial.baud_rate,
                "station_type": link.station_name,
                "station_code": link.station_model.value,
                "driver_type": "legacy",
                "attempts": [],
            }

        ports = list_serial_ports()
        attempts: list[dict] = []
        for port in ports:
            for baud in (2400, 1200):
                try:
                    tmp = LinkDriver(port=port, baud_rate=baud, timeout=3.0)
                    tmp.open()
                    try:
                        station = await tmp.async_detect_station_type()
                        attempts.append({"port": port, "baud": baud, "result": "found"})
                        return {
                            "found": True,
                            "port": port,
                            "baud_rate": baud,
                            "station_type": STATION_NAMES.get(station, "Unknown"),
                            "station_code": station.value,
                            "driver_type": "legacy",
                            "attempts": attempts,
                        }
                    finally:
                        tmp.close()
                except Exception as exc:
                    attempts.append({"port": port, "baud": baud, "error": str(exc)})

        return {"found": False, "attempts": attempts}

    async def _h_connect(self, msg: dict) -> dict[str, Any]:
        # Serialise against the watchdog's ``_forced_reconnect`` so an
        # operator ``connect`` command can't overlap an in-flight
        # stall-recovery attempt (Codex R1 on #475).  Unlike the
        # watchdog — which skips its tick when the lock is held (a
        # concurrent reconnect is already fixing the same problem) —
        # an operator asked for this reconnect, so we wait our turn
        # instead of returning silently.
        async with self._reconnect_lock:
            await self._teardown_driver()
            await self._connect(msg["port"], msg["baud"])
        return {
            "success": True,
            "station_type": self.driver.station_name if self.driver else "Unknown",
        }

    async def _h_reconnect(self, _msg: dict) -> dict[str, Any]:
        async with self._reconnect_lock:
            port, baud = self._get_serial_config()
            await self._teardown_driver()
            await self._connect(port, baud)
        return {
            "success": True,
            "station_type": self.driver.station_name if self.driver else "Unknown",
        }

    async def _h_read_station_time(self, _msg: dict) -> Any:
        # Same fix as the config handlers (#219): this used to require a
        # LinkDriver, so the dashboard's station-clock tile was empty on
        # Vantage stations even though VantageDriver implements the clock
        # methods.  Ask the driver, not its type.
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if not hasattr(drv, "async_read_station_time"):
            raise RuntimeError(
                f"{drv.station_name} does not support reading the station clock"
            )
        result = await drv.async_read_station_time()
        if result is None:
            logger.warning("read_station_time returned None")
        return result

    def _require_barometer_cal(self) -> StationDriver:
        """Return the driver if it can calibrate its barometer via BAR=.

        Gated on CAP_BAROMETER_CAL rather than driver type.  That
        distinction is load-bearing here in a way it is not for most
        capabilities: legacy stations DO calibrate their barometer, but
        by a direct BAR_CAL register write with subtract semantics.  A
        capability that let one through would not merely fail — it would
        write an offset with the wrong sign and double the error.

        Belt-and-braces isinstance check per #298: capability declarations
        can drift.  If some future driver mistakenly declares
        CAP_BAROMETER_CAL without actually implementing the Vantage BAR=
        semantics, this second gate refuses.  Redundant against the
        capability check as long as declarations are correct — cheap
        insurance in the exact place where being wrong is expensive.
        """
        from app.protocol.vantage.driver import VantageDriver

        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if CAP_BAROMETER_CAL not in drv.capabilities:
            raise RuntimeError(
                f"{drv.station_name} does not support barometer calibration"
            )
        if not isinstance(drv, VantageDriver):
            raise RuntimeError(
                f"{drv.station_name} declares barometer calibration but is "
                "not a VantageDriver; refusing BAR= — a non-Vantage BAR_CAL "
                "write has the opposite sign convention (see #298)."
            )
        return drv

    async def _h_barometer_cal(self, _msg: dict) -> dict[str, Any]:
        """Current barometer calibration state, via BARDATA."""
        drv = self._require_barometer_cal()
        cal = await drv.async_bardata()
        if cal is None:
            raise RuntimeError("Station did not return barometer calibration")
        return {
            "barometer_inhg": cal.barometer_inhg,
            "elevation_ft": cal.elevation_ft,
            "barcal_inhg": cal.barcal_inhg,
            # Factory sensor constants.  Surfaced for the audit log the
            # procedure asks for, NOT for the user to act on — `offset`
            # in particular is not the field BAR= sets, and confusing the
            # two is the terminology trap in the procedure doc.
            "gain": cal.gain,
            "offset": cal.offset,
        }

    async def _h_set_barometer(self, msg: dict) -> dict[str, Any]:
        """Set barometer calibration and elevation via BAR=.

        Reads BARDATA before and after so the caller gets an auditable
        before/after pair from one IPC round trip — the procedure
        requires logging both, and doing it here means the caller cannot
        forget the before-snapshot or take it minutes earlier.

        The whole BARDATA/BAR=/BARDATA sequence runs under one serial
        lock via ``async_calibrate_barometer``.  It used to be three
        separate calls, which let a poll interleave and pushed the round
        trip past the API timeout — the request returned 504 while the
        write had actually succeeded (#257).

        BAR= itself is NOT atomic across its two arguments: a console
        that refuses the pressure value still applies the elevation.
        That is why the failure path reports the after-snapshot rather
        than asserting the station is unchanged.
        """
        drv = self._require_barometer_cal()

        bar = msg.get("bar_thousandths_inhg")
        elevation = msg.get("elevation_ft")
        if bar is None or elevation is None:
            raise RuntimeError(
                "bar_thousandths_inhg and elevation_ft are both required"
            )

        try:
            before, ok, after = await drv.async_calibrate_barometer(
                int(bar), int(elevation)
            )
        except ValueError as exc:
            # Out-of-range values are rejected by the driver before they
            # reach the wire; surface the reason rather than a bare False.
            raise RuntimeError(str(exc)) from exc

        def _snap(cal) -> Optional[dict]:
            if cal is None:
                return None
            return {
                "barometer_inhg": cal.barometer_inhg,
                "elevation_ft": cal.elevation_ft,
                "barcal_inhg": cal.barcal_inhg,
            }

        if not ok:
            # A console NAK must not return normally.  The IPC server
            # wraps any non-raising return as ok:true (server.py:127), so
            # a rejected write would have surfaced as HTTP 200 carrying
            # success:false — a write that did not take looking exactly
            # like one that did.  Raising puts it on the error path,
            # where the API maps it to 503.
            #
            # A rejected BAR= is NOT a no-op: measured on a Vue (fw 3.0),
            # the console refuses the command and applies the elevation
            # argument anyway (BAR=0 400 -> elev 400; BAR=99999 275 ->
            # NAK, elev 275).  So the after-snapshot is the only truthful
            # statement available about the resulting state, and the
            # message must not claim the station was left untouched.
            snap = _snap(after)
            state = (
                f"station now reads: {snap}" if snap is not None
                else "could not re-read the station to confirm its state"
            )
            raise RuntimeError(
                "Station rejected the calibration (BAR= not acknowledged). "
                f"The pressure offset was NOT applied, but elevation may "
                f"have been — {state}"
            )

        return {"success": ok, "before": _snap(before), "after": _snap(after)}

    # ---- Destructive console operations (PUTRAIN / CLRLOG) ----
    #
    # Both destroy data on the console and both are safe only with context
    # Kanfei already holds.  The pattern is the same for each: a
    # *preflight* read that shows the cost, then the write.  Chris's
    # design call (#264): a confirmation that shows what will be lost is a
    # decision; an undo offered afterwards is a consolation.

    def _last_stored_rain_yearly(self) -> tuple[Optional[float], Optional[str]]:
        """Most recent recorded yearly rain, in mm, with its timestamp.

        Stored as tenths of a mm, hence the divide.  The timestamp is the
        point of the whole thing: it tells the caller how much rain could
        have fallen since, which is exactly what a restore would discard.
        """
        db = SessionLocal()
        try:
            from app.models.sensor_reading import SensorReadingModel as S

            row = (
                db.query(S.rain_yearly, S.timestamp)
                .filter(S.rain_yearly.isnot(None))
                .order_by(S.timestamp.desc())
                .first()
            )
            if row is None:
                return None, None
            return row[0] / 10.0, row[1].isoformat()
        finally:
            db.close()

    async def _h_rain_preflight(self, _msg: dict) -> dict[str, Any]:
        """What overwriting the yearly rain total would cost.

        Returns the console's current total, the last one Kanfei recorded,
        and when that was.  The difference between them is rain that fell
        since the last poll — precisely what a naive "restore the last
        value" would throw away.
        """
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if CAP_RAIN_RESET not in drv.capabilities:
            raise RuntimeError(
                f"{drv.station_name} does not support setting the rain total"
            )

        snapshot = await drv.poll()
        console_mm = snapshot.rain_yearly if snapshot else None
        stored_mm, stored_at = self._last_stored_rain_yearly()

        return {
            "console_mm": console_mm,
            "last_stored_mm": stored_mm,
            "last_stored_at": stored_at,
            # Signed: positive means the console has counted rain Kanfei
            # has not recorded yet.
            "difference_mm": (
                None if console_mm is None or stored_mm is None
                else round(console_mm - stored_mm, 2)
            ),
            # The collector determines the click size, and the driver
            # refuses to write without it rather than risk a 2x error.
            "collector_known": bool(
                getattr(getattr(drv, "hw_config", None), "rain_click_inches", None)
            ),
        }

    async def _h_set_yearly_rain(self, msg: dict) -> dict[str, Any]:
        """PUTRAIN — overwrite the console's yearly total.  IRREVERSIBLE.

        Takes millimetres.  The driver converts to clicks using the
        collector this station reported at connect time; a raw click count
        means three different rainfall totals on three different
        collectors, which is why nothing here accepts one.
        """
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if CAP_RAIN_RESET not in drv.capabilities:
            raise RuntimeError(
                f"{drv.station_name} does not support setting the rain total"
            )
        if not hasattr(drv, "async_set_yearly_rain"):
            raise RuntimeError(
                f"{drv.station_name} does not support setting the rain total"
            )

        millimetres = msg.get("millimetres")
        if millimetres is None:
            raise RuntimeError("millimetres is required")

        before = await drv.poll()
        try:
            ok = await drv.async_set_yearly_rain(float(millimetres))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        after = await drv.poll()

        if not ok:
            raise RuntimeError(
                "Station did not accept the rain total; console now reads: "
                f"{after.rain_yearly if after else 'unknown'} mm"
            )

        return {
            "success": ok,
            "before_mm": before.rain_yearly if before else None,
            "after_mm": after.rain_yearly if after else None,
        }

    async def _h_archive_preflight(self, _msg: dict) -> dict[str, Any]:
        """What clearing the console's archive would cost.

        Kanfei has already downloaded records into archive_records, so
        the data is not lost from Kanfei's side — but anything the console
        holds that has NOT been synced goes with the clear.
        """
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if not hasattr(drv, "async_clear_log"):
            raise RuntimeError(
                f"{drv.station_name} does not support clearing its archive"
            )

        db = SessionLocal()
        try:
            from app.models.archive_record import ArchiveRecordModel as A

            total = db.query(A).count()
            latest = (
                db.query(A.record_time)
                .order_by(A.record_time.desc())
                .first()
            )
        finally:
            db.close()

        return {
            "records_in_kanfei": total,
            "latest_synced_at": latest[0].isoformat() if latest and latest[0] else None,
        }

    async def _h_clear_archive(self, _msg: dict) -> dict[str, Any]:
        """CLRLOG — wipe the console's archive memory.  IRREVERSIBLE."""
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if not hasattr(drv, "async_clear_log"):
            raise RuntimeError(
                f"{drv.station_name} does not support clearing its archive"
            )

        ok = await drv.async_clear_log()
        if not ok:
            raise RuntimeError("Station did not accept CLRLOG")
        return {"success": ok}
    async def _h_highs_lows(self, _msg: dict) -> dict[str, Any]:
        """The console's own daily/monthly/yearly extremes (HILOWS).

        Worth having alongside Kanfei's computed extremes rather than
        instead of them.  Ours come from 10-second polls; the console
        samples continuously, so it catches a gust or a spike that fell
        between our polls.  When the two disagree, the disagreement
        bounds what our sampling misses — which is the same class of
        problem as #230, where a poisoned daily maximum survived all day
        before anyone noticed.

        Read-only.  Clearing the console's highs and lows is a separate,
        destructive operation and deliberately not reachable from here.
        """
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if not _supports_hilows(drv):
            raise RuntimeError(
                f"{drv.station_name} does not support highs and lows"
            )

        block = await drv.async_hilows()
        if block is None:
            raise RuntimeError("Station did not return highs and lows")

        # `time` is not JSON-serialisable and the IPC layer encodes with
        # default=str, which would give "14:35:00" — fine, but implicit.
        # Convert here so the wire format is a deliberate choice rather
        # than a side effect of the encoder.
        def _clean(value):
            if isinstance(value, dt_time):
                return value.strftime("%H:%M")
            if isinstance(value, dict):
                return {k: _clean(v) for k, v in value.items()}
            if isinstance(value, list):
                return [_clean(v) for v in value]
            return value

        return {"highs_lows": _clean(asdict(block))}
    # ---- Vantage temperature/humidity calibration ----

    # Maps the wire field name to its EEPROM address.  Deliberately a
    # closed set: write_calibration() refuses anything outside the
    # calibration block, but an explicit allowlist means a typo in a
    # request is a clear error rather than an address computed from user
    # input.
    _VANTAGE_CAL_FIELDS = {
        "inside_temp": "CAL_INSIDE_TEMP",
        "outside_temp": "CAL_OUTSIDE_TEMP",
        "inside_humidity": "CAL_INSIDE_HUM",
        "outside_humidity": "CAL_OUTSIDE_HUM",
    }

    def _require_vantage_cal(self) -> StationDriver:
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if CAP_CALIBRATION_RW not in drv.capabilities:
            raise RuntimeError(
                f"{drv.station_name} does not support calibration offsets"
            )
        # NOT a hasattr check: LinkDriver also has async_read_calibration,
        # but it returns a five-field CalibrationOffsets dataclass in the
        # legacy shape, not the Vantage per-sensor dict.  The two are
        # indistinguishable by attribute presence, which is precisely the
        # trap that made a legacy station look supported here.  Gate on
        # the concrete capability the Vantage driver declares instead.
        if not hasattr(drv, "CALIBRATION_FIELDS"):
            raise RuntimeError(
                f"{drv.station_name} does not support per-sensor "
                "calibration offsets"
            )
        return drv

    async def _h_read_vantage_cal(self, _msg: dict) -> dict[str, Any]:
        """Current temperature/humidity offsets, in the console's units."""
        drv = self._require_vantage_cal()
        offsets = await drv.async_read_calibration()
        if offsets is None:
            raise RuntimeError("Station did not return calibration offsets")
        return {
            "offsets": offsets,
            # Units are not obvious and getting them wrong is a tenfold
            # error: temperature is TENTHS of a degree F.
            "temp_units": "tenths_f",
            "humidity_units": "percent",
        }

    async def _h_write_vantage_cal(self, msg: dict) -> dict[str, Any]:
        """Set one calibration offset, then read every field back.

        One field per call, matching the driver.  The manual's block form
        writes 43 bytes from 0x32, which runs past the calibration block
        and over the graph defaults and alarm thresholds.
        """
        from app.protocol.vantage import eeprom as vantage_eeprom

        drv = self._require_vantage_cal()

        field = msg.get("field")
        offset = msg.get("offset")
        if field is None or offset is None:
            raise RuntimeError("field and offset are both required")
        if field not in self._VANTAGE_CAL_FIELDS:
            # "must be" is what api/station.py::_cal_error routes to 400.
            # An earlier wording here said "unknown calibration field",
            # which matched no rule and surfaced a client error as a 503
            # server fault — the same bug as the offset range message one
            # branch below, which I fixed while leaving this one (Codex,
            # #267 R1).
            raise RuntimeError(
                f"calibration field must be one of "
                + ", ".join(sorted(self._VANTAGE_CAL_FIELDS))
                + f"; got {field!r}"
            )

        addr = getattr(vantage_eeprom, self._VANTAGE_CAL_FIELDS[field])
        before = await drv.async_read_calibration()
        try:
            ok = await drv.async_write_calibration(addr, int(offset))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        after = await drv.async_read_calibration()

        if not ok:
            # Same rule as the barometer write (#252): a failed write must
            # not return normally, and must not claim nothing changed.
            raise RuntimeError(
                "Station did not accept the calibration; "
                f"offsets now read: {after}"
            )

        return {"success": ok, "before": before, "after": after}

    async def _h_clear_vantage_cal(self, _msg: dict) -> dict[str, Any]:
        """CLRCAL — zero every temperature and humidity offset.

        Note this does NOT touch barometer calibration, which lives
        behind BAR= and has its own panel.  Naming it "clear calibration"
        in the UI without that qualifier would imply more than it does.
        """
        drv = self._require_vantage_cal()
        before = await drv.async_read_calibration()
        ok = await drv.async_clear_calibration()
        after = await drv.async_read_calibration()

        if not ok:
            raise RuntimeError(
                f"Station did not accept CLRCAL; offsets now read: {after}"
            )
        return {"success": ok, "before": before, "after": after}
    # ---- Console location (EEPROM lat/lon) ----

    # The console stores signed TENTHS of a degree — ~11 km per step — so
    # its copy can never equal Kanfei's to full precision.  Callers must
    # compare at this resolution or a correctly configured station reports
    # a permanent disagreement.
    LOCATION_RESOLUTION_DEG = 0.1

    def _require_location_rw(self) -> StationDriver:
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if CAP_LOCATION_RW not in drv.capabilities:
            raise RuntimeError(
                f"{drv.station_name} does not support setting its location"
            )
        return drv

    async def _h_read_location(self, _msg: dict) -> dict[str, Any]:
        """The console's own latitude/longitude."""
        drv = self._require_location_rw()
        loc = await drv.async_read_location()
        if loc is None:
            raise RuntimeError("Station did not return its location")
        lat, lon = loc
        return {
            "latitude": lat,
            "longitude": lon,
            "resolution_deg": self.LOCATION_RESOLUTION_DEG,
        }

    async def _h_set_location(self, msg: dict) -> dict[str, Any]:
        """Write latitude/longitude to the console, then read it back.

        The read-back is not decoration.  The console rounds to tenths, so
        what it ends up holding is not what was sent — returning the stored
        value lets the caller show what the station actually has rather
        than echoing the request.

        ``set_location`` issues NEWSETUP, which §IX.7 requires for these
        two fields specifically; without it the write may not take effect.
        """
        drv = self._require_location_rw()

        lat = msg.get("latitude")
        lon = msg.get("longitude")
        if lat is None or lon is None:
            raise RuntimeError("latitude and longitude are both required")

        before = await drv.async_read_location()
        try:
            ok = await drv.async_set_location(float(lat), float(lon))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc

        after = await drv.async_read_location()

        def _pair(loc) -> Optional[dict]:
            if loc is None:
                return None
            return {"latitude": loc[0], "longitude": loc[1]}

        if not ok:
            # Same rule as the barometer write (#252): a command that did
            # not take must not return normally, and the message must not
            # claim the station is unchanged — report what it now reads.
            raise RuntimeError(
                "Station did not accept the location "
                f"(NEWSETUP not acknowledged); station now reads: {_pair(after)}"
            )

        return {"success": ok, "before": _pair(before), "after": _pair(after)}

    def _require_rain_season_rw(self) -> StationDriver:
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if CAP_RAIN_SEASON_RW not in drv.capabilities:
            raise RuntimeError(
                f"{drv.station_name} does not support setting the "
                "yearly-rain-reset month"
            )
        return drv

    async def _h_read_rain_season(self, _msg: dict) -> dict[str, Any]:
        """Read the console's yearly-rain-reset month (RAIN_YEAR_START)."""
        drv = self._require_rain_season_rw()
        month = await drv.async_read_rain_year_start()
        if month is None:
            raise RuntimeError(
                "Station did not return a legal rain-year-start month"
            )
        return {"month": month}

    async def _h_set_rain_season(self, msg: dict) -> dict[str, Any]:
        """Set the console's yearly-rain-reset month, then read it back.

        Success requires BOTH an ACK from the EEBWR AND a matching value
        on the read-back.  A bare ACK is not enough — #252 established
        (on the barometer BAR= path) that the console can NAK, ACK-then-
        drop, or ACK-then-write-a-different-value, and the operator has
        to be told which of those actually happened.  So the contract
        here mirrors the barometer write: return normally only when the
        register reads exactly the requested month; otherwise raise.
        """
        drv = self._require_rain_season_rw()

        month = msg.get("month")
        if month is None:
            raise RuntimeError("month is required")

        try:
            month_int = int(month)
        except (TypeError, ValueError):
            raise RuntimeError(
                f"month must be an integer 1-12 (got {month!r})"
            )

        before = await drv.async_read_rain_year_start()
        try:
            ok = await drv.async_set_rain_year_start(month_int)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        after = await drv.async_read_rain_year_start()

        if not ok:
            raise RuntimeError(
                "Station did not accept the rain-year-start month; "
                f"register now reads: {after}"
            )

        # ACK is not enough — verify the register actually holds what we
        # asked for.  Three shapes fail here: read-back returned None
        # (garbage register value or EEBRD failure), read-back matches the
        # BEFORE value (write silently dropped), or read-back is some
        # OTHER month (write went to the wrong address, or a concurrent
        # write on the console clobbered ours).  All three are the same
        # class of "silent no-op" bug and get the same shape of error.
        if after != month_int:
            raise RuntimeError(
                "Station acknowledged the write but the register does "
                f"not reflect it — requested {month_int}, reads {after}"
            )

        return {"success": ok, "before": before, "after": after}

    async def _h_signal_quality(self, _msg: dict) -> dict[str, Any]:
        """Console reception diagnostics — RXCHECK plus the heard-Tx list.

        This is the diagnostic for the failure that has cost the most time
        on this project: a transmitter dropping out, its dashed sentinel
        being stored as a real reading, and the poisoned daily maximum
        then being published for the rest of the day (#230).  Until now
        the only symptom was the data going strange hours later; these
        counters name the cause while it is happening.

        Gated on the value being reachable rather than on driver type,
        per #220 / #234 — any driver growing an ``async_rxcheck`` gets
        this for free.
        """
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if not _supports_signal_quality(drv):
            raise RuntimeError(
                f"{drv.station_name} does not support reception diagnostics"
            )

        stats = await drv.async_rxcheck()
        if stats is None:
            raise RuntimeError("Station did not return reception diagnostics")

        # RECEIVERS is a separate command and a Vue legitimately answers
        # with an empty list, so a failure here must not sink the whole
        # response — the RXCHECK counters are the load-bearing part.
        receivers: Optional[list[int]] = None
        if hasattr(drv, "async_receivers"):
            try:
                receivers = await drv.async_receivers()
            except Exception as exc:
                logger.warning("RECEIVERS failed (reporting RXCHECK only): %s", exc)

        return {**stats, "receivers": receivers}

    async def _h_radio_state(self, _msg: dict) -> dict[str, Any]:
        """Vantage OPMODE — radio state and per-unit crystal cal.

        Undocumented Davis command, read-only, safe on Vue fw 2.12 and
        fw 4.33 (see `reference/vantage_fw433_wire_audit.md` §N3).
        Gated on the driver having ``async_read_radio_state`` — legacy
        stations do not, so this returns a 501-shaped error there via
        the same shape as `_h_signal_quality`.
        """
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if not hasattr(drv, "async_read_radio_state"):
            raise RuntimeError(
                f"{drv.station_name} does not support radio-state diagnostics"
            )
        state = await drv.async_read_radio_state()
        if state is None:
            raise RuntimeError("Station did not return a radio-state response")
        return state

    async def _h_sync_station_time(self, _msg: dict) -> dict[str, Any]:
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if not hasattr(drv, "async_write_station_time"):
            raise RuntimeError(
                f"{drv.station_name} does not support setting the station clock"
            )
        now = datetime.now()
        ok = await drv.async_write_station_time(now)
        return {"success": ok, "synced_to": now.strftime("%H:%M:%S %m/%d/%Y")}

    # Config operations, and the driver methods that implement them.  Used
    # to infer support when a driver has not declared the capability flag.
    _CONFIG_OPS: dict[str, tuple[str, tuple[str, ...]]] = {
        CAP_ARCHIVE_PERIOD_RW: (
            "archive_period",
            ("async_set_archive_period", "async_read_archive_period"),
        ),
        CAP_SAMPLE_PERIOD_RW: (
            "sample_period",
            ("async_set_sample_period", "async_read_sample_period"),
        ),
        CAP_CALIBRATION_RW: (
            "calibration",
            ("async_write_calibration", "async_read_calibration"),
        ),
    }

    def _driver_caps(self) -> set[str]:
        """Config capabilities of the connected driver.

        Prefers the driver's declared `capabilities`, but falls back to
        checking for the implementing methods.  A driver that predates the
        CAP_*_RW constants (or a test double) still works rather than
        having every setting rejected as unsupported.
        """
        drv = self.driver
        if drv is None or not drv.connected:
            return set()

        try:
            declared = set(drv.capabilities)
        except Exception:          # pragma: no cover — defensive
            declared = set()

        caps: set[str] = set()
        for cap, (_field, methods) in self._CONFIG_OPS.items():
            if cap in declared or all(hasattr(drv, m) for m in methods):
                caps.add(cap)
        # Preserve any other declared flags (archive_sync, hilows, ...).
        return caps | {c for c in declared if isinstance(c, str)}

    async def _h_read_config(self, _msg: dict) -> dict[str, Any]:
        """Report the settings this station supports.

        Previously gated on isinstance(driver, LinkDriver), which made the
        whole settings panel dead on Vantage stations (#219).  Now driven by
        declared capabilities, and the response says which fields the
        station actually supports so the UI can hide the rest instead of
        offering controls that do nothing.
        """
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")

        caps = self._driver_caps()
        link = self._link

        archive_period = None
        if CAP_ARCHIVE_PERIOD_RW in caps:
            archive_period = self._archive_period
            if archive_period is None and hasattr(drv, "async_read_archive_period"):
                archive_period = await drv.async_read_archive_period()

        sample_period = self._sample_period if CAP_SAMPLE_PERIOD_RW in caps else None

        calibration = None
        if CAP_CALIBRATION_RW in caps and link is not None:
            # The calibration block is still LinkDriver-shaped (five legacy
            # fields).  Vantage calibration uses different addresses and a
            # different write procedure (#214), so it is reported as
            # unsupported here rather than mapped onto a shape that does not
            # fit — see "supported" below.
            cal = link.calibration
            calibration = {
                "inside_temp": cal.inside_temp,
                "outside_temp": cal.outside_temp,
                "barometer": cal.barometer,
                "outside_humidity": cal.outside_hum,
                "rain_cal": cal.rain_cal,
            }

        return {
            "archive_period": archive_period,
            "sample_period": sample_period,
            "calibration": calibration,
            "supported": {
                "archive_period": CAP_ARCHIVE_PERIOD_RW in caps,
                "sample_period": CAP_SAMPLE_PERIOD_RW in caps,
                "calibration": calibration is not None,
                # Reported from the capability rather than from a value
                # being non-None like `calibration` above: barometer
                # calibration has no readable block in this response to
                # sniff, and asking the console would cost a serial round
                # trip to answer a question the daemon already holds.
                "barometer_cal": CAP_BAROMETER_CAL in caps,
                # PUTRAIN + CLRLOG.  Both need the Vantage-shaped
                # driver methods, not just the coarse rain-reset
                # capability that legacy also advertises.
                "console_data_ops": (
                    CAP_RAIN_RESET in caps
                    and hasattr(self.driver, "async_set_yearly_rain")
                    and hasattr(self.driver, "async_clear_log")
                ),
                "highs_lows": _supports_hilows(self.driver),
                "signal_quality": _supports_signal_quality(self.driver),
                # Per-sensor offsets via CALED/CALFIX.  Distinct from
                # "calibration" above, which is the legacy five-field
                # block and is false on a Vantage, and from
                # "barometer_cal", which is BAR= — a different
                # mechanism again.  Three separate things.
                "sensor_calibration": (
                    CAP_CALIBRATION_RW in caps
                    and hasattr(self.driver, "CALIBRATION_FIELDS")
                ),
                "location": CAP_LOCATION_RW in caps,
                "rain_season": CAP_RAIN_SEASON_RW in caps,
            },
        }

    async def _h_write_config(self, msg: dict) -> dict[str, Any]:
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")

        caps = self._driver_caps()
        link = self._link
        results: dict[str, str] = {}

        # Reject up front anything this station cannot do, with a distinct
        # result value.  "unsupported" is not "failed": one means the
        # station has no such setting, the other means the write was tried
        # and did not take.  Collapsing them is how #219 looked like a
        # generic malfunction rather than a missing feature.
        for field, cap in (
            ("archive_period", CAP_ARCHIVE_PERIOD_RW),
            ("sample_period", CAP_SAMPLE_PERIOD_RW),
            ("calibration", CAP_CALIBRATION_RW),
        ):
            if msg.get(field) is not None and cap not in caps:
                results[field] = "unsupported"
                logger.info(
                    "write_config: %s not supported by %s",
                    field, drv.station_name,
                )

        # Calibration additionally needs the legacy register layout; the
        # Vantage path has different addresses and a CALED/CALFIX write
        # sequence (#214) that this handler does not yet speak.
        if msg.get("calibration") is not None and link is None:
            results["calibration"] = "unsupported"
        # Pull current canonical state up front; we'll merge successful writes
        # back in below and persist a single updated row at the end so the
        # daemon's source-of-truth stays in sync with the link (issue #147).
        canonical = self._load_canonical_wl_config() or {}
        canonical.setdefault("calibration", {})
        canonical_changed = False

        # Each branch follows the same shape: write, then read back, and
        # only declare success (and update self-cache + canonical) when the
        # readback matches the requested value.  Codex review on PR #148:
        # an ACK alone doesn't guarantee the register actually took the
        # change, so trusting ACK lets cache and canonical drift away from
        # the link's true state silently.  A mismatch is "failed" — the
        # canonical row stays at the previous value, and the daemon's
        # cached state is set to whatever the link is actually reporting.
        if msg.get("archive_period") is not None and "archive_period" not in results:
            want = msg["archive_period"]
            # Route to whichever driver is connected — LinkDriver (SAP) and
            # VantageDriver (SETPER) both expose this pair.  Verifying by
            # read-back rather than trusting the ACK is what caught SETPER
            # silently not applying on some consoles.
            try:
                ack = await drv.async_set_archive_period(want)
            except ValueError as exc:
                # Driver rejected an illegal period before touching the
                # hardware (Davis honours only {1,5,10,15,30,60,120}).
                logger.warning("archive_period rejected: %s", exc)
                results["archive_period"] = "invalid"
                ack = False
            if ack:
                actual = await drv.async_read_archive_period()
                if actual == want:
                    self._archive_period = actual
                    canonical["archive_period"] = actual
                    canonical_changed = True
                    results["archive_period"] = "ok"
                else:
                    logger.warning(
                        "archive period ACKed but station still reports %s (wanted %s)",
                        actual, want,
                    )
                    if actual is not None:
                        self._archive_period = actual
                    results["archive_period"] = "failed"
            elif results.get("archive_period") != "invalid":
                results["archive_period"] = "failed"

        if msg.get("sample_period") is not None and "sample_period" not in results:
            want = msg["sample_period"]
            ack = await link.async_set_sample_period(want)
            if ack:
                actual = await link.async_read_sample_period()
                if actual == want:
                    self._sample_period = actual
                    canonical["sample_period"] = actual
                    canonical_changed = True
                    results["sample_period"] = "ok"
                else:
                    logger.warning(
                        "SSP ACKed but link still reports %s (wanted %s)",
                        actual, want,
                    )
                    if actual is not None:
                        self._sample_period = actual
                    results["sample_period"] = "failed"
            else:
                results["sample_period"] = "failed"

        if msg.get("calibration") is not None and "calibration" not in results:
            cal = msg["calibration"]
            offsets = CalibrationOffsets(
                inside_temp=cal["inside_temp"],
                outside_temp=cal["outside_temp"],
                barometer=cal["barometer"],
                outside_hum=cal["outside_humidity"],
                rain_cal=cal["rain_cal"],
            )
            ack = await link.async_write_calibration(offsets)
            if ack:
                fresh = await link.async_read_calibration()
                if fresh == offsets:
                    canonical["calibration"] = {
                        "inside_temp": cal["inside_temp"],
                        "outside_temp": cal["outside_temp"],
                        "barometer": cal["barometer"],
                        "outside_humidity": cal["outside_humidity"],
                        "rain_cal": cal["rain_cal"],
                    }
                    canonical_changed = True
                    results["calibration"] = "ok"
                else:
                    logger.warning(
                        "WWR-cal ACKed but readback differs: wanted=%s, got=%s",
                        offsets, fresh,
                    )
                    results["calibration"] = "failed"
            else:
                results["calibration"] = "failed"

        if canonical_changed:
            self._save_canonical_wl_config(canonical)

        return {"results": results}

    async def _clear_rain(self, which: str) -> dict[str, Any]:
        """Clear a rain accumulator on whichever driver is connected.

        Was LinkDriver-gated, so the rain-clear buttons did nothing on
        Vantage stations even though the protocol supports it — CLRVAR 13
        (daily) and CLRVAR 17 (yearly), manual section IX.6.  I originally
        recorded this as "unsupported by the protocol" in #219 on the
        strength of a hasattr() check, which only ever answered "did we
        implement it".  See #221.
        """
        method = f"async_clear_rain_{which}"
        drv = self.driver
        if drv is None or not drv.connected:
            raise RuntimeError("Not connected")
        if not hasattr(drv, method):
            raise RuntimeError(
                f"{drv.station_name} does not support clearing {which} rain"
            )
        ok = await getattr(drv, method)()
        if ok:
            await self._refresh_after_rain_clear()
        return {"success": ok}

    async def _h_clear_rain_daily(self, _msg: dict) -> dict[str, Any]:
        return await self._clear_rain("daily")

    async def _h_clear_rain_yearly(self, _msg: dict) -> dict[str, Any]:
        return await self._clear_rain("yearly")

    async def _refresh_after_rain_clear(self) -> None:
        """Reset poller rain cache and force an immediate poll so the
        zeroed value propagates to the DB and WebSocket clients."""
        if self.poller:
            self.poller._last_rain_daily = None
            self.poller._last_rain_tip_time = None
            self.poller._rain_rate_in_per_hr = 0.0
            try:
                snapshot = await self.driver.poll()
                if snapshot is not None:
                    await self.poller._process_reading(snapshot)
            except Exception as e:
                logger.warning("Post-clear refresh poll failed: %s", e)

    async def _h_force_archive(self, _msg: dict) -> dict[str, Any]:
        link = self._link
        if not link or not link.connected:
            raise RuntimeError("Not connected (or driver does not support archive force)")
        ok = await link.async_force_archive()
        records_synced = 0
        if ok:
            try:
                records_synced = await async_sync_archive(link)
            except Exception as exc:
                logger.warning("Post-force archive sync failed: %s", exc)
        return {"success": ok, "records_synced": records_synced}

    # --- Public-relay ingest (issue #336 Phase 2) ---
    #
    # The HTTP ingest endpoints on the droplet forward pushed data here
    # via IPC.  Both handlers are defensive against being called when
    # the current driver is not ``PublicRelayDriver``: the HTTP layer's
    # write-block middleware only lets these paths through in public
    # mode, but the daemon should refuse independently so a mis-routed
    # IPC never reaches an unrelated driver.

    def _require_public_relay(self):
        """Return the driver iff it's a ``PublicRelayDriver``.

        Raises ``RuntimeError`` otherwise — surfaced by the IPC server
        as an error response the HTTP handler maps to HTTP 400.
        """
        from app.protocol.public_relay.driver import PublicRelayDriver

        drv = self.driver
        if drv is None:
            raise RuntimeError("Not connected")
        if not isinstance(drv, PublicRelayDriver):
            raise RuntimeError(
                "ingest endpoints are only available when "
                "station_driver_type == 'public_relay'"
            )
        return drv

    async def _h_ingest_reading(self, msg: dict) -> dict[str, Any]:
        """Buffer a pushed sensor snapshot into the PublicRelayDriver.

        Wire schema is a SensorSnapshot mirror: keys align 1:1 with the
        dataclass fields, all optional, unknown keys ignored so a Phase 3
        relay running ahead of the droplet's Kanfei version does not
        break the ingest.
        """
        from dataclasses import fields
        from app.protocol.base import SensorSnapshot

        drv = self._require_public_relay()
        snapshot_dict = msg.get("snapshot") or {}
        if not isinstance(snapshot_dict, dict):
            raise RuntimeError("snapshot must be a JSON object")

        allowed = {f.name for f in fields(SensorSnapshot)}
        cleaned = {k: v for k, v in snapshot_dict.items() if k in allowed}
        snap = SensorSnapshot(**cleaned)
        drv.push_snapshot(snap)
        return {"success": True}

    async def _h_ingest_config(self, msg: dict) -> dict[str, Any]:
        """Push upstream identity (station_name, firmware, capabilities)
        into the driver so the droplet's Station Status tile can render
        the real upstream station rather than the bare 'Public Relay'."""
        drv = self._require_public_relay()
        config = msg.get("config") or {}
        if not isinstance(config, dict):
            raise RuntimeError("config must be a JSON object")
        drv.push_config(config)
        self._adopt_upstream_timezone(config.get("station_timezone"))
        return {"success": True}

    def _adopt_upstream_timezone(self, tz_name: Any) -> None:
        """Store the source station's timezone as this relay's own.

        The relay runs its own midnight rain reset and day-keyed queries;
        they must roll at the source's midnight, not the droplet's host
        clock.  A change wakes the midnight loop to reschedule in the new
        zone; it does not run the reset pending in the old one.
        """
        if not isinstance(tz_name, str) or not tz_name:
            return
        try:
            ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning("Ignoring unknown upstream station_timezone %r", tz_name)
            return
        db = SessionLocal()
        try:
            row = db.query(StationConfigModel).filter_by(key="station_timezone").first()
            if row is not None and row.value == tz_name:
                return
            if row is None:
                db.add(StationConfigModel(
                    key="station_timezone",
                    value=tz_name,
                    updated_at=datetime.now(timezone.utc),
                ))
            else:
                row.value = tz_name
                row.updated_at = datetime.now(timezone.utc)
            db.commit()
            logger.info("Adopted upstream station_timezone %s", tz_name)
        finally:
            db.close()
        self._tz_changed.set()


# --------------- Entry point ---------------

def main() -> None:
    # Shared setup — quietens httpx/httpcore (which log full request URLs,
    # credentials included) and installs the redaction filter.  This daemon
    # previously called basicConfig() directly and leaked Weather Underground
    # credentials into the systemd journal on every upload (#206).
    configure_logging(level=logging.INFO)
    daemon = LoggerDaemon()
    try:
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
