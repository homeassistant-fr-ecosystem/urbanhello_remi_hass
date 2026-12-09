"""Switch platform for Rémi UrbanHello alarm clocks."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    alarm_extra_state_attributes,
    build_alarm_suggested_object_id,
    build_alarm_unique_id,
    _count_alarm_slugs,
)
from .coordinator import RemiCoordinator
from .entity import RemiEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Rémi alarm clock switch entities."""
    api = entry.runtime_data.api
    devices = entry.runtime_data.devices
    coordinators = entry.runtime_data.coordinators

    entities = []
    for device in devices:
        device_id = device["objectId"]
        device_name = device.get("name", "Rémi")
        coordinator = coordinators.get(device_id)

        if not coordinator:
            _LOGGER.error(
                "No coordinator found for device %s (%s)", device_name, device_id
            )
            continue

        # Get alarms from coordinator data
        alarms_dict = coordinator.data.get("alarms", {}) if coordinator.data else {}
        slug_counts = _count_alarm_slugs(alarms_dict)
        _LOGGER.info(
            "Found %d alarms for device %s (%s)",
            len(alarms_dict),
            device_name,
            device_id,
        )

        # Create switch entities for each alarm
        for alarm_object_id, _alarm_data in alarms_dict.items():
            entities.append(
                RemiAlarmSwitch(
                    coordinator=coordinator,
                    device=device,
                    api=api,
                    alarm_object_id=alarm_object_id,
                    slug_counts=slug_counts,
                )
            )

    async_add_entities(entities)


class RemiAlarmSwitch(RemiEntity, SwitchEntity):
    """Representation of a Rémi alarm clock enable/disable switch."""

    _attr_translation_key = "alarm"

    def __init__(
        self,
        coordinator: RemiCoordinator,
        device: dict,
        api,
        alarm_object_id: str,
        slug_counts: dict[str, int] | None = None,
    ) -> None:
        """Initialize the alarm clock switch entity."""
        super().__init__(coordinator, device, api)
        self._alarm_object_id = alarm_object_id

        # Set entity attributes with correct objectId-based unique_id
        # Entity naming must match remi-card expectations:
        # remi-card looks for time.{device_name}_* and expects matching switch.{device_name}_*
        alarms = self.coordinator.data.get("alarms", {}) if self.coordinator.data else {}
        alarm_data = alarms.get(alarm_object_id, {})
        alarm_name = alarm_data.get("name") or "Alarm"

        self._attr_name = f"{self._device_name} {alarm_name}"
        self._attr_unique_id = build_alarm_unique_id(
            self._device_id, alarm_object_id, alarm_name, alarms, "enabled", slug_counts
        )
        self._attr_suggested_object_id = build_alarm_suggested_object_id(
            self._device_name, alarm_name
        )

    @property
    def alarm_data(self) -> dict:
        """Get current alarm data from coordinator."""
        if self.coordinator.data and "alarms" in self.coordinator.data:
            return self.coordinator.data["alarms"].get(self._alarm_object_id, {})
        return {}

    @property
    def is_on(self) -> bool:
        """Return true if alarm is enabled."""
        return bool(self.alarm_data.get("enabled", False))

    async def async_added_to_hass(self) -> None:
        """Run when entity is added to hass."""
        await super().async_added_to_hass()

        alarm_name = self.alarm_data.get("name", "Alarm")
        _LOGGER.info(
            "Initialized alarm switch '%s' (objectId: %s) for device %s - State: %s",
            alarm_name,
            self._alarm_object_id,
            self._device_id,
            "enabled" if self.is_on else "disabled",
        )

    @property
    def icon(self) -> str:
        """Return the icon."""
        if self.is_on:
            return "mdi:alarm-check"
        return "mdi:alarm-off"

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Turn the alarm clock on."""
        try:
            # Update via API
            await self._api.enable_alarm(self._device_id, self._alarm_object_id)

            _LOGGER.info(
                "Enabled alarm '%s' (objectId: %s) for device %s",
                self.alarm_data.get("name", "Alarm"),
                self._alarm_object_id,
                self._device_id,
            )

            # Request immediate refresh from coordinator
            await self.coordinator.async_request_refresh()

        except Exception as e:
            _LOGGER.error(
                "Failed to enable alarm %s: %s",
                self._alarm_object_id,
                e,
            )
            raise

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Turn the alarm clock off."""
        try:
            # Update via API
            await self._api.disable_alarm(self._device_id, self._alarm_object_id)

            _LOGGER.info(
                "Disabled alarm '%s' (objectId: %s) for device %s",
                self.alarm_data.get("name", "Alarm"),
                self._alarm_object_id,
                self._device_id,
            )

            # Request immediate refresh from coordinator
            await self.coordinator.async_request_refresh()

        except Exception as e:
            _LOGGER.error(
                "Failed to disable alarm %s: %s",
                self._alarm_object_id,
                e,
            )
            raise

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional attributes for the alarm."""
        return alarm_extra_state_attributes(self.alarm_data, self._api, self._alarm_object_id)
