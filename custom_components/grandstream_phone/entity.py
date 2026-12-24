"""Base entity: device info, naming and availability for one handset."""

from __future__ import annotations

from collections.abc import Iterable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import GrandstreamCoordinator


def _unique_id(entry: ConfigEntry, key: str) -> str:
    return f"{entry.unique_id or entry.entry_id}_{key}"


@callback
def async_remove_entities(
    hass: HomeAssistant, entry: ConfigEntry, platform: str, descriptions: Iterable[EntityDescription]
) -> None:
    """Drop the registry entries of entities this handset no longer provides.

    The battery entities, say, after reauthenticating as `user` instead of
    `admin`. Left in the registry, they'd stay around as unavailable.
    """
    registry = er.async_get(hass)
    for description in descriptions:
        if entity_id := registry.async_get_entity_id(platform, DOMAIN, _unique_id(entry, description.key)):
            registry.async_remove(entity_id)


def has_setting(coordinator: GrandstreamCoordinator, key: str) -> bool:
    """Whether the handset has this setting, so its entity is worth creating.

    Only P-numbered settings can be ruled out: the handset reports one it has
    even when it's empty. A runtime value (``:dnd``) that's missing may just not
    be known yet, so its entity is created and stays unavailable until it is.
    """
    return not key.isdigit() or key in coordinator.data.values


class GrandstreamEntity(CoordinatorEntity[GrandstreamCoordinator]):
    """An entity of one handset.

    Unique IDs combine the handset's MAC with the description's key, a
    descriptive name like ``lcd_brightness`` rather than a P-number, so a model
    that stores the same setting under another P-number keeps the same entity.
    """

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: GrandstreamCoordinator, description: EntityDescription
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        entry = coordinator.config_entry
        device_id = entry.unique_id or entry.entry_id
        self._attr_unique_id = _unique_id(entry, description.key)
        # Per-account entities name their account ("Account 2 SIP registered").
        if (account := getattr(description, "account", None)) is not None:
            self._attr_translation_placeholders = {"account": str(account)}
        # setup registers the device in full; this just links to it.
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})

    @property
    def available(self) -> bool:
        # A push while polls fail shows the handset is up (see the coordinator).
        return super().available or self.coordinator.pushed_during_outage


class GrandstreamValueEntity(GrandstreamEntity):
    """An entity backed by one handset setting or runtime value.

    Unavailable while the handset doesn't report it. Settings missing at setup
    don't get an entity at all; see has_setting().
    """

    _value_key: str

    def __init__(
        self,
        coordinator: GrandstreamCoordinator,
        description: EntityDescription,
        value_key: str,
    ) -> None:
        super().__init__(coordinator, description)
        self._value_key = value_key

    @property
    def available(self) -> bool:
        return super().available and self._value_key in self.coordinator.data.values

    @property
    def raw_value(self) -> str | None:
        return self.coordinator.data.values.get(self._value_key)

    async def _async_write(self, value: str) -> None:
        await self.coordinator.async_set_values({self._value_key: value})
