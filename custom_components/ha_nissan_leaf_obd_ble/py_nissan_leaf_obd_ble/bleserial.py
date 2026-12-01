"""Module to implement a serial-like interface over BLE GATT."""

import asyncio
from contextlib import suppress
import logging

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakAbortedError,
    BleakClientWithServiceCache,
    BleakConnectionError,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)

try:
    from bleak_retry_connector import close_stale_connections
except ImportError:  # older bleak-retry-connector
    close_stale_connections = None

logger = logging.getLogger(__name__)


class bleserial:
    """Encapsulates the ble connection and make it appear something like a UART port."""

    def __init__(
        self,
        ble_device: BLEDevice,
        service_uuid,
        characteristic_uuid_read,
        characteristic_uuid_write,
        use_services_cache: bool = True,
    ) -> None:
        """Initialise."""
        self._ble_device: BLEDevice = ble_device
        self._service_uuid = service_uuid
        self._characteristic_uuid_read = characteristic_uuid_read
        self._characteristic_uuid_write = characteristic_uuid_write
        self._use_services_cache = use_services_cache
        self._client: BleakClient | None = None
        self._rx_buffer = bytearray()
        self._timeout = None
        self._closing = False
        self._close_lock = asyncio.Lock()
        self._write_timeout = None
        # True while establish_connection() is still retrying.  A disconnect
        # during that phase is just a failed attempt, not an established poll
        # session that dropped.
        self._connecting = False

    async def _wait_for_data(self, size):
        while len(self._rx_buffer) < size:
            if self._client is None:
                raise BleakError("BLE client disconnected while waiting for data")
            await asyncio.sleep(0.01)

    async def _wait_for_line(self):
        while b"\n" not in self._rx_buffer:
            if self._client is None:
                raise BleakError("BLE client disconnected while waiting for a line")
            await asyncio.sleep(0.01)

    def reset_input_buffer(self):
        """Reset the input buffer."""
        logger.debug("Resetting input buffer")
        self._rx_buffer.clear()

    def reset_output_buffer(self):
        """Reset the output buffer."""
        logger.debug("Resetting output buffer")
        # Since there's no explicit output buffer, this is a no-op.

    def flush(self):
        """Reset the input and the output buffer."""
        self.reset_input_buffer()
        self.reset_output_buffer()

    @property
    def in_waiting(self):
        """Return the number of bytes in the receive buffer."""
        return len(self._rx_buffer)

    @property
    def timeout(self):
        """Timeout duration."""
        return self._timeout

    @timeout.setter
    def timeout(self, value):
        """Set the timeout duration."""
        self._timeout = value

    @property
    def write_timeout(self):
        """Write timeout duration."""
        return self._write_timeout

    @write_timeout.setter
    def write_timeout(self, value):
        """Set the write timeout duration."""
        self._write_timeout = value

    def _notification_handler(self, sender, data):
        """Handle when a GATT notification arrives."""
        logger.debug("Notification received: %s", data)
        self._rx_buffer.extend(data)

    async def open(self):
        """Open the port."""

        # RSSI is not read here: HA's BLEDevice never carries it (it is always
        # None).  The coordinator logs the real value from the latest raw
        # advertisement instead.
        logger.debug(
            "open port, ble_device: %s (details=%s)",
            self._ble_device,
            getattr(self._ble_device, "details", None),
        )

        self._closing = False
        # A previous session may have left notifications buffered.  Never
        # feed stale bytes into the ELM327 init sequence.
        self._rx_buffer.clear()

        def on_disconnect(client):
            """Handle disconnection (expected or unexpected).

            The dongle often drops the link by itself after a poll.  That is
            not an error as long as the next poll reconnects.  Disconnects
            during establish_connection()'s own retry loop are routine, so
            they stay at DEBUG; an established session that drops is logged
            at INFO.
            """
            if self._closing:
                logger.debug("BleakClient disconnected (expected)")
            elif self._connecting:
                # establish_connection() tries several times; a failed attempt
                # drops the link immediately.  Logging every one at INFO made
                # a weak signal look like dozens of broken sessions.
                logger.debug("BLE connection attempt dropped; retrying")
            else:
                logger.info("BleakClient disconnected; next poll will reconnect")
            self._client = None

        # BlueZ can keep a half-open connection for the address after the
        # dongle has already dropped it.  bleak_retry_connector then reuses
        # that dead link and every connect attempt disconnects immediately.
        # Clear it once before opening a fresh session.  This is a no-op on
        # platforms where it is not supported.
        if close_stale_connections is not None:
            try:
                await close_stale_connections(self._ble_device)
            except Exception as e:  # noqa: BLE001
                logger.debug("Could not clear stale BLE connections: %s", e)

        try:
            logger.debug("Connecting to ble_device: %s", self._ble_device)
            self._connecting = True
            self._client = await establish_connection(
                BleakClientWithServiceCache,  # Use BleakClientWithServiceCache for service caching
                self._ble_device,
                # The advertisement may not carry the local name (for example
                # when the scan response is lost at the edge of range), so
                # fall back to a stable label instead of "Unknown Device".
                self._ble_device.name or "IOS-Vlink",
                disconnected_callback=on_disconnect,
                max_attempts=3,  # Will retry up to 3 times with backoff
                # Use the cached GATT table on normal attempts.  Forcing a
                # fresh discovery on every poll made the IOS-Vlink connect
                # take tens of seconds on some BlueZ/proxy setups, and sometimes
                # fail until the retry loop ran out.  A genuinely stale cache
                # is cleared explicitly by ELM327 after a GATT "characteristic
                # not found" error; the following retry then rediscovers.
                use_services_cache=self._use_services_cache,
            )

            logger.debug("Connected to ble_device: %s", self._ble_device)
            logger.debug(
                "Starting notifications on characteristic UUID: %s",
                self._characteristic_uuid_read,
            )
            await self._client.start_notify(
                self._characteristic_uuid_read, self._notification_handler
            )
            logger.debug("Notifications started")

        except BleakNotFoundError as e:
            logger.error("Device not found - it may have moved out of range: %s", e)
            self._closing = False
            raise

        except BleakOutOfConnectionSlotsError:
            logger.error(
                "No connection slots available - try disconnecting other devices"
            )
            self._closing = False
            raise

        except BleakAbortedError:
            logger.error("Connection aborted - check for interference or move closer")
            self._closing = False
            raise

        except BleakConnectionError as e:
            logger.error("Connection failed: %s", e)
            self._closing = False
            raise

        except BleakError as e:
            logger.error("Failed to connect or start notifications: %s", e)
            self._closing = False
            raise

        finally:
            self._connecting = False

    async def close(self):
        """Close the port (expected disconnect).

        Always clears the client reference, even when the link has already
        dropped.  A failed disconnect must not leave a stale client object
        that later looks "connected" while every write silently fails.
        """
        async with self._close_lock:
            client = self._client
            if client is None:
                self._rx_buffer.clear()
                return

            self._closing = True

            try:
                logger.debug(
                    "Stopping notifications on characteristic UUID: %s",
                    self._characteristic_uuid_read,
                )
                with suppress(Exception):
                    await client.stop_notify(self._characteristic_uuid_read)
                logger.debug("Disconnecting from device")
                with suppress(Exception):
                    await client.disconnect()
                logger.debug("Disconnected from device")
            finally:
                self._client = None
                self._closing = False
                self._rx_buffer.clear()

    async def write(self, data):
        """Write bytes.

        Never pretend a write succeeded when the BLE client is gone.  The
        ELM327 init sequence relies on every AT command actually reaching the
        adapter; a silently dropped ATZ/ATSP6 leaves the dongle in whatever
        state it was in and all later attempts fail with no useful error.
        """
        if isinstance(data, str):
            data = data.encode()
        if self._client is None:
            raise BleakError("BLE client is not connected; cannot write")
        try:
            logger.debug(
                "Writing data to characteristic UUID: %s Data: %s",
                self._characteristic_uuid_write,
                data,
            )
            await self._client.write_gatt_char(
                self._characteristic_uuid_write, data
            )
            logger.debug("Data written")
        except BleakError as e:
            logger.warning("Failed to write data: %s", e)
            raise

    async def read(self, size=1):
        """Read from the buffer."""
        try:
            if self._client is None:
                raise BleakError("BLE client is not connected; cannot read")
            logger.debug("Reading %s bytes of data", size)
            await self._wait_for_data(size)
            data = self._rx_buffer[:size]
            self._rx_buffer = self._rx_buffer[size:]
            logger.debug("Read data: %s", data)
            return bytes(data)
        except Exception as e:
            logger.error("Failed to read data: %s", e)
            raise

    async def readline(self):
        """Read a whole line from the buffer."""
        try:
            logger.debug("Reading line")
            await asyncio.wait_for(self._wait_for_line(), timeout=self._timeout)
            index = self._rx_buffer.index(b"\n") + 1
            data = self._rx_buffer[:index]
            self._rx_buffer = self._rx_buffer[index:]
            logger.debug("Read line: %s", data)
            return bytes(data)
        except TimeoutError as e:
            logger.error("Readline operation timed out")
            raise BleakError("Readline operation timed out") from e
        except Exception as e:
            logger.error("Failed to read line: %s", e)
            raise

