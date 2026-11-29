"""Integration tests that use actual socket connections."""

import asyncio
import contextlib
import json
import random
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from homeassistant.const import CONF_HOST, CONF_PORT
from pymodbus import ModbusException
from pytest_homeassistant.common import MockConfigEntry

from custom_components.komfovent import registers
from custom_components.komfovent.const import DOMAIN, Controller
from custom_components.komfovent.coordinator import KomfoventCoordinator
from custom_components.komfovent.modbus import KomfoventModbusClient
from scripts.modbus_server import run_server

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


@pytest.mark.enable_socket
@pytest.mark.asyncio
async def test_live_modbus_connection(hass: HomeAssistant, mock_registers):
    """
    Test actual connection to modbus server.

    This test requires a running modbus server and will be skipped by default.
    To run: pytest tests/test_live_modbus.py -v --socket-enabled
    """
    _register_name, register_data = mock_registers

    # Use non-privileged port for testing
    test_port = random.randint(1024, 50000)
    server_task = asyncio.create_task(run_server("127.0.0.1", test_port, register_data))

    # Wait for server to start
    await asyncio.sleep(0.1)

    # Create and connect to the server
    client = KomfoventModbusClient("127.0.0.1", test_port)

    try:
        # Test connection - should not raise
        await client.connect()

        # Read some registers
        data = await client.read(registers.REG_POWER, 34)

        # Verify we got data back
        assert data
        assert len(data) == 29

    finally:
        # Clean up
        await client.close()
        server_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await server_task


@pytest.mark.enable_socket
@pytest.mark.asyncio
async def test_live_coordinator(hass: HomeAssistant, mock_registers):
    """
    Test coordinator with actual modbus server.

    This test requires a running modbus server and will be skipped by default.
    To run: pytest tests/test_live_modbus.py -v --socket-enabled
    """
    register_name, register_data = mock_registers
    controller = Controller[register_name.split("_registers_")[0]]

    # Use non-privileged port for testing
    test_port = random.randint(1024, 50000)
    server_task = asyncio.create_task(run_server("127.0.0.1", test_port, register_data))

    # Wait for server to start
    await asyncio.sleep(0.1)

    # Create mock config entry
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "127.0.0.1", CONF_PORT: test_port},
        entry_id="test_entry_id",
    )

    # Create coordinator
    coordinator = KomfoventCoordinator(hass, config_entry=mock_config_entry)

    try:
        # Connect - should not raise
        await coordinator.connect()

        # Update data
        await coordinator.async_refresh()

        # Verify data
        assert coordinator.data is not None
        assert len(coordinator.data) > 0

        # Verify 16-bit register
        assert coordinator.data[1] == register_data["1"][0]

        # Verify 32-bit register
        assert (
            coordinator.data[1000]
            == (register_data["1000"][0] << 16) + register_data["1000"][1]
        )

        # Verify controller type
        assert coordinator.controller == controller

    finally:
        # Ensure client is closed
        if hasattr(coordinator, "client") and coordinator.client:
            await coordinator.client.close()
        server_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await server_task


class LinkProxy:
    """TCP relay to the simulator whose link can go down like a pulled cable."""

    def __init__(self, target_port: int) -> None:
        """Initialize the relay."""
        self.target_port = target_port
        self.port = 0
        self._server: asyncio.Server | None = None
        self._links: list[dict[str, bool]] = []
        self._writers: list[asyncio.StreamWriter] = []

    async def up(self) -> None:
        """Accept new connections again; connections cut by down() stay dead."""
        self._server = await asyncio.start_server(self._relay, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def down(self) -> None:
        """Refuse new connections and silently drop traffic on open ones."""
        for link in self._links:
            link["up"] = False
        if self._server:
            self._server.close()

    async def close(self) -> None:
        """Take the link down and end all relayed connections."""
        await self.down()
        for writer in self._writers:
            writer.close()
        await asyncio.sleep(0.1)

    async def _relay(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        link = {"up": True}
        self._links.append(link)
        target_reader, target_writer = await asyncio.open_connection(
            "127.0.0.1", self.target_port
        )
        self._writers += [writer, target_writer]

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            while data := await src.read(4096):
                if link["up"]:
                    dst.write(data)

        await asyncio.gather(
            pipe(reader, target_writer),
            pipe(target_reader, writer),
            return_exceptions=True,
        )


@pytest.mark.enable_socket
async def test_live_reconnect_after_link_drop():
    """
    Test polling recovers once the network is back after a failed reconnect.

    The open connection goes silent and new connections are refused while the
    link is down, so resetting the connection fails to reconnect (issue #282).
    """
    fixture = Path(__file__).parent / "fixtures" / "C6M_registers_0.json"
    register_data = json.loads(fixture.read_text())
    server_port = random.randint(1024, 50000)
    server_task = asyncio.create_task(
        run_server("127.0.0.1", server_port, register_data)
    )
    await asyncio.sleep(0.1)
    proxy = LinkProxy(server_port)
    await proxy.up()

    client = KomfoventModbusClient("127.0.0.1", proxy.port)
    client.client.ctx.comm_params.timeout_connect = 0.5
    client.client.ctx.retries = 0

    async def poll() -> None:
        try:
            await client.read(registers.REG_POWER, 34)
        except ModbusException:
            await client.reset_connection()
            raise

    try:
        assert await client.connect()
        await poll()

        await proxy.down()
        for _ in range(2):
            with pytest.raises(ModbusException):
                await poll()

        await proxy.up()
        await poll()
    finally:
        await client.close()
        await proxy.close()
        server_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await server_task
