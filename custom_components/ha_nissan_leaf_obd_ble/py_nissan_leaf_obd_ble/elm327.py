"""Part of python-OBD (a derivative of pyOBD)."""

########################################################################
#                                                                      #
# python-OBD: A python OBD-II serial module derived from pyobd         #
#                                                                      #
# Copyright 2004 Donour Sizemore (donour@uchicago.edu)                 #
# Copyright 2009 Secons Ltd. (www.obdtester.com)                       #
# Copyright 2009 Peter J. Creath                                       #
# Copyright 2016 Brendan Whitfield (brendan-w.com)                     #
#                                                                      #
########################################################################
#                                                                      #
# elm327.py                                                            #
#                                                                      #
# This file is part of python-OBD (a derivative of pyOBD)              #
#                                                                      #
# python-OBD is free software: you can redistribute it and/or modify   #
# it under the terms of the GNU General Public License as published by #
# the Free Software Foundation, either version 2 of the License, or    #
# (at your option) any later version.                                  #
#                                                                      #
# python-OBD is distributed in the hope that it will be useful,        #
# but WITHOUT ANY WARRANTY; without even the implied warranty of       #
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the        #
# GNU General Public License for more details.                         #
#                                                                      #
# You should have received a copy of the GNU General Public License    #
# along with python-OBD.  If not, see <http://www.gnu.org/licenses/>.  #
#                                                                      #
########################################################################

import asyncio
from contextlib import suppress
import logging
import re
import time

from bleak.backends.device import BLEDevice
from bleak_retry_connector import clear_cache

from .bleserial import bleserial
from .protocols.protocol import Message
from .protocols.protocol_can import ISO_15765_4_11bit_500k
from .utils import isHex

logger = logging.getLogger(__name__)


class OBDStatus:
    """Values for the connection status flags."""

    NOT_CONNECTED = "Not Connected"
    ELM_CONNECTED = "ELM Connected"
    OBD_CONNECTED = "OBD Connected"
    CAR_CONNECTED = "Car Connected"


