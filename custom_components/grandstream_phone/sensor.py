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
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import KEY_UNREAD_VOICEMAIL, key_unread_voicemail
from .coordinator import GrandstreamConfigEntry, GrandstreamCoordinator, GrandstreamData
from .entity import GrandstreamEntity, async_remove_entities

PARALLEL_UPDATES = 0

# Line states, most significant first, and the option each is reported as.
# Seen on a WP826: ringing, connected, onhold, and ringback while an outgoing
# call rings at the far end. dialing, calling and conference are from the web
# UI's own state table. Its others (ending, failed, transfer, ...) stay unknown.
LINE_STATES = {
    "ringing": "ringing",
    "connected": "connected",
    "conference": "connected",
    "dialing": "dialing",
    "calling": "dialing",
    "ringback": "dialing",
    "onhold": "on_hold",
}


def line_state(data: GrandstreamData) -> str | None:
    """The handset's overall call state, from its per-line states."""
    states = {str(line.get("state")) for line in data.line_status if isinstance(line, dict)}
    for raw, option in LINE_STATES.items():
        if raw in states:
            return option
    if states == {"idle"}:
        return "idle"
    # No lines listed, or only states this integration doesn't know.
    return None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True, kw_only=True)
class GrandstreamSensorDescription(SensorEntityDescription):
    value_fn: Callable[[GrandstreamData], Any]
    # Whether the handset (or the session's role) provides this at all.
    exists_fn: Callable[[GrandstreamCoordinator], bool] = lambda _: True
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
        value_fn=lambda data: _int(data.values.get(KEY_UNREAD_VOICEMAIL)),
        available_fn=lambda data: KEY_UNREAD_VOICEMAIL in data.values,
    ),
    # The handset only gives battery status to its admin account.
    GrandstreamSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _int((data.battery or {}).get("capacity")),
        exists_fn=lambda coordinator: coordinator.is_admin,
        available_fn=lambda data: data.battery is not None,
    ),
    # The handset's own 0-4 bar scale.
    GrandstreamSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _int((data.wifi or {}).get("signal")),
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
            value_fn=lambda data, key=key: _int(data.values.get(key)),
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
    entities: list[SensorEntity] = [
        GrandstreamSensor(coordinator, description)
        for description in (*SENSORS, *account_sensors(coordinator))
        if description.exists_fn(coordinator)
    ]
    async_remove_entities(
        hass, entry, "sensor", (d for d in SENSORS if not d.exists_fn(coordinator))
    )
    entities.append(GrandstreamLastEventSensor(coordinator, LAST_EVENT))
    async_add_entities(entities)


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
