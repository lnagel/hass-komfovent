"""Tests for Komfovent services."""

import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import call, patch

import pytest
import yaml
from homeassistant.components.select import SelectEntityDescription
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import _SERVICES_SCHEMA
from homeassistant.loader import DATA_CUSTOM_COMPONENTS
from homeassistant.setup import async_setup_component
from probatio import Invalid
from pytest_homeassistant.common import MockConfigEntry, async_test_home_assistant

from custom_components.komfovent import registers
from custom_components.komfovent.climate import KomfoventClimate
from custom_components.komfovent.const import (
    ALARM_RESET_COMMAND,
    DOMAIN,
    Controller,
    OperationMode,
)
from custom_components.komfovent.coordinator import KomfoventRuntimeData
from custom_components.komfovent.select import KomfoventOperationModeSelect
from custom_components.komfovent.services import (
    DEFAULT_MODE_TIMER,
    SETTABLE_MODES,
    async_setup_services,
    clean_filters_calibration,
    clear_active_alarms,
    set_operation_mode,
    set_system_time,
)

COMPONENT_DIR = Path(__file__).parent.parent / "custom_components" / "komfovent"
SERVICE_NAMES = (
    "clear_active_alarms",
    "clean_filters_calibration",
    "set_operation_mode",
    "set_system_time",
)

# ==================== Data Tables ====================

STANDARD_MODES = [
    ("away", OperationMode.AWAY),
    ("normal", OperationMode.NORMAL),
    ("intensive", OperationMode.INTENSIVE),
    ("boost", OperationMode.BOOST),
]

TIMER_MODES = [
    ("kitchen", registers.REG_KITCHEN_TIMER),
    ("fireplace", registers.REG_FIREPLACE_TIMER),
    ("override", registers.REG_OVERRIDE_TIMER),
]

# ==================== Tests ====================


async def test_clear_active_alarms(mock_coordinator):
    """Test clear_active_alarms writes reset command to alarm count register."""
    await clear_active_alarms(mock_coordinator)
    mock_coordinator.client.write.assert_called_once_with(
        registers.REG_ACTIVE_ALARMS_COUNT, ALARM_RESET_COMMAND
    )
    mock_coordinator.set_cooldown.assert_called_once_with(1.0)
    mock_coordinator.async_request_refresh.assert_called_once()


async def test_clean_filters_calibration(mock_coordinator):
    """Test clean_filters_calibration writes to register."""
    await clean_filters_calibration(mock_coordinator)
    mock_coordinator.client.write.assert_called_once_with(
        registers.REG_CLEAN_FILTERS, 1
    )


async def test_set_operation_mode_off(mock_coordinator):
    """Test OFF mode sets power to 0."""
    await set_operation_mode(mock_coordinator, "off")
    mock_coordinator.client.write.assert_called_once_with(registers.REG_POWER, 0)


async def test_set_operation_mode_air_quality(mock_coordinator):
    """Test AIR_QUALITY mode enables auto mode."""
    await set_operation_mode(mock_coordinator, "air_quality")
    mock_coordinator.client.write.assert_called_once_with(registers.REG_AUTO_MODE, 1)


@pytest.mark.parametrize(("mode_name", "mode_enum"), STANDARD_MODES)
async def test_standard_modes(mock_coordinator, mode_name, mode_enum):
    """Test standard modes write to operation mode register."""
    await set_operation_mode(mock_coordinator, mode_name)
    mock_coordinator.client.write.assert_called_once_with(
        registers.REG_OPERATION_MODE, mode_enum.value
    )


@pytest.mark.parametrize(("mode", "timer_reg"), TIMER_MODES)
async def test_timer_modes_with_minutes(mock_coordinator, mode, timer_reg):
    """Test timer modes write provided minutes."""
    await set_operation_mode(mock_coordinator, mode, minutes=30)
    mock_coordinator.client.write.assert_called_once_with(timer_reg, 30)


@pytest.mark.parametrize(("mode", "timer_reg"), TIMER_MODES)
async def test_timer_modes_use_existing(mock_coordinator, mode, timer_reg):
    """Test timer modes use existing timer value."""
    mock_coordinator.data = {timer_reg: 45}
    await set_operation_mode(mock_coordinator, mode)
    mock_coordinator.client.write.assert_called_once_with(timer_reg, 45)


@pytest.mark.parametrize(("mode", "timer_reg"), TIMER_MODES)
async def test_timer_modes_use_default(mock_coordinator, mode, timer_reg):
    """Test timer modes use default when no value available."""
    mock_coordinator.data = {}
    await set_operation_mode(mock_coordinator, mode)
    mock_coordinator.client.write.assert_called_once_with(timer_reg, DEFAULT_MODE_TIMER)