class ELM327:
    """Handles communication with the ELM327 adapter."""

    # chevron (ELM prompt character)
    ELM_PROMPT = b">"
    # an 'OK' which indicates we are entering low power state
    ELM_LP_ACTIVE = b"OK"

    # GATT UUIDs specifically for LeLink OBD BLE dongle
    SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"
    CHARACTERISTIC_UUID_READ = "0000ffe1-0000-1000-8000-00805f9b34fb"
    CHARACTERISTIC_UUID_WRITE = "0000ffe1-0000-1000-8000-00805f9b34fb"

    def __init__(
        self,
        ble_device: BLEDevice,
        timeout,
        service_uuid=None,
        characteristic_uuid_read=None,
        characteristic_uuid_write=None,
    ) -> None:
        """Initialise."""
        self.__status = OBDStatus.NOT_CONNECTED
        self.__low_power = False
        self._gatt_cache_stale = False
        self.timeout = timeout
        svc = service_uuid or self.SERVICE_UUID
        read_char = characteristic_uuid_read or self.CHARACTERISTIC_UUID_READ
        write_char = characteristic_uuid_write or self.CHARACTERISTIC_UUID_WRITE
        self.__ble_device = ble_device
        self.__service_uuid = svc
        self.__read_char = read_char
        self.__write_char = write_char
        self.__port: bleserial | None = bleserial(
            ble_device,
            svc,
            read_char,
            write_char,
        )
        self.__protocol = ISO_15765_4_11bit_500k()

    @classmethod
    async def create(
        cls,
        ble_device: BLEDevice,
        protocol,
        timeout,
        check_voltage=True,
        start_low_power=False,
        service_uuid=None,
        characteristic_uuid_read=None,
        characteristic_uuid_write=None,
    ):
        """Initialize ELM327."""
        self = cls(
            ble_device,
            timeout,
            service_uuid=service_uuid,
            characteristic_uuid_read=characteristic_uuid_read,
            characteristic_uuid_write=characteristic_uuid_write,
        )

        logger.info(
            "Initializing ELM327: PROTOCOL=%s",
            ("auto" if protocol is None else protocol,),
        )

        # An interrupted CAN monitor read can leave the ELM in monitor mode or
        # low power.  Retry on a genuinely fresh BLE session: reusing the same
        # GATT client after a failed init (or a failed connect/start_notify)
        # let some clones keep answering AT commands with stale text for hours.
        # The first open() is inside the loop on purpose: a failed link must
        # get the same fresh-session retries as a failed init sequence.
        if self.__port is None:
            self.__port = bleserial(
                self.__ble_device,
                self.__service_uuid,
                self.__read_char,
                self.__write_char,
            )

        for attempt in (1, 2, 3):
            fresh_services = False
            if attempt > 1:
                old_port = self.__port
                self.__port = None
                if old_port is not None:
                    with suppress(Exception):
                        await old_port.close()

                fresh_services = self._gatt_cache_stale
                if fresh_services:
                    # BlueZ can keep a dead GATT table for this address after
                    # the dongle reboots.  Drop it so the next connection
                    # discovers the characteristics again.
                    logger.warning("Clearing stale BLE GATT cache before reconnect")
                    with suppress(Exception):
                        await clear_cache(self.__ble_device.address)
                    self._gatt_cache_stale = False
                    await asyncio.sleep(1.0)

                await asyncio.sleep(1.0 if attempt == 2 else 2.0)
                self.__port = bleserial(
                    self.__ble_device,
                    self.__service_uuid,
                    self.__read_char,
                    self.__write_char,
                    use_services_cache=not fresh_services,
                )

            try:
                await self.__port.open()
            except Exception as e:
                # A GATT error during start_notify usually means BlueZ kept a
                # descriptor table from the previous (dead) session.  Clear it
                # before the next attempt instead of failing the whole poll.
                if any(
                    token in str(e).lower()
                    for token in (
                        "gatt",
                        "characteristic",
                        "descriptor",
                        "not found",
                        "unlikely error",
                    )
                ):
                    self._gatt_cache_stale = True
                logger.warning(
                    "An error occurred while opening the BLE port: %s: %s "
                    "(attempt %d/3)",
                    protocol,
                    e,
                    attempt,
                )
                self.__status = OBDStatus.NOT_CONNECTED
                self.__port = None
                continue

            if await self._initialize(check_voltage, start_low_power):
                return self
            logger.warning(
                "ELM327 initialization failed (attempt %d/3); reconnecting adapter",
                attempt,
            )
            self.__status = OBDStatus.NOT_CONNECTED

        logger.error("ELM327 initialization failed; adapter needs a fresh connection")
        await self.close()
        return self

    async def _initialize(self, check_voltage: bool, start_low_power: bool) -> bool:
        """Run the ELM327 init sequence; return True if the adapter answered."""
        if self.__port is None:
            return False

        # A real CR (an empty command) wakes a sleeping ELM and also exits CAN
        # monitor mode.  A bare space was not enough on some IOS-Vlink clones
        # after a dropped link, which left the chip ignoring ATZ/ATSP6.
        try:
            await self.__write(b"")
            await asyncio.sleep(0.15)
            with suppress(Exception):
                await asyncio.wait_for(self.__send(b"AT AR"), timeout=1.5)
            await asyncio.sleep(0.5 if start_low_power else 0.3)
            self.__port.reset_input_buffer()
        except Exception as e:
            logger.debug("Could not wake ELM327: %s", e)
            return False

        try:
            # ATZ returns a startup banner (and sometimes garbage) on clones.
            # Read it to let the chip finish booting, but don't require "OK".
            self.__port.reset_input_buffer()
            await self.__send(b"ATZ", delay=1.5)
            self.__port.reset_input_buffer()

            # Echo can stay ON after ATE0 on these dongles.  Accepting an "OK"
            # anywhere in the reply (instead of only a single "OK" line) is
            # essential: otherwise ATSP6 and every later command fail forever.
            for cmd in (b"ATE0", b"ATSP6", b"ATH1", b"ATL0", b"ATS0", b"ATCAF0"):
                lines = await self.__send(cmd)
                logger.debug("ELM init %s -> %s", cmd.decode(), lines)
                if not self.__isok(lines, expectEcho=True):
                    logger.debug("%s did not return 'OK'", cmd.decode())
                    return False
        except Exception as e:
            logger.debug("ELM327 init command failed: %s", e)
            return False

        self.__status = OBDStatus.ELM_CONNECTED

        if check_voltage:
            try:
                r = await self.__send(b"AT RV")
                logger.debug("AT RV -> %s", r)
            except Exception as e:
                logger.debug("AT RV failed: %s", e)
                return False
            if not r:
                logger.debug("No answer from 'AT RV'")
                return False
            # With echo still ON the reply is ["AT RV", "12.9V"], so take the
            # last line that actually contains a number.
            voltage_line = next(
                (line for line in reversed(r) if re.search(r"\d", line)), None
            )
            if voltage_line is None:
                logger.debug("No numeric answer from 'AT RV'")
                return False
            try:
                if float(voltage_line.lower().replace("v", "")) < 6:
                    logger.error("OBD2 socket disconnected")
                    return False
            except ValueError:
                logger.debug("Incorrect response from 'AT RV'")
                return False
            self.__status = OBDStatus.OBD_CONNECTED

        self.__status = OBDStatus.CAR_CONNECTED
        return True

    def __isok(self, lines, expectEcho=False):
        if not lines:
            return False
        if expectEcho:
            # don't test for the echo itself
            # allow the adapter to already have echo disabled
            return self.__has_message(lines, "OK")
        return len(lines) == 1 and lines[0] == "OK"

    def __has_message(self, lines, text):
        return any(text in line for line in lines)

    async def __error(self, msg):
        """Handle fatal failures, print logger.info info and closes serial."""
        await self.close()
        logger.error(str(msg))

    def status(self):
        """Return the status."""
        return self.__status

    def protocol_name(self):
        """Return the protocol name."""
        return self.__protocol.ELM_NAME

    def protocol_id(self):
        """Return the protocol ID."""
        return self.__protocol.ELM_ID

    async def low_power(self):
        """Enter Low Power mode.

        This command causes the ELM327 to shut off all but essential
        services.

        The ELM327 can be woken up by a message to the RS232 bus as
        well as a few other ways. See the Power Control section in
        the ELM327 datasheet for details on other ways to wake up
        the chip.

        Returns the status from the ELM327, 'OK' means low power mode
        is going to become active.
        """

        if self.__status == OBDStatus.NOT_CONNECTED:
            logger.info("cannot enter low power when unconnected")
            return None

        lines = await self.__send(b"ATLP", delay=1, end_marker=self.ELM_LP_ACTIVE)

        if "OK" in lines:
            logger.debug("Successfully entered low power mode")
            self.__low_power = True
        else:
            logger.debug("Failed to enter low power mode")

        return lines

    async def normal_power(self):
        """Exit Low Power mode.

        Send a space to trigger the RS232 to wakeup.

        This will send a space even if we aren't in low power mode as
        we want to ensure that we will be able to leave low power mode.

        See the Power Control section in the ELM327 datasheet for details
        on other ways to wake up the chip.

        Returns the status from the ELM327.
        """
        if self.__status == OBDStatus.NOT_CONNECTED:
            logger.info("cannot exit low power when unconnected")
            return None

        lines = await self.__send(b" ")

        # Assume we woke up
        logger.debug("Successfully exited low power mode")
        self.__low_power = False

        return lines

    async def _drop_connection(self, port=None) -> None:
        """Forget a broken BLE link and close it without raising."""
        if port is None:
            port = self.__port
        self.__status = OBDStatus.NOT_CONNECTED
        self.__port = None
        if port is not None:
            with suppress(Exception):
                await port.close()

    async def close(self):
        """Reset the device, and set all attributes to unconnected states.

        The write that sends ATZ can itself lose the link and clear __port.
        Always close the original port object and always clear the reference,
        otherwise a stale client can make later polls look connected while
        every command fails.
        """
        port = self.__port
        self.__status = OBDStatus.NOT_CONNECTED
        if port is None:
            return

        try:
            logger.debug("Resetting ELM327 before closing port")
            # Let the dongle finish its reset banner before disconnecting.
            # Cutting the link mid-banner left clones half-reset and every
            # later init failed until a physical power cycle.
            with suppress(Exception):
                await asyncio.wait_for(self.__send(b"ATZ", delay=0.5), timeout=2.0)
        finally:
            await self._drop_connection(port)

    async def send_and_parse(self, cmd) -> list[Message] | None:
        """Send OBDCommands.

        Sends the given command string, and parses the
        response lines with the protocol object.

        An empty command string will re-trigger the previous command

        Returns a list of Message objects
        """

        if self.__status == OBDStatus.NOT_CONNECTED:
            logger.info("cannot send_and_parse() when unconnected")
            return None

        # Check if we are in low power
        if self.__low_power:
            await self.normal_power()

        lines = await self.__send(cmd)
        return self.__protocol(lines)

    async def send_raw(self, cmd, delay=None, end_marker=ELM_PROMPT):
        """Send a command and return the raw adapter lines without parsing them."""
        return await self.__send(cmd, delay=delay, end_marker=end_marker)

    def parse_lines(self, lines) -> list[Message]:
        """Parse already-collected adapter lines with the active protocol parser."""
        return self.__protocol(lines)

    async def read_can_broadcast(self, can_id: str, timeout: float = 2.0) -> list[str]:
        """Passively read one CAN broadcast frame matching can_id."""
        if self.__status == OBDStatus.NOT_CONNECTED:
            logger.info("cannot read_can_broadcast() when unconnected")
            return []

        if self.__low_power:
            await self.normal_power()

        monitor_started = False
        try:
            # Set receive address filter to only see this CAN ID.
            await self.__send(b"AT CRA " + can_id.upper().encode())

            # Start monitor mode and wait until a frame is seen or timeout elapses.
            await self.__write(b"AT MA")
            monitor_started = True
            return await self.__read_with_timeout(
                timeout, stop_on_first_hex_line=True
            )
        finally:
            # A timeout, a disconnect or a cancelled refresh must never leave
            # the ELM in monitor mode: later AT commands would be ignored and
            # every subsequent poll would fail until the dongle was reset.
            if monitor_started:
                await self._exit_monitor_mode()

    async def read_can_monitor(self, timeout: float = 2.0) -> list[str]:
        """Passively read all monitor-mode CAN frames visible on the bus."""
        if self.__status == OBDStatus.NOT_CONNECTED:
            logger.info("cannot read_can_monitor() when unconnected")
            return []

        if self.__low_power:
            await self.normal_power()

        monitor_started = False
        try:
            await self.__write(b"AT MA")
            monitor_started = True
            return await self.__read_with_timeout(
                timeout, stop_on_first_hex_line=False
            )
        finally:
            if monitor_started:
                await self._exit_monitor_mode()

    async def _exit_monitor_mode(self) -> None:
        """Leave CAN monitor mode and restore automatic reception, best effort."""
        # Any character returns the ELM to command mode; an empty command sends
        # just CR.  These are cleanup calls, so never mask the original error.
        with suppress(Exception):
            await self.__send(b"")
        with suppress(Exception):
            await self.__send(b"AT AR")

    async def __send(self, cmd, delay=None, end_marker=ELM_PROMPT):
        """Unprotected send() function.

        will __write() the given string, no questions asked.
        returns result of __read() (a list of line strings)
        after an optional delay, until the end marker (by
        default, the prompt) is seen
        """
        await self.__write(cmd)

        delayed = 0.0
        if delay is not None:
            logger.debug("wait: %d seconds", delay)
            await asyncio.sleep(delay)
            delayed += delay

        r = await self.__read(end_marker=end_marker)
        while delayed < 1.0 and len(r) <= 0:
            d = 0.1
            logger.debug("no response; wait: %f seconds", d)
            await asyncio.sleep(d)
            delayed += d
            r = await self.__read(end_marker=end_marker)
        return r

    async def __write(self, cmd):
        """Low-level function to write a string to the port."""
        if self.__port is None:
            raise ConnectionError("OBD BLE port is not connected")

        cmd += b"\r"  # ELM327 / STN11XX commands end with carriage return
        logger.debug("write: " + repr(cmd))
        try:
            self.__port.reset_input_buffer()  # dump everything in the input buffer
            await self.__port.write(cmd)
        except Exception as e:
            logger.warning("OBD BLE connection lost while writing: %s", e)
            if "not found" in str(e).lower() or "characteristic" in str(e).lower():
                # "Characteristic ... was not found!" means BlueZ served a
                # stale service cache; the retry must clear it first.
                self._gatt_cache_stale = True
            await self._drop_connection()
            raise ConnectionError("OBD BLE connection lost while writing") from e

    async def __read(self, end_marker=ELM_PROMPT):
        """Low-level read function.

        accumulates characters until the end marker (by
        default, the prompt character) is seen
        returns a list of [/r/n] delimited strings
        """
        if self.__port is None:
            raise ConnectionError("OBD BLE port is not connected")

        buffer = bytearray()

        while True:
            # retrieve as much data as possible
            try:
                data = await self.__port.read(self.__port.in_waiting or 1)
            except Exception as e:
                logger.warning("OBD BLE connection lost while reading: %s", e)
                await self._drop_connection()
                raise ConnectionError("OBD BLE connection lost while reading") from e

            # if nothing was received
            if not data:
                logger.warning("Failed to read port")
                break

            buffer.extend(data)

            # end on specified end-marker sequence
            if end_marker in buffer:
                break

        # log, and remove the "bytearray(   ...   )" part
        logger.debug("read: " + repr(buffer)[10:-1])

        # clean out any null characters
        buffer = re.sub(b"\x00", b"", buffer)

        # remove the prompt character
        if buffer.endswith(self.ELM_PROMPT):
            buffer = buffer[:-1]

        # convert bytes into a standard string
        string = buffer.decode("utf-8", "ignore")

        # splits into lines while removing empty lines and trailing spaces
        lines = [s.strip() for s in re.split("[\r\n]", string) if bool(s)]

        return lines

    async def __read_with_timeout(
        self,
        timeout: float,
        stop_on_first_hex_line: bool = True,
    ) -> list[str]:
        """Read until timeout or, optionally, the first hexadecimal data line arrives."""
        if self.__port is None:
            raise ConnectionError("OBD BLE port is not connected")

        buffer = bytearray()
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            try:
                data = await asyncio.wait_for(
                    self.__port.read(self.__port.in_waiting or 1),
                    timeout=remaining,
                )
            except TimeoutError:
                break
            except Exception as e:
                logger.warning("OBD BLE connection lost while reading: %s", e)
                await self._drop_connection()
                raise ConnectionError("OBD BLE connection lost while reading") from e

            if not data:
                break

            buffer.extend(data)

            # For monitor mode (stop_on_first_hex_line=False), don't exit on prompt;
            # keep reading until timeout to collect all available frames.
            if stop_on_first_hex_line and self.ELM_PROMPT in buffer:
                break

            string = re.sub(b"\x00", b"", buffer).decode("utf-8", "ignore")
            # Only evaluate complete line(s). A trailing fragment like "5" may be the
            # beginning of a CAN frame and should not end monitor capture early.
            parts = re.split("[\r\n]", string)
            complete_parts = (
                parts if string.endswith("\r") or string.endswith("\n") else parts[:-1]
            )
            lines = [s.strip() for s in complete_parts if bool(s.strip())]
            if stop_on_first_hex_line and any(isHex(line.replace(" ", "")) for line in lines):
                break

        logger.debug("read_with_timeout: " + repr(buffer)[10:-1])

        buffer = re.sub(b"\x00", b"", buffer)
        if buffer.endswith(self.ELM_PROMPT):
            buffer = buffer[:-1]

        string = buffer.decode("utf-8", "ignore")
        return [s.strip() for s in re.split("[\r\n]", string) if bool(s.strip())]

