from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import RemiAPI, RemiAPIAuthError, RemiAPIError
from .const import (
    DOMAIN,
    SERVICE_CREATE_ALARM,
    SERVICE_DELETE_ALARM,
    SERVICE_SNOOZE_ALARM,
    SERVICE_TRIGGER_ALARM,
    SERVICE_UPDATE_ALARM,
    build_alarm_key,
    _count_alarm_slugs,
)
from .coordinator import RemiCoordinator

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class RemiRuntimeData:
    """Runtime data for a single config entry."""

    api: RemiAPI
    devices: list[dict[str, Any]]
    coordinators: dict[str, RemiCoordinator]


# RemiConfigEntry type alias (Python 3.12+ syntax would be: type RemiConfigEntry = ConfigEntry[RemiRuntimeData])
RemiConfigEntry = ConfigEntry

# Service schemas
CREATE_ALARM_SCHEMA = vol.Schema(
    {
        vol.Required("time"): cv.string,
        vol.Optional("name"): cv.string,
        vol.Optional("enabled"): cv.boolean,
        vol.Optional("days"): vol.All(
            cv.ensure_list, [vol.All(vol.Coerce(int), vol.Range(min=0, max=6))]
        ),
    }
)

DELETE_ALARM_SCHEMA = vol.Schema(
    {
        vol.Required("alarm_id"): cv.string,
    }
)

UPDATE_ALARM_SCHEMA = vol.Schema(
    {
        vol.Required("alarm_id"): cv.string,
        vol.Optional("time"): cv.string,
        vol.Optional("enabled"): cv.boolean,
        vol.Optional("name"): cv.string,
        vol.Optional("days"): vol.All(
            cv.ensure_list, [vol.All(vol.Coerce(int), vol.Range(min=0, max=6))]
        ),
        vol.Optional("face"): cv.string,
        vol.Optional("brightness"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
    }
)

TRIGGER_ALARM_SCHEMA = vol.Schema(
    {
        vol.Required("alarm_id"): cv.string,
    }
)

SNOOZE_ALARM_SCHEMA = vol.Schema(
    {
        vol.Required("alarm_id"): cv.string,
        vol.Optional("duration"): vol.All(vol.Coerce(int), vol.Range(min=1, max=60)),
    }
)


async def async_setup(_hass: HomeAssistant, _config: dict[str, Any]) -> bool:
    """Set up the Remi integration."""
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RemiConfigEntry) -> bool:
    """Set up Rémi from a config entry."""
    session = async_get_clientsession(hass)
    api = RemiAPI(entry.data["username"], entry.data["password"], session=session)

    try:
        await api.login()
    except RemiAPIAuthError as err:
        raise ConfigEntryAuthFailed from err
    except RemiAPIError as err:
        msg = f"Error connecting to Rémi API: {err}"
        raise ConfigEntryNotReady(msg) from err
    except Exception as err:
        msg = f"Unexpected error: {err}"
        raise ConfigEntryNotReady(msg) from err

    scan_interval = entry.options.get("scan_interval", 60)

    devices = []
    coordinators = {}

    for remi in api.remis:
        remi_id = remi.get("objectId") if isinstance(remi, dict) else remi
        if not remi_id:
            continue

        try:
            device_info = await api.get_remi_info(remi_id)
            device_info["objectId"] = remi_id
            devices.append(device_info)

            coordinator = RemiCoordinator(
                hass,
                api,
                remi_id,
                device_info.get("name", "Rémi"),
                update_interval=scan_interval,
                entry=entry,
            )
            await coordinator.async_config_entry_first_refresh()
            coordinators[remi_id] = coordinator

        except Exception as e:
            _LOGGER.error("Failed to setup Remi device %s: %s", remi_id, e)

    if not coordinators:
        msg = "No Rémi devices could be initialized"
        raise ConfigEntryNotReady(msg)

    entry.runtime_data = RemiRuntimeData(
        api=api,
        devices=devices,
        coordinators=coordinators,
    )

    # Register alarm services once per domain (first entry wins).
    if not hass.services.has_service(DOMAIN, SERVICE_CREATE_ALARM):
        async_register_services(hass)

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    _migrate_alarm_unique_ids(hass, entry, coordinators)

    await hass.config_entries.async_forward_entry_setups(
        entry,
        [
            "light",
            "sensor",
            "binary_sensor",
            "number",
            "device_tracker",
            "select",
            "time",
            "switch",
        ],
    )

    return True