async def test_case_insensitive_mode(mock_coordinator):
    """Test mode names are case insensitive."""
    await set_operation_mode(mock_coordinator, "AWAY")
    mock_coordinator.client.write.assert_called_once_with(
        registers.REG_OPERATION_MODE, OperationMode.AWAY.value
    )


@pytest.mark.parametrize("mode", ["standby", "holiday", "", "turbo"])
async def test_set_operation_mode_rejects_mode(mock_coordinator, mode):
    """Modes that cannot be set raise a translated ServiceValidationError (#285)."""
    with pytest.raises(ServiceValidationError) as exc_info:
        await set_operation_mode(mock_coordinator, mode)
    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "invalid_operation_mode"
    placeholders = exc_info.value.translation_placeholders or {}
    assert placeholders["mode"] == mode
    message = json.loads((COMPONENT_DIR / "translations/en.json").read_text())[
        "exceptions"
    ]["invalid_operation_mode"]["message"]
    assert set(re.findall(r"{(\w+)}", message)) == set(placeholders)
    mock_coordinator.client.write.assert_not_called()
    mock_coordinator.async_request_refresh.assert_not_called()


@pytest.mark.parametrize(
    "mode", ["off", "air_quality", "away", "normal", "intensive", "BOOST"]
)
async def test_set_operation_mode_rejects_minutes(mock_coordinator, mode):
    """Minutes with a mode that has no timer raise a translated error."""
    with pytest.raises(ServiceValidationError) as exc_info:
        await set_operation_mode(mock_coordinator, mode, minutes=30)
    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "minutes_not_supported"
    placeholders = exc_info.value.translation_placeholders or {}
    assert placeholders == {
        "mode": mode.lower(),
        "modes": "kitchen, fireplace, override",
    }
    message = json.loads((COMPONENT_DIR / "translations/en.json").read_text())[
        "exceptions"
    ]["minutes_not_supported"]["message"]
    assert set(re.findall(r"{(\w+)}", message)) == set(placeholders)
    mock_coordinator.client.write.assert_not_called()
    mock_coordinator.async_request_refresh.assert_not_called()


async def test_set_system_time_legacy_c6_writes_29_30_31(mock_coordinator):
    """Legacy C6 firmware (func_version < 21) writes regs 29/30/31, not 33."""
    mock_coordinator.hass.config.time_zone = "UTC"
    mock_coordinator.controller = Controller.C6
    mock_coordinator.func_version = 20

    frozen = datetime(2026, 5, 18, 14, 35, 12, tzinfo=UTC)
    with patch("custom_components.komfovent.services.datetime") as mock_datetime:
        mock_datetime.now.return_value = frozen
        await set_system_time(mock_coordinator)

    assert mock_coordinator.client.write.call_args_list == [
        call(registers.REG_TIME, (14 << 8) | 35),
        call(registers.REG_YEAR, 2026),
        call(registers.REG_MONTH_DAY, (5 << 8) | 18),
    ]


@pytest.mark.parametrize(
    ("controller", "func_version"),
    [
        (Controller.C6, 21),  # boundary: first version where reg 33 is RW
        (Controller.C6, 67),  # typical modern C6
        (Controller.C6M, 20),  # C6M is unaffected by the C6-only fix
        (Controller.C6M, 71),  # typical modern C6M
        (Controller.C8, 20),  # C8 is unaffected even at low func_version
        (Controller.C8, 27),  # typical C8
    ],
)
async def test_set_system_time_writes_epoch(mock_coordinator, controller, func_version):
    """All non-legacy-C6 combinations write the 32-bit REG_EPOCH_TIME."""
    mock_coordinator.hass.config.time_zone = "UTC"
    mock_coordinator.controller = controller
    mock_coordinator.func_version = func_version

    await set_system_time(mock_coordinator)

    mock_coordinator.client.write.assert_called_once()
    reg, value = mock_coordinator.client.write.call_args[0]
    assert reg == registers.REG_EPOCH_TIME
    assert isinstance(value, int)
    assert value > 0


# ==================== Service calls through a real Home Assistant ====================


@pytest.fixture
async def real_hass(tmp_path):
    """Return a real Home Assistant instance (conftest's hass is a MagicMock)."""
    async with async_test_home_assistant(
        asyncio.get_running_loop(), config_dir=str(tmp_path)
    ) as hass:
        yield hass
        await hass.async_stop(force=True)


