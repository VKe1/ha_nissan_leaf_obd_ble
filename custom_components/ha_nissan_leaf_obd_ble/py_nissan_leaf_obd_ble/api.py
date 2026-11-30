"""API for nissan leaf obd ble."""

# import asyncio
from collections.abc import Callable
from contextlib import suppress
import logging

from bleak.backends.device import BLEDevice

from .elm327 import OBDStatus
from .obd import OBD
from .profiles import get_generation_commands, VALID_GENERATIONS, DEFAULT_GENERATION

_LOGGER: logging.Logger = logging.getLogger(__package__)


class NissanLeafObdBleApiClient:
    """API for connecting to the Nissan Leaf OBD BLE dongle."""

    def __init__(
        self,
        ble_device: BLEDevice,
        status_callback: Callable[[str], None] | None = None,
    ) -> None:
        """Initialise."""
        self._ble_device = ble_device
        self._status_callback = status_callback

    async def async_get_data(
        self,
        options=None,
        generation: str = DEFAULT_GENERATION,
        extra_commands: dict | None = None,
        disabled_commands: set[str] | None = None,
    ) -> dict | None:
        """Get data from the API.
        
        Args:
            options: BLE connection options (service_uuid, characteristic_uuid_read, characteristic_uuid_write)
            generation: Nissan Leaf generation profile. Options:
                - 'auto' (default): Automatic mode, includes both active and passive odometer sources.
                  Recommended for maximum compatibility. ZE0/AZE0 users get working passive odometer,
                  ZE1 users get fast active odometer (passive is redundant but harmless).
                - 'ze0': Optimized for 2010-2017 Leaf (passive odometer only)
                - 'aze0': Optimized for 2017-2018 Leaf (passive odometer only)  
                - 'ze1': Optimized for 2018+ Leaf (active odometer only)
            extra_commands: dict of command overrides to merge with generation defaults
            disabled_commands: set of command names to skip
            
        Returns:
            dict of sensor readings (empty when the car is off but reachable)

        Raises:
            ValueError: if generation is not recognized
            ConnectionError: if the adapter cannot be initialized or the link
                drops during a poll
        """

        if self._ble_device is None:
            return {}
        
        # Validate and retrieve generation-specific command table
        if generation not in VALID_GENERATIONS:
            raise ValueError(
                f"Unknown generation '{generation}'. "
                f"Valid options: {', '.join(sorted(VALID_GENERATIONS))}"
            )

        opts = options or {}
        service_uuid = opts.get("service_uuid")
        characteristic_uuid_read = opts.get("characteristic_uuid_read")
        characteristic_uuid_write = opts.get("characteristic_uuid_write")

        api = await OBD.create(
            self._ble_device,
            protocol="6",
            service_uuid=service_uuid,
            characteristic_uuid_read=characteristic_uuid_read,
            characteristic_uuid_write=characteristic_uuid_write,
        )

        if api is None or api.status() != OBDStatus.CAR_CONNECTED:
            _LOGGER.warning("OBD adapter did not initialize; connection failed")
            raise ConnectionError("OBD adapter did not initialize")

        # The coordinator exposes these as diagnostic sensor states.  A
        # failing callback must never break the actual OBD poll.
        if self._status_callback is not None:
            with suppress(Exception):
                self._status_callback("connected")

        try:
            # Get generation-specific command table with user overrides applied
            commands = get_generation_commands(
                generation,
                extra_commands=extra_commands,
                disabled_commands=disabled_commands,
            )

            if self._status_callback is not None:
                with suppress(Exception):
                    self._status_callback("fetching")

            data = {}
            for command in commands.values():
                response = await api.query(command, force=True)
                # A link that dropped mid-poll leaves status NOT_CONNECTED.
                # Returning {} here would make the coordinator think the car is
                # simply off and silently keep showing cached values.
                if api.status() != OBDStatus.CAR_CONNECTED:
                    raise ConnectionError("OBD connection lost during query")
                # the first command is the Mystery command. If this doesn't have a response, then none of the other will
                if command.name == "unknown" and len(response.messages) == 0:
                    break
                if response.value is not None:
                    data.update(response.value)  # send the command, and parse the response
            _LOGGER.debug("Returning data: %s", data)
            return data
        finally:
            # Cleanup must never hide the real connection error (the BLE link
            # may already be gone at this point).
            with suppress(Exception):
                await api.close()

