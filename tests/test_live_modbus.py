"""Integration tests that use actual socket connections."""

import asyncio
import contextlib
import json
import socket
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
    from collections.abc import AsyncGenerator

    from homeassistant.core import HomeAssistant


@contextlib.asynccontextmanager
async def simulator(register_data: dict[str, list[int]]) -> AsyncGenerator[int]:
    """Run the Modbus simulator on a free local port and yield the port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    server_task = asyncio.create_task(run_server("127.0.0.1", port, register_data))
    try:
        for _ in range(50):
            with contextlib.suppress(OSError):
                _reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                await writer.wait_closed()
                break
            await asyncio.sleep(0.05)
        yield port
    finally:
        server_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await server_task


@pytest.mark.enable_socket
async def test_live_modbus_connection(mock_registers):
    """Test reading registers from the simulator over a real connection."""
    _register_name, register_data = mock_registers

    async with simulator(register_data) as port:
        client = KomfoventModbusClient("127.0.0.1", port)
        try:
            assert await client.connect()
            data = await client.read(registers.REG_POWER, 34)
            assert len(data) == 29
        finally:
            await client.close()


@pytest.mark.enable_socket
async def test_live_coordinator(hass: HomeAssistant, mock_registers):
    """Test a coordinator refresh against the simulator over a real connection."""
    register_name, register_data = mock_registers
    controller = Controller[register_name.split("_registers_")[0]]

    async with simulator(register_data) as port:
        mock_config_entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_HOST: "127.0.0.1", CONF_PORT: port},
            entry_id="test_entry_id",
        )
        coordinator = KomfoventCoordinator(hass, config_entry=mock_config_entry)
        try:
            await coordinator.connect()
            await coordinator.async_refresh()
        finally:
            await coordinator.client.close()

    assert coordinator.last_update_success
    assert coordinator.data[1] == register_data["1"][0]
    assert (
        coordinator.data[1000]
        == (register_data["1000"][0] << 16) + register_data["1000"][1]
    )
    assert coordinator.controller == controller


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

    async with simulator(register_data) as server_port:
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
