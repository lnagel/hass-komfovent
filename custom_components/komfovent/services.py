"""Services for Komfovent integration."""

import zoneinfo
from datetime import datetime

import probatio
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service

from . import registers
from .const import ALARM_RESET_COMMAND, DOMAIN, Controller, OperationMode
from .coordinator import (
    FUNC_VER_EPOCH_TIME_RW,
    KomfoventConfigEntry,
    KomfoventCoordinator,
)

DEFAULT_MODE_TIMER = 60

SERVICE_CLEAR_ACTIVE_ALARMS = "clear_active_alarms"
SERVICE_CLEAN_FILTERS_CALIBRATION = "clean_filters_calibration"
SERVICE_SET_OPERATION_MODE = "set_operation_mode"
SERVICE_SET_SYSTEM_TIME = "set_system_time"

ATTR_MODE = "mode"
ATTR_MINUTES = "minutes"

# Modes that can be set; standby and holiday are reported by the unit only
SETTABLE_MODES = (
    OperationMode.OFF,
    OperationMode.AIR_QUALITY,
    OperationMode.AWAY,
    OperationMode.NORMAL,
    OperationMode.INTENSIVE,
    OperationMode.BOOST,
    OperationMode.KITCHEN,
    OperationMode.FIREPLACE,
    OperationMode.OVERRIDE,
)
MODE_TIMER_MIN = 1
MODE_TIMER_MAX = 300

DEVICE_SCHEMA = probatio.Schema({probatio.Required(ATTR_DEVICE_ID): cv.string})

SET_OPERATION_MODE_SCHEMA = DEVICE_SCHEMA.extend(
    {
        probatio.Required(ATTR_MODE): probatio.All(
            cv.string,
            probatio.Lower,
            probatio.In([mode.name.lower() for mode in SETTABLE_MODES]),
        ),
        probatio.Optional(ATTR_MINUTES): probatio.All(
            probatio.Coerce(int), probatio.Range(min=MODE_TIMER_MIN, max=MODE_TIMER_MAX)
        ),
    }
)

TIMER_REGISTERS = {
    OperationMode.KITCHEN: registers.REG_KITCHEN_TIMER,
    OperationMode.FIREPLACE: registers.REG_FIREPLACE_TIMER,
    OperationMode.OVERRIDE: registers.REG_OVERRIDE_TIMER,
}


async def clear_active_alarms(coordinator: KomfoventCoordinator) -> None:
    """Reset active alarms and restore previous mode."""
    await coordinator.client.write(
        registers.REG_ACTIVE_ALARMS_COUNT, ALARM_RESET_COMMAND
    )
    coordinator.set_cooldown(1.0)
    await coordinator.async_request_refresh()


async def clean_filters_calibration(coordinator: KomfoventCoordinator) -> None:
    """Reset filters counter."""
    await coordinator.client.write(registers.REG_CLEAN_FILTERS, 1)


async def set_operation_mode(
    coordinator: KomfoventCoordinator, mode: str, minutes: int | None = None
) -> None:
    """
    Set operation mode on the Komfovent unit.

    Raises ServiceValidationError for a mode that cannot be set, or for
    minutes given with a mode that has no timer.
    """
    try:
        operation_mode = OperationMode[mode.upper()]
    except KeyError:
        operation_mode = None
    if operation_mode not in SETTABLE_MODES:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_operation_mode",
            translation_placeholders={
                "mode": mode,
                "modes": ", ".join(m.name.lower() for m in SETTABLE_MODES),
            },
        )
    if minutes is not None and operation_mode not in TIMER_REGISTERS:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="minutes_not_supported",
            translation_placeholders={
                "mode": operation_mode.name.lower(),
                "modes": ", ".join(m.name.lower() for m in TIMER_REGISTERS),
            },
        )

    if operation_mode == OperationMode.OFF:
        await coordinator.client.write(registers.REG_POWER, 0)
    elif operation_mode == OperationMode.AIR_QUALITY:
        await coordinator.client.write(registers.REG_AUTO_MODE, 1)
    elif operation_mode in TIMER_REGISTERS:
        register = TIMER_REGISTERS[operation_mode]
        await coordinator.client.write(
            register,
            minutes or coordinator.data.get(register) or DEFAULT_MODE_TIMER,
        )
    else:
        await coordinator.client.write(
            registers.REG_OPERATION_MODE, operation_mode.value
        )

    # Set cooldown to allow the controller to process the command before next poll
    coordinator.set_cooldown(1.0)

    # Refresh the coordinator data to reflect the changes
    await coordinator.async_request_refresh()


async def set_system_time(coordinator: KomfoventCoordinator) -> None:
    """Set system time on the Komfovent unit."""
    local_tz = zoneinfo.ZoneInfo(str(coordinator.hass.config.time_zone))
    now = datetime.now(tz=local_tz)

    if (
        coordinator.controller == Controller.C6
        and coordinator.func_version < FUNC_VER_EPOCH_TIME_RW
    ):
        # Legacy C6 firmware: REG_EPOCH_TIME is RO. Use the RW registers
        # documented in MODBUS_C6.md instead. REG_WEEK_DAY (32) is derived
        # by the controller.
        await coordinator.client.write(registers.REG_TIME, (now.hour << 8) | now.minute)
        await coordinator.client.write(registers.REG_YEAR, now.year)
        await coordinator.client.write(
            registers.REG_MONTH_DAY, (now.month << 8) | now.day
        )
        return

    local_epoch = datetime(1970, 1, 1, tzinfo=local_tz)
    local_time = int((now - local_epoch).total_seconds())
    await coordinator.client.write(registers.REG_EPOCH_TIME, local_time)


@callback
def _get_coordinator(call: ServiceCall) -> KomfoventCoordinator:
    """
    Return the coordinator of the Komfovent device targeted by a service call.

    Raises ServiceValidationError if the device is unknown, is not a Komfovent
    device, or its config entry is not loaded.
    """
    entry: KomfoventConfigEntry
    _device, entry = service.async_get_device_and_config_entry(
        call.hass, DOMAIN, call.data[ATTR_DEVICE_ID]
    )
    return entry.runtime_data.coordinator


async def _async_clear_active_alarms(call: ServiceCall) -> None:
    """Handle the clear active alarms service call."""
    await clear_active_alarms(_get_coordinator(call))


async def _async_clean_filters_calibration(call: ServiceCall) -> None:
    """Handle the clean filters calibration service call."""
    await clean_filters_calibration(_get_coordinator(call))


async def _async_set_operation_mode(call: ServiceCall) -> None:
    """Handle the set operation mode service call."""
    await set_operation_mode(
        _get_coordinator(call), call.data[ATTR_MODE], call.data.get(ATTR_MINUTES)
    )


async def _async_set_system_time(call: ServiceCall) -> None:
    """Handle the set system time service call."""
    await set_system_time(_get_coordinator(call))


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Komfovent services once for the integration."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_CLEAR_ACTIVE_ALARMS,
        _async_clear_active_alarms,
        schema=DEVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CLEAN_FILTERS_CALIBRATION,
        _async_clean_filters_calibration,
        schema=DEVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_OPERATION_MODE,
        _async_set_operation_mode,
        schema=SET_OPERATION_MODE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_SYSTEM_TIME,
        _async_set_system_time,
        schema=DEVICE_SCHEMA,
    )
