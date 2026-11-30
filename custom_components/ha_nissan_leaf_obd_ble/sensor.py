"""Sensor platform for Nissan Leaf OBD BLE (ha_nissan_leaf_obd_ble)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_GENERATION, DOMAIN, GENERATION_AUTO, NAME
from .entity import NissanLeafObdBleEntity
from .generations import get_sensors_for_generation

# Valid states for the diagnostic status sensor.  Keep these stable: they are
# also documented in strings/UI and used by automations.
STATUS_OPTIONS = [
    "idle",
    "polling",
    "connected",
    "fetching",
    "fetched",
    "asleep",
    "waiting_for_advertisement",
    "unavailable",
    "error",
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create sensor entities for the configured generation."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    generation = entry.data.get(CONF_GENERATION, GENERATION_AUTO)

    descriptions = get_sensors_for_generation(generation)
    async_add_entities(
        [NissanLeafStatusSensor(coordinator, entry)]
        + [NissanLeafSensor(coordinator, entry, desc) for desc in descriptions]
    )


class NissanLeafSensor(NissanLeafObdBleEntity, SensorEntity):
    """A single OBD sensor entity for the Nissan Leaf."""

    def __init__(
        self,
        coordinator,
        config_entry: ConfigEntry,
        description: SensorEntityDescription,
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, config_entry)
        self.entity_description = description
        self._attr_name = f"{NAME} {description.name}"
        self._attr_unique_id = (
            f"{config_entry.data[CONF_ADDRESS]}-{description.key}"
        )

    @property
    def native_value(self):
        """Return the current sensor value from coordinator data."""
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(self.entity_description.key)

    @property
    def icon(self) -> str | None:
        """Return the icon defined in the entity description."""
        return self.entity_description.icon


class NissanLeafStatusSensor(NissanLeafObdBleEntity, SensorEntity):
    """Diagnostic sensor showing the coordinator/BLE link status."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATUS_OPTIONS
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:state-machine"
    _attr_name = f"{NAME} Status"

    def __init__(self, coordinator, config_entry: ConfigEntry) -> None:
        """Initialise the status sensor."""
        super().__init__(coordinator, config_entry)

    @property
    def unique_id(self) -> str:
        """Return a stable unique ID for this diagnostic sensor."""
        return f"{self.config_entry.data[CONF_ADDRESS]}-status"

    @property
    def native_value(self) -> str | None:
        """Return the current coordinator status."""
        return getattr(self.coordinator, "status", None)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return diagnostic details without changing the entity state."""
        return dict(getattr(self.coordinator, "status_attributes", {}))