def _migrate_alarm_unique_ids(
    hass: HomeAssistant,
    entry: RemiConfigEntry,
    coordinators: dict[str, RemiCoordinator],
) -> None:
    """Move alarm entities onto stable unique_ids.

    Alarm unique_ids used to embed the Parse objectId of the Event, which the
    backend regenerates on every edit. Entities created under a previous
    objectId are re-keyed in place so the user keeps their entity_id, area,
    custom name and voice exposure. We deliberately do not prune leftover
    entities: a transient partial alarm payload would otherwise wipe live ones.
    """
    registry = er.async_get(hass)

    expected: dict[str, str] = {}
    covered_devices: set[str] = set()

    for device_id, coordinator in coordinators.items():
        alarms = (coordinator.data or {}).get("alarms") or {}
        if not alarms:
            continue
        covered_devices.add(device_id)
        slug_counts = _count_alarm_slugs(alarms)

        for alarm_object_id, alarm_data in alarms.items():
            key = build_alarm_key(
                alarm_object_id, (alarm_data or {}).get("name"), alarms, slug_counts
            )
            for suffix in ("time", "enabled"):
                expected[f"{device_id}_alarm_{key}_{suffix}"] = (
                    f"{device_id}_alarm_{alarm_object_id}_{suffix}"
                )

    if not covered_devices:
        return

    known = {
        entity.unique_id: entity
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.platform == DOMAIN
    }

    # Re-key the entity backing a live alarm, preserving its settings.
    for new_unique_id, legacy_unique_id in expected.items():
        if new_unique_id == legacy_unique_id or new_unique_id in known:
            continue
        entity = known.get(legacy_unique_id)
        if entity is None:
            continue
        _LOGGER.info(
            "Migrating %s to stable unique_id %s", entity.entity_id, new_unique_id
        )
        registry.async_update_entity(entity.entity_id, new_unique_id=new_unique_id)
        known[new_unique_id] = known.pop(legacy_unique_id)


async def _safe_api_call(
    api_call,
    api_device_id: str,
    coordinators: dict[str, RemiCoordinator],
    refresh: bool = True,
) -> None:
    """Call an API method, wrapping RemiAPIError as HomeAssistantError."""
    try:
        await api_call()
    except RemiAPIError as e:
        msg = f"API call failed for device {api_device_id}: {e}"
        raise HomeAssistantError(msg) from e
    if refresh and api_device_id in coordinators:
        await coordinators[api_device_id].async_request_refresh()


