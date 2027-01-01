"""Tests for the Komfovent coordinator."""

from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util.dt import utcnow
from pymodbus import ModbusException
from pytest_homeassistant.common import MockConfigEntry

from custom_components.komfovent.const import BITMASK_FAN, DOMAIN
from custom_components.komfovent.coordinator import KomfoventCoordinator
from custom_components.komfovent.registers import (
    REG_EXTRACT_AQ_1,
    REG_EXTRACT_AQ_2,
    REG_INDOOR_ABS_HUMIDITY,
    REG_OUTDOOR_ABS_HUMIDITY,
    REG_PANEL1_RH,
    REG_PANEL1_TEMP,
    REG_SPI,
    REG_STATUS,
    REG_SUPPLY_TEMP,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


@pytest.fixture
def mock_config_entry():
    """Create a mock config entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "127.0.0.1", CONF_PORT: 502},
        entry_id="test_entry_id",
    )


async def test_coordinator_updates_data(hass: HomeAssistant, mock_config_entry) -> None:
    """Test that the coordinator can update and process data."""
    # Create mock client with required async methods
    mock_client = AsyncMock()
    mock_client.connect = AsyncMock()  # Should not raise exception
    mock_client.read = AsyncMock(return_value={1: 42})

    # Patch the client class where it's used
    with patch(
        "custom_components.komfovent.coordinator.KomfoventModbusClient",
        return_value=mock_client,
    ):
        # Create and initialize coordinator
        coordinator = KomfoventCoordinator(hass, config_entry=mock_config_entry)

        # Test connection - should not raise
        await coordinator.connect()

        # Force a data update
        await coordinator.async_refresh()

        # Verify coordinator has data
        assert coordinator.data is not None

        # Verify the client was called correctly
        assert mock_client.connect.called
        assert mock_client.read.called


async def test_coordinator_handles_connection_failure(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """Test that the coordinator handles connection failures gracefully."""
    # Create mock client that fails to connect
    mock_client = AsyncMock()
    mock_client.connect = AsyncMock(side_effect=ConnectionError)
    mock_client.read = AsyncMock(return_value={1: 42})

    # Patch the client class where it's used
    with patch(
        "custom_components.komfovent.coordinator.KomfoventModbusClient",
        return_value=mock_client,
    ):
        # Create coordinator
        coordinator = KomfoventCoordinator(hass, config_entry=mock_config_entry)

        # Test connection - should raise
        with pytest.raises(ConnectionError):
            await coordinator.connect()


async def test_cooldown_delays_update(hass: HomeAssistant, mock_config_entry) -> None:
    """Test that cooldown delays the next update."""
    mock_client = AsyncMock()
    mock_client.connect = AsyncMock()
    mock_client.read = AsyncMock(return_value={1: 42})

    with (
        patch(
            "custom_components.komfovent.coordinator.KomfoventModbusClient",
            return_value=mock_client,
        ),
        patch(
            "custom_components.komfovent.coordinator.asyncio.sleep", new=AsyncMock()
        ) as mock_sleep,
    ):
        coordinator = KomfoventCoordinator(hass, config_entry=mock_config_entry)
        await coordinator.connect()

        # Set a 1 second cooldown
        coordinator.set_cooldown(1.0)

        # Trigger an update - should wait for cooldown
        await coordinator.async_refresh()

        # Verify sleep was called with approximately 1 second
        mock_sleep.assert_called_once()
        wait_time = mock_sleep.call_args[0][0]
        assert 0.9 < wait_time <= 1.0


async def test_paused_updates_keep_last_data(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """Test paused updates skip Modbus reads and keep the last data."""
    mock_client = AsyncMock()
    mock_client.connect = AsyncMock()
    mock_client.read = AsyncMock(return_value={1: 42})

    with patch(
        "custom_components.komfovent.coordinator.KomfoventModbusClient",
        return_value=mock_client,
    ):
        coordinator = KomfoventCoordinator(hass, config_entry=mock_config_entry)
        await coordinator.connect()

        # Without data yet, a paused coordinator still performs the first read
        await coordinator.async_pause_updates()
        await coordinator.async_refresh()
        assert coordinator.data[1] == 42
        reads = mock_client.read.await_count

        mock_client.read.return_value = {1: 43}
        await coordinator.async_refresh()
        assert mock_client.read.await_count == reads
        assert coordinator.data[1] == 42
        assert coordinator.last_update_success is True

        # Pausing drops the connection, resuming reconnects once
        mock_client.close.assert_awaited_once()
        connects = mock_client.connect.await_count
        await coordinator.async_resume_updates()
        await coordinator.async_resume_updates()
        assert mock_client.connect.await_count == connects + 1

        await coordinator.async_refresh()
        assert mock_client.read.await_count > reads
        assert coordinator.data[1] == 43


class TestEmaFiltering:
    """Tests for EMA filtering in coordinator."""

    def test_ema_not_applied_when_disabled(
        self, hass: HomeAssistant, mock_config_entry
    ) -> None:
        """Test EMA is not applied when time constant is 0."""
        with patch(
            "custom_components.komfovent.coordinator.KomfoventModbusClient",
            return_value=AsyncMock(),
        ):
            coordinator = KomfoventCoordinator(
                hass, config_entry=mock_config_entry, ema_time_constant=0
            )
            coordinator.data = {REG_SUPPLY_TEMP: 200}
            coordinator.last_update_success_time = utcnow() - timedelta(seconds=30)

            data = {REG_SUPPLY_TEMP: 250}
            coordinator._apply_ema_on_update_data(data)

            # Value should remain unchanged (no filtering)
            assert data[REG_SUPPLY_TEMP] == 250

    def test_ema_not_applied_when_no_previous_data(
        self, hass: HomeAssistant, mock_config_entry
    ) -> None:
        """Test EMA is not applied on first update."""
        with patch(
            "custom_components.komfovent.coordinator.KomfoventModbusClient",
            return_value=AsyncMock(),
        ):
            coordinator = KomfoventCoordinator(
                hass, config_entry=mock_config_entry, ema_time_constant=300
            )
            # Deliberately simulate the pre-first-refresh state.
            coordinator.data = None  # ty: ignore[invalid-assignment]
            coordinator.last_update_success_time = utcnow() - timedelta(seconds=30)

            data = {REG_SUPPLY_TEMP: 250}
            coordinator._apply_ema_on_update_data(data)

            # Value should remain unchanged
            assert data[REG_SUPPLY_TEMP] == 250

    def test_ema_not_applied_when_no_last_update_time(
        self, hass: HomeAssistant, mock_config_entry
    ) -> None:
        """Test EMA is not applied when last_update_success_time is None."""
        with patch(
            "custom_components.komfovent.coordinator.KomfoventModbusClient",
            return_value=AsyncMock(),
        ):
            coordinator = KomfoventCoordinator(
                hass, config_entry=mock_config_entry, ema_time_constant=300
            )
            coordinator.data = {REG_SUPPLY_TEMP: 200}
            coordinator.last_update_success_time = None

            data = {REG_SUPPLY_TEMP: 250}
            coordinator._apply_ema_on_update_data(data)

            # Value should remain unchanged
            assert data[REG_SUPPLY_TEMP] == 250

    @pytest.mark.parametrize(
        ("register", "previous", "current", "expected"),
        [
            (REG_SUPPLY_TEMP, 200, 250, 204.5),
            (REG_SUPPLY_TEMP, -100, 156, -76.7),
            (REG_SUPPLY_TEMP, -32768, 250, 250),
            (REG_SUPPLY_TEMP, 200, -32768, -32768),
            (REG_PANEL1_RH, -100, 45, 45),
            (REG_PANEL1_RH, 156, 45, 45),
            (REG_EXTRACT_AQ_1, 32768, 600, 600),
            (REG_EXTRACT_AQ_2, 32768, 45, 45),
            (REG_EXTRACT_AQ_2, 45, 32768, 32768),
            (REG_INDOOR_ABS_HUMIDITY, 65534, 800, 800),
            (REG_OUTDOOR_ABS_HUMIDITY, 65535, 300, 300),
        ],
    )
    def test_ema_applied_when_enabled(
        self,
        hass: HomeAssistant,
        mock_config_entry,
        register,
        previous,
        current,
        expected,
    ) -> None:
        """Test EMA filtering is applied between valid measurements only."""
        with patch(
            "custom_components.komfovent.coordinator.KomfoventModbusClient",
            return_value=AsyncMock(),
        ):
            coordinator = KomfoventCoordinator(
                hass, config_entry=mock_config_entry, ema_time_constant=300
            )
            coordinator.data = {register: previous}
            coordinator.last_update_success_time = utcnow() - timedelta(seconds=30)

            data = {register: current}
            coordinator._apply_ema_on_update_data(data)

            # Value should be filtered (between previous and current)
            # With tau=300, dt=30: alpha = 30/(300+30) = 0.0909
            # filtered = 0.0909 * 250 + 0.9091 * 200 = 204.5
            assert data[register] == pytest.approx(expected, rel=0.01)

    def test_ema_skips_registers_not_in_data(
        self, hass: HomeAssistant, mock_config_entry
    ) -> None:
        """Test EMA only processes registers present in data."""
        with patch(
            "custom_components.komfovent.coordinator.KomfoventModbusClient",
            return_value=AsyncMock(),
        ):
            coordinator = KomfoventCoordinator(
                hass, config_entry=mock_config_entry, ema_time_constant=300
            )
            coordinator.data = {REG_SUPPLY_TEMP: 200}
            coordinator.last_update_success_time = utcnow() - timedelta(seconds=30)

            # Data without any EMA registers
            data = {999: 100}
            coordinator._apply_ema_on_update_data(data)

            # Non-EMA register should remain unchanged
            assert data[999] == 100

    @pytest.mark.parametrize(
        ("previous_status", "status", "expected_spi"),
        [
            (BITMASK_FAN, 0, 0),
            (0, BITMASK_FAN, 0),
            (BITMASK_FAN, BITMASK_FAN, 272.7),
            (0, 0, 272.7),
            (None, BITMASK_FAN, 272.7),
            (BITMASK_FAN, None, 272.7),
            (None, None, 272.7),
        ],
    )
    def test_ema_reset_on_flow_change(
        self,
        hass: HomeAssistant,
        mock_config_entry,
        previous_status,
        status,
        expected_spi,
    ) -> None:
        """Test flow-dependent registers skip EMA when the fans start or stop."""
        with patch(
            "custom_components.komfovent.coordinator.KomfoventModbusClient",
            return_value=AsyncMock(),
        ):
            coordinator = KomfoventCoordinator(
                hass, config_entry=mock_config_entry, ema_time_constant=300
            )
            coordinator.data = {
                REG_SPI: 300,
                REG_SUPPLY_TEMP: 200,
                REG_PANEL1_TEMP: 200,
            }
            if previous_status is not None:
                coordinator.data[REG_STATUS] = previous_status
            coordinator.last_update_success_time = utcnow() - timedelta(seconds=30)

            data = {REG_SPI: 0, REG_SUPPLY_TEMP: 250, REG_PANEL1_TEMP: 250}
            if status is not None:
                data[REG_STATUS] = status
            coordinator._apply_ema_on_update_data(data)

            assert data[REG_SPI] == pytest.approx(expected_spi, rel=0.01)
            assert data[REG_SUPPLY_TEMP] == pytest.approx(204.5, rel=0.01)
            assert data[REG_PANEL1_TEMP] == pytest.approx(204.5, rel=0.01)

    def test_ema_resumes_after_flow_change(
        self, hass: HomeAssistant, mock_config_entry
    ) -> None:
        """Test filtering continues from the raw value after a reset."""
        with patch(
            "custom_components.komfovent.coordinator.KomfoventModbusClient",
            return_value=AsyncMock(),
        ):
            coordinator = KomfoventCoordinator(
                hass, config_entry=mock_config_entry, ema_time_constant=300
            )
            coordinator.data = {REG_STATUS: 0, REG_SPI: 0}
            coordinator.last_update_success_time = utcnow() - timedelta(seconds=30)

            data = {REG_STATUS: BITMASK_FAN, REG_SPI: 300}
            coordinator._apply_ema_on_update_data(data)
            assert data[REG_SPI] == 300

            coordinator.data = data
            data = {REG_STATUS: BITMASK_FAN, REG_SPI: 400}
            coordinator._apply_ema_on_update_data(data)
            assert data[REG_SPI] == pytest.approx(309.1, rel=0.01)


async def test_failed_update_resets_connection(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """Test a failed poll resets the connection before raising UpdateFailed."""
    coordinator = KomfoventCoordinator(hass, config_entry=mock_config_entry)
    with (
        patch.object(coordinator.client, "read", side_effect=ModbusException("x")),
        patch.object(coordinator.client, "reset_connection") as reset,
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    reset.assert_awaited_once_with()
