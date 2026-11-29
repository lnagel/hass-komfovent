"""Modbus communication handler for Komfovent."""

import asyncio
import logging

from pymodbus import ModbusException
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ConnectionException

from .registers import (
    REGISTERS_16BIT_SIGNED,
    REGISTERS_16BIT_UNSIGNED,
    REGISTERS_32BIT_UNSIGNED,
)

_LOGGER = logging.getLogger(__name__)


def convert_register_block(block: dict[int, int]) -> dict[int, int]:
    """Apply signed and 32-bit conversions to a raw uint16 register block."""
    converted: set[int] = set()
    data: dict[int, int] = {}

    for reg, value in block.items():
        if reg in REGISTERS_16BIT_UNSIGNED:
            # For 16-bit unsigned registers, use value directly
            converted.add(reg)
            data[reg] = value
        elif reg in REGISTERS_16BIT_SIGNED:
            # For 16-bit signed registers, convert uint16 to int16
            converted.add(reg)
            data[reg] = value - (value >> 15 << 16)
        elif reg in REGISTERS_32BIT_UNSIGNED:
            # For 32-bit registers, combine with next register
            if reg + 1 not in block:
                msg = f"Register {reg + 1} value not retrieved"
                raise ValueError(msg)
            converted.add(reg)
            converted.add(reg + 1)
            data[reg] = (value << 16) + block[reg + 1]

    if not_converted := set(block.keys()) - converted:
        msg = (
            f"Registers {not_converted} not found in either "
            "16-bit or 32-bit register sets"
        )
        raise NotImplementedError(msg)

    return data


class KomfoventModbusClient:
    """Modbus client for Komfovent devices."""

    def __init__(self, host: str, port: int = 502) -> None:
        """Initialize the Modbus client."""
        self.client = AsyncModbusTcpClient(
            host=host,
            port=port,
            timeout=5,
            retries=3,
            reconnect_delay=0,
        )
        self._lock = asyncio.Lock()
        self._closed = False

    async def connect(self) -> bool:
        """Connect to the Modbus device."""
        async with self._lock:
            self._closed = False
            return self.client.connected or await self.client.connect()

    async def close(self) -> None:
        """Close the Modbus connection and keep it closed until connect()."""
        async with self._lock:
            self._closed = True
            self.client.close()

    async def reset_connection(self) -> None:
        """Drop a failing connection so the next request opens a fresh one."""
        async with self._lock:
            self.client.close()

    async def _ensure_connected(self) -> None:
        """Reconnect a lost connection, unless it was closed on purpose."""
        if self.client.connected:
            return
        if self._closed:
            msg = f"Connection closed[{self.client!s}]"
            raise ConnectionException(msg)
        if not await self.client.connect():
            msg = f"Failed to connect[{self.client!s}]"
            raise ConnectionException(msg)

    async def read(self, register: int, count: int) -> dict[int, int]:
        """Read holding registers and return dict keyed by absolute register numbers."""
        async with self._lock:
            await self._ensure_connected()
            result = await self.client.read_holding_registers(
                address=register - 1, count=count
            )

        if result.isError():
            msg = f"Error reading registers at {register}"
            raise ModbusException(msg)

        block = dict(enumerate(result.registers, start=register))
        return convert_register_block(block)

    async def write(self, register: int, value: int) -> None:
        """Write to holding register."""
        async with self._lock:
            await self._ensure_connected()
            if register in REGISTERS_16BIT_UNSIGNED:
                # Write unsigned value as-is
                result = await self.client.write_register(register - 1, value)
            elif register in REGISTERS_16BIT_SIGNED:
                # Convert signed value to 16-bit unsigned for Modbus
                unsigned_value = value & 0xFFFF
                result = await self.client.write_register(register - 1, unsigned_value)
            elif register in REGISTERS_32BIT_UNSIGNED:
                # Split 32-bit value into two 16-bit values
                high_word = (value >> 16) & 0xFFFF
                low_word = value & 0xFFFF

                # Write both words in a single transaction
                result = await self.client.write_registers(
                    address=register - 1, values=[high_word, low_word]
                )
            else:
                msg = (
                    f"Register {register} not found in either "
                    "16-bit or 32-bit register sets"
                )
                raise NotImplementedError(msg)

        if result.isError():
            msg = f"Error writing register at {register}"
            raise ModbusException(msg)
