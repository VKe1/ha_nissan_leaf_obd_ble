"""Data update coordinator with persistence for Nissan Leaf OBD BLE."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_GENERATION,
    CONF_NOMINAL_AH,
    DEFAULT_FAST_POLL,
    DEFAULT_FETCH_TIMEOUT,
    DEFAULT_NOMINAL_AH,
    DEFAULT_SLOW_POLL,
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
        the adapter is out of range the previous values are returned; when a
        connection or poll fails, UpdateFailed is raised so HA marks the
        entities unavailable instead of silently showing stale values.
        """
        available = bluetooth.async_address_present(
            self.hass, self._address, connectable=True
        )

        if not available:
            _LOGGER.debug(
                "OBD adapter %s not in range; using cached data (interval → %ds)",
                self._address,
                self._xs_poll,
            )
            self.update_interval = timedelta(seconds=self._xs_poll)
            # Return a copy so the coordinator's internal reference can't be
            # mutated externally.
            return dict(self._cache_data)

        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self._address.upper(), connectable=True
        )
        if ble_device is None:
            _LOGGER.debug(
                "OBD adapter %s has no connectable BLE device; using cached data "
                "(interval → %ds)",
                self._address,
                self._slow_poll,
            )
            self.update_interval = timedelta(seconds=self._slow_poll)
            return dict(self._cache_data)

        # Compare by address rather than object identity: HA may hand out a new
        # BLEDevice instance for the same adapter after rediscovery.
        if self.api is None or self._api_address != ble_device.address:
            self.api = NissanLeafObdBleApiClient(ble_device)
            self._api_address = ble_device.address

        try:
            new_data = await asyncio.wait_for(
                self.api.async_get_data(
                    options=self._options,
                    generation=self._generation,
                    extra_commands=self._generation_extra_commands or None,
                ),
                timeout=self._fetch_timeout,
            )
        except TimeoutError as err:
            self.update_interval = timedelta(seconds=self._slow_poll)
            self._record_failure()
            raise UpdateFailed(
                f"BLE fetch timed out after {self._fetch_timeout}s"
            ) from err
        except Exception as err:  # noqa: BLE001
            self.update_interval = timedelta(seconds=self._slow_poll)
            self._record_failure()
            raise UpdateFailed(f"Unable to fetch OBD data: {err}") from err

        if new_data is None:
            self._record_failure()
            raise UpdateFailed("OBD adapter returned no data (connection failed)")

        # A successful init/query cycle means the link is healthy, even if the
        # car itself is off and returned no sensor values.
        self._consecutive_failures = 0

        if not new_data:
            # Car is in range but turned off — keep slow polling
            _LOGGER.debug("No OBD data returned; car may be off (interval → %ds)", self._slow_poll)
            self.update_interval = timedelta(seconds=self._slow_poll)
        else:
            # Car is on and responding
            self.update_interval = timedelta(seconds=self._fast_poll)
            # Filter out invalid 0 odometer readings from updating cache
            if new_data.get("odometer") == 0:
                new_data = dict(new_data)
                new_data.pop("odometer", None)
            self._cache_data.update(
                {k: v for k, v in new_data.items() if v is not None}
            )
            await self._async_save_cache()
            _LOGGER.debug(
                "Fetched %d sensor values from %s", len(new_data), self._address
            )

        return dict(self._cache_data)