@pytest.fixture
async def device_id(real_hass, mock_coordinator, mock_config_entry):
    """Register the services and a loaded Komfovent device; return its id."""
    mock_config_entry.add_to_hass(real_hass)
    mock_config_entry.runtime_data = KomfoventRuntimeData(coordinator=mock_coordinator)
    mock_config_entry.mock_state(real_hass, ConfigEntryState.LOADED)
    device = dr.async_get(real_hass).async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, mock_config_entry.entry_id)},
    )
    async_setup_services(real_hass)
    return device.id


async def _call(hass, service_name, data):
    await hass.services.async_call(DOMAIN, service_name, data, blocking=True)


async def test_registers_all_services(real_hass):
    """All services are registered with a schema."""
    async_setup_services(real_hass)
    services = real_hass.services.async_services_for_domain(DOMAIN)
    assert set(services) == set(SERVICE_NAMES)
    assert all(service.schema is not None for service in services.values())


@pytest.mark.parametrize(
    ("service_name", "data", "expected_write"),
    [
        (
            "clear_active_alarms",
            {},
            call(registers.REG_ACTIVE_ALARMS_COUNT, ALARM_RESET_COMMAND),
        ),
        ("clean_filters_calibration", {}, call(registers.REG_CLEAN_FILTERS, 1)),
        (
            "set_operation_mode",
            {"mode": "normal"},
            call(registers.REG_OPERATION_MODE, OperationMode.NORMAL.value),
        ),
        (
            "set_operation_mode",
            {"mode": "BOOST"},
            call(registers.REG_OPERATION_MODE, OperationMode.BOOST.value),
        ),
        (
            "set_operation_mode",
            {"mode": "kitchen", "minutes": "45"},
            call(registers.REG_KITCHEN_TIMER, 45),
        ),
        (
            "set_operation_mode",
            {"mode": "override", "minutes": 30.0},
            call(registers.REG_OVERRIDE_TIMER, 30),
        ),
        (
            "set_operation_mode",
            {"mode": "off"},
            call(registers.REG_POWER, 0),
        ),
    ],
)
async def test_service_call(
    real_hass, device_id, mock_coordinator, service_name, data, expected_write
):
    """Valid service calls are coerced by the schema and write to the unit."""
    await _call(real_hass, service_name, {"device_id": device_id, **data})
    assert mock_coordinator.client.write.call_args_list == [expected_write]


async def test_set_system_time_service(real_hass, device_id, mock_coordinator):
    """set_system_time resolves the device and writes the clock."""
    await _call(real_hass, "set_system_time", {"device_id": device_id})
    mock_coordinator.client.write.assert_called_once()
    assert mock_coordinator.client.write.call_args[0][0] == registers.REG_EPOCH_TIME


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"mode": ""}, id="empty_mode_issue_285"),
        pytest.param({"mode": "turbo"}, id="unknown_mode"),
        pytest.param({"mode": 2}, id="numeric_mode"),
        pytest.param({"mode": "standby"}, id="read_only_mode_standby"),
        pytest.param({"mode": "holiday"}, id="read_only_mode_holiday"),
        pytest.param({}, id="missing_mode"),
        pytest.param({"mode": "kitchen", "minutes": "abc"}, id="minutes_not_int"),
        pytest.param({"mode": "kitchen", "minutes": 0}, id="minutes_below_range"),
        pytest.param({"mode": "kitchen", "minutes": 301}, id="minutes_above_range"),
        pytest.param({"mode": "normal", "foo": 1}, id="unknown_key"),
    ],
)
async def test_set_operation_mode_invalid_data(
    real_hass, device_id, mock_coordinator, data
):
    """Invalid data is rejected by the schema before anything is written."""
    with pytest.raises(Invalid):
        await _call(real_hass, "set_operation_mode", {"device_id": device_id, **data})
    mock_coordinator.client.write.assert_not_called()


@pytest.mark.parametrize("service_name", SERVICE_NAMES)
@pytest.mark.parametrize(
    "data",
    [
        pytest.param({}, id="missing"),
        pytest.param({"device_id": ["a", "b"]}, id="list"),
    ],
)
async def test_invalid_device_id(real_hass, device_id, service_name, data):
    """device_id is a required single device id."""
    if service_name == "set_operation_mode":
        data = {"mode": "normal", **data}
    with pytest.raises(Invalid) as exc_info:
        await _call(real_hass, service_name, data)
    assert exc_info.value.path == ["device_id"]


async def test_service_rejects_minutes_without_timer(
    real_hass, device_id, mock_coordinator
):
    """A service call with minutes for a mode without a timer fails cleanly."""
    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(
            real_hass,
            "set_operation_mode",
            {"device_id": device_id, "mode": "normal", "minutes": 30},
        )
    assert exc_info.value.translation_key == "minutes_not_supported"
    mock_coordinator.client.write.assert_not_called()


