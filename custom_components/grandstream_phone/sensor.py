"""Sensor entities: call state, voicemail, battery, Wi-Fi signal, last pushed event."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import KEY_UNREAD_VOICEMAIL, key_unread_voicemail
from .coordinator import (
    LINE_STATES,
    GrandstreamConfigEntry,
    GrandstreamCoordinator,
    GrandstreamData,
    line_state,
    to_int,
)
from .entity import GrandstreamEntity, async_remove_entities

PARALLEL_UPDATES = 0

@dataclass(frozen=True, kw_only=True)
class GrandstreamSensorDescription(SensorEntityDescription):
    value_fn: Callable[[GrandstreamData], Any]
    # Whether the handset (or the session's role) provides this at all.
    exists_fn: Callable[[GrandstreamCoordinator], bool] = lambda _: True
    # Whether exists_fn can turn true after setup; checked again on every update.
    may_appear_later: bool = False
    available_fn: Callable[[GrandstreamData], bool] = lambda _: True
    # SIP account number, for per-account entities beyond account 1.
    account: int | None = None


SENSORS = (
    GrandstreamSensorDescription(
        key="call_state",
        translation_key="call_state",
        device_class=SensorDeviceClass.ENUM,
        options=["idle", *dict.fromkeys(LINE_STATES.values())],
        value_fn=line_state,
    ),
    # Verified on WP826 with UniFi Talk: rises ~16 s after a message is left,
    # clears while it's being listened to. Account 1; see account_sensors().
    GrandstreamSensorDescription(
        key="unread_voicemail",
        translation_key="unread_voicemail",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: to_int(data.values.get(KEY_UNREAD_VOICEMAIL)),
        exists_fn=lambda coordinator: coordinator.reports_voicemail(KEY_UNREAD_VOICEMAIL),
        may_appear_later=True,
        available_fn=lambda data: KEY_UNREAD_VOICEMAIL in data.values,
    ),
    # The handset only gives battery status to its admin account.
    GrandstreamSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: to_int((data.battery or {}).get("capacity")),
        exists_fn=lambda coordinator: coordinator.reads_battery,
        available_fn=lambda data: data.battery is not None,
    ),
    # The handset's own 0-4 bar scale.
    GrandstreamSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: to_int((data.wifi or {}).get("signal")),
        exists_fn=lambda coordinator: coordinator.has_wifi,
        available_fn=lambda data: data.wifi is not None,
    ),
)


def account_sensors(coordinator: GrandstreamCoordinator) -> list[GrandstreamSensorDescription]:
    """Unread voicemail for accounts 2 and up. Account 1 keeps its original entity."""
    return [
        GrandstreamSensorDescription(
            key=f"unread_voicemail_{account.number}",
            translation_key="unread_voicemail_account",
            account=account.number,
            state_class=SensorStateClass.MEASUREMENT,
            entity_registry_enabled_default=account.configured,
            value_fn=lambda data, key=key: to_int(data.values.get(key)),
            exists_fn=lambda coordinator, key=key: coordinator.reports_voicemail(key),
            may_appear_later=True,
            available_fn=lambda data, key=key: key in data.values,
        )
        for account in coordinator.accounts
        if account.number > 1
        for key in (key_unread_voicemail(account.number),)
    ]


# When the handset last pushed an event. Stays unknown if pushed events never
# arrive, which is the quickest way to spot a handset that can't reach Home
# Assistant.
LAST_EVENT = SensorEntityDescription(
    key="last_pushed_event",
    translation_key="last_pushed_event",
    device_class=SensorDeviceClass.TIMESTAMP,
    entity_category=EntityCategory.DIAGNOSTIC,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GrandstreamConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    descriptions = (*SENSORS, *account_sensors(coordinator))
    entities: list[SensorEntity] = [
        GrandstreamSensor(coordinator, description)
        for description in descriptions
        if description.exists_fn(coordinator)
    ]
    async_remove_entities(
        hass,
        entry,
        "sensor",
        (d for d in descriptions if not d.exists_fn(coordinator) and not d.may_appear_later),
    )
    entities.append(GrandstreamLastEventSensor(coordinator, LAST_EVENT))
    async_add_entities(entities)

    # One that turned up before a restart stays in the registry, unavailable
    # until the handset reports its value again.
    pending = [d for d in descriptions if d.may_appear_later and not d.exists_fn(coordinator)]

    @callback
    def add_new_sensors() -> None:
        if found := [d for d in pending if d.exists_fn(coordinator)]:
            pending[:] = [d for d in pending if d not in found]
            async_add_entities(GrandstreamSensor(coordinator, d) for d in found)

    if pending:
        entry.async_on_unload(coordinator.async_add_listener(add_new_sensors))


class GrandstreamSensor(GrandstreamEntity, SensorEntity):
    """A value derived from one poll."""

    entity_description: GrandstreamSensorDescription

    @property
    def available(self) -> bool:
        return super().available and self.entity_description.available_fn(self.coordinator.data)

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data)


class GrandstreamLastEventSensor(GrandstreamEntity, SensorEntity):
    """When the last pushed event arrived, with its event name as an attribute."""

    @property
    def native_value(self) -> datetime | None:
        event = self.coordinator.push.last_event
        return event.received if event is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        event = self.coordinator.push.last_event
        return {"event": event.event} if event is not None else None
