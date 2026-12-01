"""Data update coordinator with persistence for Nissan Leaf OBD BLE."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import time
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import async_last_service_info
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_GENERATION,
    CONF_NOMINAL_AH,
    CONF_STALE_ADVERTISEMENT_SECONDS,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_FAST_POLL,
    DEFAULT_FETCH_TIMEOUT,
    DEFAULT_MANUAL_CONNECT_TIMEOUT,
    DEFAULT_NOMINAL_AH,
    DEFAULT_SLOW_POLL,
    DEFAULT_STALE_ADVERTISEMENT_SECONDS,
    DEFAULT_XS_POLL,
    DOMAIN,
    GENERATION_AUTO,
    MIN_POLL_INTERVAL,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .generations import get_extra_commands_for_generation
from .py_nissan_leaf_obd_ble import NissanLeafObdBleApiClient

_LOGGER = logging.getLogger(__name__)

class NissanLeafCoordinator(DataUpdateCoordinator):
    """Coordinator that fetches OBD data and persists it across HA restarts."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_FAST_POLL),
            always_update=True,
        )

        self._address: str = entry.data[CONF_ADDRESS]
        self._generation: str = entry.data.get(CONF_GENERATION, GENERATION_AUTO)
        self.api = api
        self._api_address: str | None = None
        self._consecutive_failures = 0
        # Set by the refresh button so DEBUG logs can tell a manual refresh
        # apart from a scheduled poll when the adapter is asleep.
        self._manual_refresh = False
        # Where the current refresh came from: manual / scheduled / reappeared.
        self._refresh_source: str | None = None

        # The in-flight BLE poll is tracked so an "adapter unavailable"
        # callback can cancel it instead of letting it hang until the fetch
        # timeout and then raising UpdateFailed.
        self._inflight_poll: asyncio.Task | None = None
        self._poll_cancelled_by_unavailable = False
        # Set by the API client once the ELM327 link is actually up.  A
        # timeout before this point means the adapter never became reachable,
        # not that an OBD query failed.  The event also restarts the timeout
        # clock so queries get their own full budget (see _async_update_data).
        self._poll_link_connected = False
        self._poll_link_event: asyncio.Event | None = None

        # Seeded from HA's advertisement history and updated by the Bluetooth
        # callback in __init__.py.  None means there is no history at all; in
        # that case a connection is still allowed so a cold start can recover.
        self.last_advertisement: float | None = None
        self._waiting_for_advertisement = False

        # Diagnostic status exposed by the status sensor.  Keep this additive:
        # existing sensor/button unique IDs and entity identities are untouched.
        self.status = "idle"
        self.status_attributes: dict[str, Any] = {
            "source": None,
            "last_fetched_values": 0,
            "last_advertisement_age_s": None,
            "last_success": None,
            "last_error": None,
            "cached_values": 0,
            "consecutive_failures": 0,
            "next_poll_in_s": None,
            "update_interval_s": DEFAULT_FAST_POLL,
            "stale_advertisement_seconds": DEFAULT_STALE_ADVERTISEMENT_SECONDS,
            # BLE signal diagnostics.  A weak RSSI (-85 dBm or worse) makes
            # connections slow and intermittent even though HA still reports
            # the adapter as present.
            "adapter_name": None,
            "adapter_rssi": None,
            "adapter_source": None,
        }

        # Persistent cache — populated from storage before the first poll so
        # sensors immediately reflect the last known values after a restart.
        self._cache_data: dict[str, Any] = {}

        # Per-entry storage file so multiple Leaf devices stay independent.
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry.entry_id}"
        )

        # Get nominal battery capacity for SOH calculation
        options = entry.options or {}
        self._nominal_ah: float = options.get(CONF_NOMINAL_AH, DEFAULT_NOMINAL_AH)

        # Generation-specific extra_commands (e.g. ZE0 LBC decoder override, SOH)
        self._generation_extra_commands: dict = get_extra_commands_for_generation(
            self._generation, nominal_ah=self._nominal_ah
        )

        self._options: dict = {}
        self.options = entry.options or {}  # triggers the setter

    # ------------------------------------------------------------------
    # Options property — reconfigured live when the user adjusts settings
    # ------------------------------------------------------------------

    @property
    def options(self) -> dict:
        """Current configuration options."""
        return self._options

    @options.setter
    def options(self, value: dict) -> None:
        """Apply new options and recalculate poll intervals and decoders.
        
        When nominal_ah (battery capacity) changes, rebuild the LBC decoder
        so SOH calculations use the new value.
        """
        self._options = value
        # Clamp polling intervals to a sane floor.  Every poll wakes the car's
        # OBD bus and clicks its relays, so a very short interval (a stale
        # option or a hand-edited config entry) must not be able to hammer
        # the adapter.
        self._fast_poll = max(
            MIN_POLL_INTERVAL, int(value.get("fast_poll", DEFAULT_FAST_POLL))
        )
        self._slow_poll = max(
            MIN_POLL_INTERVAL, int(value.get("slow_poll", DEFAULT_SLOW_POLL))
        )
        self._xs_poll = max(
            MIN_POLL_INTERVAL, int(value.get("xs_poll", DEFAULT_XS_POLL))
        )
        self._fetch_timeout = max(
            1.0, float(value.get("fetch_timeout", DEFAULT_FETCH_TIMEOUT))
        )
        # Separate budget for merely getting the dongle connected.  It can be
        # overridden in the config entry options without a UI change.
        self._connect_timeout = max(
            1.0, float(value.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT))
        )
        # A manual refresh gets its own, shorter budget because it must not
        # hang the UI for the full scheduled-poll timeout when the adapter is
        # not currently connectable.
        self._manual_connect_timeout = max(
            5.0,
            float(
                value.get(
                    "manual_connect_timeout", DEFAULT_MANUAL_CONNECT_TIMEOUT
                )
            ),
        )
        # A sleeping IOS-Vlink cannot be woken by a BLE connection.  After
        # this many seconds without a fresh advertisement we keep the cache
        # quietly instead of trying to connect (and raising UpdateFailed).
        self._stale_advertisement_seconds = max(
            MIN_POLL_INTERVAL,
            int(
                value.get(
                    CONF_STALE_ADVERTISEMENT_SECONDS,
                    DEFAULT_STALE_ADVERTISEMENT_SECONDS,
                )
            ),
        )
        self.status_attributes["stale_advertisement_seconds"] = (
            self._stale_advertisement_seconds
        )

        # Rebuild decoders if nominal_ah changed
        new_nominal_ah = value.get(CONF_NOMINAL_AH, DEFAULT_NOMINAL_AH)
        if new_nominal_ah != self._nominal_ah:
            _LOGGER.info(
                "Battery nominal Ah changed from %.2f to %.2f — rebuilding decoders",
                self._nominal_ah, new_nominal_ah
            )
            self._nominal_ah = new_nominal_ah
            self._generation_extra_commands: dict = get_extra_commands_for_generation(
                self._generation, nominal_ah=self._nominal_ah
            )

    # ------------------------------------------------------------------
    # Public helpers used by other modules (e.g. the refresh button and the
    # Bluetooth advertisement throttle).
    # ------------------------------------------------------------------

    @property
    def cached_data(self) -> dict[str, Any]:
        """Return a copy of the last known sensor values."""
        return dict(self._cache_data)

    @property
    def fast_poll(self) -> int:
        """Return the configured fast polling interval in seconds."""
        return self._fast_poll

    @property
    def slow_poll(self) -> int:
        """Return the configured slow polling interval in seconds."""
        return self._slow_poll

    @property
    def xs_poll(self) -> int:
        """Return the configured extra-slow polling interval in seconds."""
        return self._xs_poll

    @property
    def stale_advertisement_seconds(self) -> int:
        """Return the configured sleep-detection threshold in seconds."""
        return self._stale_advertisement_seconds

    def _record_failure(self) -> None:
        """Track failed polls, forgetting the API client after repeated ones.

        The API client holds the BLEDevice object.  After several failures
        that object can be stale, so drop it and let the next poll re-resolve
        the adapter from Home Assistant's Bluetooth scanner.
        """
        self._consecutive_failures += 1
        if self._consecutive_failures == 3:
            _LOGGER.warning(
                "OBD adapter %s failed 3 polls in a row; forcing a fresh "
                "BLE connection on the next attempt",
                self._address,
            )
            self.api = None
            self._api_address = None

    async def async_refresh_manual(self) -> None:
        """Request a refresh from the refresh button and tag it for DEBUG logs.

        A manual refresh is an explicit user action, so it must be able to try
        the adapter even after a timeout parked the coordinator on
        ``waiting_for_advertisement``.  Scheduled polls still honour the sleep
        detection; the reachability check below still prevents a pointless BLE
        attempt when the dongle really is out of range.
        """
        self._manual_refresh = True
        self._refresh_source = "manual"
        self._waiting_for_advertisement = False
        self._set_status("polling", source="manual")
        await self.async_request_refresh()

    @property
    def advertisement_age(self) -> float | None:
        """Return seconds since the last BLE advertisement, or None if unseen."""
        if self.last_advertisement is None:
            return None
        return max(0.0, time.monotonic() - self.last_advertisement)

    def refresh_advertisement_timestamp(self) -> float | None:
        """Refresh the last-seen time from HA's raw Bluetooth advertisement.

        The callback in __init__.py normally keeps ``last_advertisement``
        current, but ``BluetoothServiceInfoBleak.time`` is the authoritative
        timestamp of the raw packet and also covers advertisements received
        before the callback was registered.  Both timestamps use the monotonic
        clock, so the newer one is simply the larger value.

        connectable=False matches all advertisements; connectable=True would
        filter out passive ones that Bermuda/HA can still see.
        """
        info = async_last_service_info(
            self.hass, self._address.upper(), connectable=False
        )
        if info is not None and (
            self.last_advertisement is None or info.time > self.last_advertisement
        ):
            self.last_advertisement = info.time
        return self.advertisement_age

    def _signal_diagnostics(self) -> dict[str, Any]:
        """Return name/RSSI/source from the latest raw advertisement.

        HA's ``BLEDevice`` does not populate ``rssi``, so reading it from the
        device object always yields None.  The
        ``BluetoothServiceInfoBleak`` record is the authoritative source, and
        it also covers passive advertisements that are not connectable right
        now.
        """
        info = async_last_service_info(
            self.hass, self._address.upper(), connectable=False
        )
        if info is None:
            info = async_last_service_info(
                self.hass, self._address.upper(), connectable=True
            )
        if info is None:
            return {
                "adapter_name": self.status_attributes.get("adapter_name"),
                "adapter_rssi": None,
                "adapter_source": None,
            }

        advertisement = info.advertisement
        rssi = getattr(info, "rssi", None)
        if rssi is None:
            rssi = getattr(advertisement, "rssi", None)
        name = getattr(info, "name", None) or getattr(
            advertisement, "local_name", None
        )
        # BlueZ substitutes the MAC address as the device name when no local
        # name is present.  Treat that as "no name" so the previous IOS-Vlink
        # label is not replaced by the address between scan responses.
        if name is not None and name.upper() == getattr(
            info, "address", self._address
        ).upper():
            name = None
        return {
            # Keep the last meaningful name instead of blanking it when a
            # scan response (which carries the local name) is missed.
            "adapter_name": name or self.status_attributes.get("adapter_name"),
            "adapter_rssi": rssi,
            "adapter_source": getattr(info, "source", None),
        }

    def note_advertisement(self, now: float | None = None) -> bool:
        """Record a fresh advertisement; return True if a poll was pending.

        The callback in __init__.py calls this before its own throttle so even
        a throttled advertisement refreshes the "last seen" timestamp.  When
        the coordinator previously decided the dongle was asleep it returns
        True, which forces an immediate poll on the first new advertisement.
        """
        was_waiting = self._waiting_for_advertisement
        self.last_advertisement = time.monotonic() if now is None else now
        self._waiting_for_advertisement = False
        return was_waiting

    @callback
    def async_cancel_inflight_poll(self) -> None:
        """Cancel a BLE poll that is hanging while the adapter disappeared.

        Called from the Bluetooth "unavailable" callback.  Without this the
        poll keeps waiting inside bleak_retry_connector for the adapter to
        reappear and only fails when the 90 s fetch timeout expires, which
        used to mark every entity unavailable.
        """
        task = self._inflight_poll
        if task is None or task.done():
            return
        self._poll_cancelled_by_unavailable = True
        _LOGGER.debug(
            "OBD adapter %s disappeared during a poll; cancelling the pending "
            "BLE connection",
            self._address,
        )
        task.cancel()

    @staticmethod
    def _is_unreachable_error(err: BaseException) -> bool:
        """Distinguish BLE reachability failures from genuine OBD errors.

        HA may keep a dongle in its "connectable history" even when no scanner
        currently sees it.  bleak_retry_connector then reports there is no
        slot / no backend for the address and waits for reappearance.  Those
        are absence of the device, not a failed OBD query, so they must not
        make HA mark the entities unavailable.  Both __cause__ and __context__
        are walked because asyncio.wait_for wraps the original BleakError in
        a TimeoutError via CancelledError.
        """
        tokens = (
            "no backend with an available connection slot",
            "no connection slots",
            "out of connection slots",
            "no scanner currently has it in its discovered devices",
            "never seen by any scanner",
            "wait_for_device_to_reappear",
            "device not found",
            "connection aborted",
            "failed to connect after",
        )
        seen: set[int] = set()
        pending: list[BaseException] = [err]
        while pending:
            current = pending.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            if any(token in str(current).lower() for token in tokens):
                return True
            for related in (current.__cause__, current.__context__):
                if related is not None:
                    pending.append(related)
        return False

    def _wait_for_advertisement(
        self, source: str, age: float | None, last_error: str | None = None
    ) -> dict[str, Any]:
        """Return cached values and open no BLE connection until a new ad."""
        self.update_interval = timedelta(seconds=self._xs_poll)
        self._waiting_for_advertisement = True
        self._set_status(
            "waiting_for_advertisement",
            source=source,
            last_advertisement_age_s=None if age is None else round(age, 1),
            last_error=last_error,
            cached_values=len(self._cache_data),
            consecutive_failures=self._consecutive_failures,
            next_poll_in_s=self._xs_poll,
            update_interval_s=self._xs_poll,
        )
        return dict(self._cache_data)

    def _keep_cache_after_unreachable(
        self, message: str, source: str, age: float | None
    ) -> dict[str, Any]:
        """Treat a reachability failure as absence, not as a sensor error."""
        self._record_failure()
        _LOGGER.info(
            "OBD adapter %s unreachable (%s); keeping %d cached values and "
            "waiting for a new advertisement (source=%s)",
            self._address,
            message,
            len(self._cache_data),
            source,
        )
        return self._wait_for_advertisement(source, age, message)

    # ------------------------------------------------------------------
    # Diagnostic status (consumed by the status sensor)
    # ------------------------------------------------------------------

    def _set_status(self, status: str, **attributes: Any) -> None:
        """Update the diagnostic status and notify listening entities."""
        self.status = status
        self.status_attributes.update(attributes)
        self.async_update_listeners()

    def _on_link_status(self, status: str) -> None:
        """Receive 'connected'/'fetching' updates from the API client."""
        if status in ("connected", "fetching"):
            self._poll_link_connected = True
            if self._poll_link_event is not None:
                self._poll_link_event.set()
        self._set_status(status, source=self.status_attributes.get("source"))

    async def async_refresh_reappeared(self) -> None:
        """Request a poll triggered by an advertisement after an absence."""
        self._refresh_source = "reappeared"
        self._set_status("polling", source="reappeared")
        await self.async_request_refresh()

    def async_set_waiting_for_advertisement(self) -> None:
        """Mark that scheduled polls wait until a new advertisement."""
        # note_advertisement() clears this on the next real packet.  A manual
        # refresh also clears it, so the user can retry without waiting for a
        # timer/ advertisement callback that may never arrive.
        self._waiting_for_advertisement = True
        self._set_status(
            "waiting_for_advertisement",
            cached_values=len(self._cache_data),
            consecutive_failures=self._consecutive_failures,
            next_poll_in_s=self._xs_poll,
            update_interval_s=self._xs_poll,
        )

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def async_load_persistent_data(self) -> None:
        """Load last-known sensor values from HA storage.

        Call this once during entry setup, before the first refresh.  The
        loaded data is used as the initial coordinator.data so that sensors
        are not 'unknown' while the car is away from home.
        """
        stored = await self._store.async_load()
        if stored and isinstance(stored, dict):
            # Clean up any legacy corrupted odometer reading (e.g. 0 km)
            if stored.get("odometer") == 0:
                stored.pop("odometer", None)
            self._cache_data = stored
            _LOGGER.debug(
                "Loaded %d persisted sensor values for %s",
                len(stored),
                self._address,
            )

    async def _async_save_cache(self) -> None:
        """Persist the current cache to storage."""
        try:
            await self._store.async_save(self._cache_data)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Failed to persist sensor cache: %s", err)

    # ------------------------------------------------------------------
    # Data fetch
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch fresh data from the OBD adapter.

        Returns the merged cache (persisted + live) so sensors always display
        a value.  New data from the car updates and re-saves the cache.  When
        the adapter is out of range, or has gone to sleep (no fresh BLE
        advertisement), the previous values are returned without touching
        BLE.  A manual refresh overrides the sleep wait once, because the user
        may know the adapter is reachable even when HA has not seen a new
        advertisement.  Only a genuine connection/poll failure raises
        UpdateFailed so HA marks the entities unavailable instead of silently
        showing stale values.
        """
        manual = self._manual_refresh
        self._manual_refresh = False
        source = self._refresh_source or ("manual" if manual else "scheduled")
        self._refresh_source = None

        age = self.refresh_advertisement_timestamp()
        # Refresh the signal diagnostics on every poll, including the cache
        # paths below, so the status sensor always reports the RSSI of the
        # last real advertisement rather than a stale BLEDevice field.
        signal = self._signal_diagnostics()
        self._set_status(
            "polling",
            source=source,
            last_advertisement_age_s=None if age is None else round(age, 1),
            last_error=None,
            **signal,
        )

        if (
            age is not None
            and age > self._stale_advertisement_seconds
            and not manual
        ):
            # HA can still call the dongle "connectable" from its history, but
            # a sleeping IOS-Vlink cannot be woken by a BLE connection.  Keep
            # the cache quietly and wait for the next real advertisement.
            # A manual refresh bypasses this check once.
            self._waiting_for_advertisement = True
            self.update_interval = timedelta(seconds=self._xs_poll)
            _LOGGER.debug(
                "OBD adapter %s last advertisement %.0fs ago (threshold %ds); "
                "assuming asleep. Using %d cached values, no BLE connection "
                "attempted (source=%s, next retry after a new advertisement)",
                self._address,
                age,
                self._stale_advertisement_seconds,
                len(self._cache_data),
                source,
            )
            self._set_status(
                "asleep",
                source=source,
                last_advertisement_age_s=round(age, 1),
                cached_values=len(self._cache_data),
                next_poll_in_s=None,
                update_interval_s=self._xs_poll,
                stale_advertisement_seconds=self._stale_advertisement_seconds,
            )
            return dict(self._cache_data)

        if self._waiting_for_advertisement and not manual:
            # A previous poll (or the Bluetooth unavailable callback) decided
            # to wait, and note_advertisement() has not seen a new packet
            # since.  A sleeping IOS-Vlink cannot be woken by a BLE
            # connection, so scheduled polls just return the cache.  A manual
            # refresh has already cleared this flag and is allowed to try.
            _LOGGER.debug(
                "OBD adapter %s still waiting for a new advertisement; using "
                "%d cached values, no BLE connection attempted (source=%s)",
                self._address,
                len(self._cache_data),
                source,
            )
            return self._wait_for_advertisement(source, age)

        available = bluetooth.async_address_present(
            self.hass, self._address, connectable=True
        )

        # A manual refresh is an explicit user request, so it must never be
        # answered with a silent cache hit.  When HA has no connectable scan
        # result right now, the attempt still goes ahead using the device from
        # HA's non-connectable history; the budget is shorter than a scheduled
        # poll's so the button cannot hang for two minutes.
        forced_manual = manual and not available
        if forced_manual:
            _LOGGER.debug(
                "OBD adapter %s not currently connectable; manual refresh will "
                "still attempt a BLE connection (budget %.0fs)",
                self._address,
                self._manual_connect_timeout,
            )

        if not available and not forced_manual:
            self._waiting_for_advertisement = True
            _LOGGER.debug(
                "OBD adapter %s not in range; using %d cached values, no BLE "
                "connection attempted (source=%s, next retry in %ds)",
                self._address,
                len(self._cache_data),
                source,
                self._xs_poll,
            )
            self.update_interval = timedelta(seconds=self._xs_poll)
            self._set_status(
                "unavailable",
                source=source,
                last_advertisement_age_s=None if age is None else round(age, 1),
                cached_values=len(self._cache_data),
                next_poll_in_s=self._xs_poll,
                update_interval_s=self._xs_poll,
            )
            # Return a copy so the coordinator's internal reference can't be
            # mutated externally.
            return dict(self._cache_data)

        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self._address.upper(), connectable=True
        )
        if ble_device is None and manual:
            # HA keeps recently seen devices in its non-connectable history.
            # For a manual attempt that is enough to start a connection.
            ble_device = bluetooth.async_ble_device_from_address(
                self.hass, self._address.upper(), connectable=False
            )
        if ble_device is None:
            self._waiting_for_advertisement = True
            _LOGGER.debug(
                "OBD adapter %s has no BLE device in HA history; using %d "
                "cached values, no BLE connection attempted (source=%s, next "
                "retry in %ds)",
                self._address,
                len(self._cache_data),
                source,
                self._slow_poll,
            )
            self.update_interval = timedelta(seconds=self._slow_poll)
            status_attributes: dict[str, Any] = {
                "source": source,
                "last_advertisement_age_s": (
                    None if age is None else round(age, 1)
                ),
                "cached_values": len(self._cache_data),
                "next_poll_in_s": self._slow_poll,
                "update_interval_s": self._slow_poll,
            }
            if manual:
                # Do not let a manual press look like a successful poll just
                # because there is nothing to connect to yet.
                status_attributes["last_error"] = (
                    "Adapter is not known to HA Bluetooth; no BLE device to "
                    "connect to"
                )
            self._set_status("unavailable", **status_attributes)
            return dict(self._cache_data)

        details = getattr(ble_device, "details", None)
        adapter_source = signal["adapter_source"] or (
            details.get("source") if isinstance(details, dict) else None
        )
        rssi = signal["adapter_rssi"]
        adapter_name = signal["adapter_name"] or ble_device.name
        if adapter_name and adapter_name.upper() == self._address.upper():
            adapter_name = None
        _LOGGER.debug(
            "Using BLE device %s: name=%s rssi=%s source=%s details=%s "
            "(advertisement age %s, poll source=%s)",
            self._address,
            adapter_name,
            rssi,
            adapter_source,
            details,
            "unknown" if age is None else f"{age:.0f}s",
            source,
        )

        # Compare by address rather than object identity: HA may hand out a new
        # BLEDevice instance for the same adapter after rediscovery.
        if self.api is None or self._api_address != ble_device.address:
            self.api = NissanLeafObdBleApiClient(
                ble_device, status_callback=self._on_link_status
            )
            self._api_address = ble_device.address

        self._poll_cancelled_by_unavailable = False
        self._poll_link_connected = False
        link_event = asyncio.Event()
        self._poll_link_event = link_event
        poll_started = time.monotonic()
        connect_timeout = (
            self._manual_connect_timeout
            if forced_manual
            else self._connect_timeout
        )
        poll_task = asyncio.create_task(
            self.api.async_get_data(
                options=self._options,
                generation=self._generation,
                extra_commands=self._generation_extra_commands or None,
            )
        )
        link_waiter = asyncio.create_task(link_event.wait())
        self._inflight_poll = poll_task
        try:
            try:
                # Phase 1: getting the BLE/ELM327 link up.  A waking dongle
                # can spend a minute retrying before it connects; that time
                # must not be subtracted from the OBD query budget below.
                done, _ = await asyncio.wait(
                    (poll_task, link_waiter),
                    timeout=connect_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if poll_task in done:
                    # Finished without ever reporting "connected" (e.g. an
                    # init failure).  propagate the result or exception.
                    new_data = poll_task.result()
                elif link_waiter in done:
                    # Phase 2: the API reported "connected".  Start a fresh
                    # timeout for the queries instead of using the leftovers
                    # from the (potentially very slow) connection phase.
                    _LOGGER.debug(
                        "OBD link established after %.1fs; allowing another "
                        "%.1fs for queries (source=%s)",
                        time.monotonic() - poll_started,
                        self._fetch_timeout,
                        source,
                    )
                    new_data = await asyncio.wait_for(
                        poll_task, timeout=self._fetch_timeout
                    )
                else:
                    raise TimeoutError(
                        f"BLE connection timed out after {connect_timeout:.0f}s "
                        "before the OBD link was established"
                    )
            except asyncio.CancelledError:
                if not self._poll_cancelled_by_unavailable:
                    raise
                # The Bluetooth callback saw the adapter disappear and
                # cancelled this poll.  That is absence, not a sensor error.
                return self._keep_cache_after_unreachable(
                    "Adapter went out of range during the poll", source, age
                )
            except TimeoutError as err:
                message = (
                    str(err)
                    or f"BLE fetch timed out after {self._fetch_timeout}s"
                )
                # bleak_retry_connector can keep retrying a dongle that is
                # waking up until our own timeout cancels it.  In that case
                # the original BleakError is no longer in the exception
                # chain, but the API client never reported "connected".
                # Treat that as absence instead of an OBD error.  A timeout
                # after the link was up is still a genuine failure.
                if not self._poll_link_connected or self._is_unreachable_error(err):
                    return self._keep_cache_after_unreachable(message, source, age)
                self.update_interval = timedelta(seconds=self._slow_poll)
                self._record_failure()
                self._set_status(
                    "error",
                    source=source,
                    last_error=message,
                    cached_values=len(self._cache_data),
                    consecutive_failures=self._consecutive_failures,
                    next_poll_in_s=self._slow_poll,
                    update_interval_s=self._slow_poll,
                )
                raise UpdateFailed(message) from err
            except Exception as err:  # noqa: BLE001
                if self._is_unreachable_error(err):
                    return self._keep_cache_after_unreachable(
                        str(err), source, age
                    )
                self.update_interval = timedelta(seconds=self._slow_poll)
                self._record_failure()
                self._set_status(
                    "error",
                    source=source,
                    last_error=str(err),
                    cached_values=len(self._cache_data),
                    consecutive_failures=self._consecutive_failures,
                    next_poll_in_s=self._slow_poll,
                    update_interval_s=self._slow_poll,
                )
                raise UpdateFailed(f"Unable to fetch OBD data: {err}") from err
        finally:
            # asyncio.wait() does not cancel its waiters; clean up both tasks
            # explicitly so no BLE work survives a timed-out poll.
            if not link_waiter.done():
                link_waiter.cancel()
                with suppress(asyncio.CancelledError):
                    await link_waiter
            if not poll_task.done():
                poll_task.cancel()
                with suppress(asyncio.CancelledError):
                    await poll_task
            self._inflight_poll = None
            self._poll_link_event = None
            self._poll_cancelled_by_unavailable = False

        if new_data is None:
            self._record_failure()
            message = "OBD adapter returned no data (connection failed)"
            self._set_status(
                "error",
                source=source,
                last_error=message,
                cached_values=len(self._cache_data),
                consecutive_failures=self._consecutive_failures,
                next_poll_in_s=self._slow_poll,
                update_interval_s=self._slow_poll,
            )
            raise UpdateFailed(message)

        # A successful init/query cycle means the link is healthy, even if the
        # car itself is off and returned no sensor values.
        self._consecutive_failures = 0
        self._waiting_for_advertisement = False
        last_success = datetime.now().astimezone().isoformat(timespec="seconds")

        if not new_data:
            # Car is in range but turned off — keep slow polling
            _LOGGER.debug(
                "No OBD data returned; car may be off (source=%s, interval → %ds)",
                source,
                self._slow_poll,
            )
            self.update_interval = timedelta(seconds=self._slow_poll)
            self._set_status(
                "fetched",
                source=source,
                last_fetched_values=0,
                last_success=last_success,
                cached_values=len(self._cache_data),
                consecutive_failures=0,
                next_poll_in_s=self._slow_poll,
                update_interval_s=self._slow_poll,
            )
        else:
            # Car is on and responding
            self.update_interval = timedelta(seconds=self._fast_poll)
            # Filter out invalid 0 odometer readings from updating cache
            if new_data.get("odometer") == 0:
                new_data = dict(new_data)
                new_data.pop("odometer", None)
            fetched_count = len(new_data)
            self._cache_data.update(
                {k: v for k, v in new_data.items() if v is not None}
            )
            await self._async_save_cache()
            _LOGGER.debug(
                "Fetched %d sensor values from %s (source=%s)",
                fetched_count,
                self._address,
                source,
            )
            self._set_status(
                "fetched",
                source=source,
                last_fetched_values=fetched_count,
                last_success=last_success,
                cached_values=len(self._cache_data),
                consecutive_failures=0,
                next_poll_in_s=self._fast_poll,
                update_interval_s=self._fast_poll,
            )

        return dict(self._cache_data)