async def test_unknown_device(real_hass, device_id, mock_coordinator):
    """An unknown device raises instead of silently doing nothing."""
    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(real_hass, "clear_active_alarms", {"device_id": "unknown"})
    assert exc_info.value.translation_key == "service_device_not_found"
    mock_coordinator.client.write.assert_not_called()


async def test_device_of_other_integration(real_hass, device_id, mock_coordinator):
    """A device that is not a Komfovent device is rejected."""
    other = MockConfigEntry(domain="other", entry_id="other_entry")
    other.add_to_hass(real_hass)
    other_device = dr.async_get(real_hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("other", "x")}
    )
    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(real_hass, "clear_active_alarms", {"device_id": other_device.id})
    assert exc_info.value.translation_key == "service_device_wrong_domain"
    mock_coordinator.client.write.assert_not_called()


async def test_device_entry_not_loaded(
    real_hass, device_id, mock_coordinator, mock_config_entry
):
    """A device whose config entry is not loaded is rejected."""
    mock_config_entry.mock_state(real_hass, ConfigEntryState.SETUP_RETRY)
    with pytest.raises(ServiceValidationError) as exc_info:
        await _call(real_hass, "clear_active_alarms", {"device_id": device_id})
    assert exc_info.value.translation_key == "service_config_entry_not_loaded"
    mock_coordinator.client.write.assert_not_called()


# ==================== Service descriptions and translations ====================


@pytest.mark.parametrize("translation_file", ["strings.json", "translations/en.json"])
def test_service_translations(translation_file):
    """Every service and field in services.yaml has a name and description."""
    services_yaml = yaml.safe_load((COMPONENT_DIR / "services.yaml").read_text())
    strings = json.loads((COMPONENT_DIR / translation_file).read_text())

    assert set(services_yaml) == set(SERVICE_NAMES)
    assert set(strings["services"]) == set(services_yaml)
    for name, description in services_yaml.items():
        translated = strings["services"][name]
        assert translated["name"]
        assert translated["description"]
        for field in description["fields"]:
            assert translated["fields"][field]["name"]
            assert translated["fields"][field]["description"]

    mode_selector = services_yaml["set_operation_mode"]["fields"]["mode"]["selector"]
    options = mode_selector["select"]["options"]
    key = mode_selector["select"]["translation_key"]
    assert set(strings["selector"][key]["options"]) == set(options)
    assert "invalid_operation_mode" in strings["exceptions"]


def test_services_yaml_valid():
    """services.yaml passes Home Assistant's own validation."""
    services_yaml = yaml.safe_load((COMPONENT_DIR / "services.yaml").read_text())
    assert _SERVICES_SCHEMA(services_yaml) is not None


def test_mode_options_match_schema():
    """The mode selector offers exactly the modes the schema accepts."""
    services_yaml = yaml.safe_load((COMPONENT_DIR / "services.yaml").read_text())
    options = services_yaml["set_operation_mode"]["fields"]["mode"]["selector"][
        "select"
    ]["options"]
    assert options == [mode.name.lower() for mode in SETTABLE_MODES]


def test_service_icons():
    """Every registered service has an icon."""
    icons = json.loads((COMPONENT_DIR / "icons.json").read_text())
    assert set(icons["services"]) == set(SERVICE_NAMES)


# ==================== Setup and entity paths ====================


async def test_setup_component_registers_services(real_hass):
    """Home Assistant setting up the integration registers the services."""
    real_hass.data.pop(DATA_CUSTOM_COMPONENTS, None)
    assert await async_setup_component(real_hass, DOMAIN, {})
    assert set(real_hass.services.async_services_for_domain(DOMAIN)) == set(
        SERVICE_NAMES
    )


@pytest.mark.parametrize("mode", ["standby", "holiday"])
async def test_operation_mode_select_read_only_mode(mock_coordinator, mode):
    """Selecting a mode the unit only reports raises a clean error."""
    description = SelectEntityDescription(
        key="operation_mode", options=[m.name.lower() for m in OperationMode]
    )
    select = KomfoventOperationModeSelect(
        mock_coordinator, registers.REG_OPERATION_MODE, OperationMode, description
    )
    with pytest.raises(ServiceValidationError):
        await select.async_select_option(mode)
    mock_coordinator.client.write.assert_not_called()


@pytest.mark.parametrize("mode", ["standby", "holiday"])
async def test_climate_read_only_preset(mock_coordinator, mode):
    """Setting a preset the unit only reports raises a clean error."""
    with pytest.raises(ServiceValidationError):
        await KomfoventClimate(mock_coordinator).async_set_preset_mode(mode)
    mock_coordinator.client.write.assert_not_called()