def async_register_services(hass: HomeAssistant) -> None:
    """Register services for the Rémi integration."""

    def get_api_device_id(ha_device_id: str) -> str | None:
        """Resolve HA device ID to API objectId."""
        dev_reg = dr.async_get(hass)
        device = dev_reg.async_get(ha_device_id)
        if not device:
            return None

        for identifier in device.identifiers:
            if identifier[0] == DOMAIN:
                return identifier[1]
        return None

    def get_apis_for_device(
        api_device_id: str,
    ) -> tuple[RemiAPI, dict[str, RemiCoordinator]] | tuple[None, None]:
        """Find the config entry that owns a device and return its api/coordinators."""
        for ent in hass.config_entries.async_loaded_entries(DOMAIN):
            if api_device_id in ent.runtime_data.coordinators:
                return ent.runtime_data.api, ent.runtime_data.coordinators
        return None, None

    async def handle_create_alarm(call: ServiceCall):
        ha_device_id = next(iter(call.target.device_id))
        api_device_id = get_api_device_id(ha_device_id)
        if api_device_id is None:
            msg = f"Device {ha_device_id} not found"
            raise HomeAssistantError(msg)
        api, coordinators = get_apis_for_device(api_device_id)
        if api is None:
            msg = f"No entry for device {api_device_id}"
            raise HomeAssistantError(msg)
        alarm_time = call.data["time"]
        kwargs = {k: v for k, v in call.data.items() if k != "time"}
        await _safe_api_call(
            lambda: api.create_alarm(api_device_id, alarm_time, **kwargs),
            api_device_id,
            coordinators,
        )

    async def handle_delete_alarm(call: ServiceCall):
        ha_device_id = next(iter(call.target.device_id))
        api_device_id = get_api_device_id(ha_device_id)
        if api_device_id is None:
            msg = f"Device {ha_device_id} not found"
            raise HomeAssistantError(msg)
        api, coordinators = get_apis_for_device(api_device_id)
        if api is None:
            msg = f"No entry for device {api_device_id}"
            raise HomeAssistantError(msg)
        alarm_id = call.data["alarm_id"]
        await _safe_api_call(
            lambda: api.delete_alarm(api_device_id, alarm_id),
            api_device_id,
            coordinators,
        )

    async def handle_update_alarm(call: ServiceCall):
        ha_device_id = next(iter(call.target.device_id))
        api_device_id = get_api_device_id(ha_device_id)
        if api_device_id is None:
            msg = f"Device {ha_device_id} not found"
            raise HomeAssistantError(msg)
        api, coordinators = get_apis_for_device(api_device_id)
        if api is None:
            msg = f"No entry for device {api_device_id}"
            raise HomeAssistantError(msg)
        alarm_id = call.data["alarm_id"]
        kwargs = {k: v for k, v in call.data.items() if k != "alarm_id"}
        await _safe_api_call(
            lambda: api.update_alarm(api_device_id, alarm_id, **kwargs),
            api_device_id,
            coordinators,
        )

    async def handle_trigger_alarm(call: ServiceCall):
        ha_device_id = next(iter(call.target.device_id))
        api_device_id = get_api_device_id(ha_device_id)
        if api_device_id is None:
            msg = f"Device {ha_device_id} not found"
            raise HomeAssistantError(msg)
        api, coordinators = get_apis_for_device(api_device_id)
        if api is None:
            msg = f"No entry for device {api_device_id}"
            raise HomeAssistantError(msg)
        alarm_id = call.data["alarm_id"]
        await _safe_api_call(
            lambda: api.trigger_alarm(api_device_id, alarm_id),
            api_device_id,
            coordinators,
            refresh=False,
        )

    async def handle_snooze_alarm(call: ServiceCall):
        ha_device_id = next(iter(call.target.device_id))
        api_device_id = get_api_device_id(ha_device_id)
        if api_device_id is None:
            msg = f"Device {ha_device_id} not found"
            raise HomeAssistantError(msg)
        api, coordinators = get_apis_for_device(api_device_id)
        if api is None:
            msg = f"No entry for device {api_device_id}"
            raise HomeAssistantError(msg)
        alarm_id = call.data["alarm_id"]
        duration = call.data.get("duration", 9)
        await _safe_api_call(
            lambda: api.snooze_alarm(api_device_id, alarm_id, duration),
            api_device_id,
            coordinators,
        )

    hass.services.async_register(
        DOMAIN, SERVICE_CREATE_ALARM, handle_create_alarm, schema=CREATE_ALARM_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DELETE_ALARM, handle_delete_alarm, schema=DELETE_ALARM_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_UPDATE_ALARM, handle_update_alarm, schema=UPDATE_ALARM_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_TRIGGER_ALARM, handle_trigger_alarm, schema=TRIGGER_ALARM_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SNOOZE_ALARM, handle_snooze_alarm, schema=SNOOZE_ALARM_SCHEMA
    )


async def async_unload_entry(hass: HomeAssistant, entry: RemiConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry,
        [
            "light",
            "sensor",
            "binary_sensor",
            "number",
            "device_tracker",
            "select",
            "time",
            "switch",
        ],
    )

    if unload_ok:
        # Close the API session
        await entry.runtime_data.api.logout()

        # Unregister services if this is the last loaded entry for this domain
        loaded_entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if len(loaded_entries) == 1:
            hass.services.async_remove(DOMAIN, SERVICE_CREATE_ALARM)
            hass.services.async_remove(DOMAIN, SERVICE_DELETE_ALARM)
            hass.services.async_remove(DOMAIN, SERVICE_UPDATE_ALARM)
            hass.services.async_remove(DOMAIN, SERVICE_TRIGGER_ALARM)
            hass.services.async_remove(DOMAIN, SERVICE_SNOOZE_ALARM)

    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: RemiConfigEntry) -> None:
    """Reload config entry when options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)
