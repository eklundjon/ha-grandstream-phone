"""Switch entities: DND, sound settings, LEDs, auto-answer and Wi-Fi power save."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import (
    ExtraStoredData,
    RestoredExtraData,
    RestoreEntity,
)

from .const import (
    KEY_DND,
    KEY_NOTIFICATION_SOUND,
    KEY_SILENT_CHARGING,
    KEY_VIBRATE_CALLS,
    KEY_VIBRATE_NOTIFICATIONS,
    KEY_WIFI_POWER_SAVE,
    LED_KEYS,
    key_auto_answer,
)
from .coordinator import GrandstreamConfigEntry, GrandstreamCoordinator
from .entity import GrandstreamValueEntity, has_setting

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class GrandstreamSwitchDescription(SwitchEntityDescription):
    value_key: str
    account: int | None = None
    # The handset stores it the other way round: "0" is on.
    inverted: bool = False


SWITCHES = (
    # The handset's runtime DND state. Verified on WP826: remote changes show
    # on the handset (without waking the screen), and DND toggled on the
    # handset shows up here on the next poll.
    GrandstreamSwitchDescription(
        key="do_not_disturb",
        translation_key="do_not_disturb",
        value_key=KEY_DND,
    ),
    # Sound settings, writable by `user` (WP826 fw 1.0.3.40).
    GrandstreamSwitchDescription(
        key="notification_sound",
        translation_key="notification_sound",
        value_key=KEY_NOTIFICATION_SOUND,
        entity_category=EntityCategory.CONFIG,
    ),
    GrandstreamSwitchDescription(
        key="silent_while_charging",
        translation_key="silent_while_charging",
        value_key=KEY_SILENT_CHARGING,
        entity_category=EntityCategory.CONFIG,
    ),
    GrandstreamSwitchDescription(
        key="vibrate_on_calls",
        translation_key="vibrate_on_calls",
        value_key=KEY_VIBRATE_CALLS,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
    ),
    GrandstreamSwitchDescription(
        key="vibrate_on_notifications",
        translation_key="vibrate_on_notifications",
        value_key=KEY_VIBRATE_NOTIFICATIONS,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
    ),
    # Whether the notification LED lights for each reason. Set and forget,
    # so disabled by default.
    *(
        GrandstreamSwitchDescription(
            key=f"led_{reason}",
            translation_key=f"led_{reason}",
            value_key=key,
            entity_category=EntityCategory.CONFIG,
            entity_registry_enabled_default=False,
            inverted=True,
        )
        for reason, key in LED_KEYS.items()
    ),
)



def account_switches(coordinator: GrandstreamCoordinator) -> list[GrandstreamSwitchDescription]:
    """Auto-answer for each SIP account, e.g. for a dedicated intercom line.

    Verified on WP826 fw 1.0.3.40: writable by `user` for accounts 1-3.
    """
    return [
        GrandstreamSwitchDescription(
            key=f"auto_answer_{account.number}",
            translation_key="auto_answer_account",
            account=account.number,
            value_key=key,
            entity_category=EntityCategory.CONFIG,
            entity_registry_enabled_default=account.configured,
        )
        for account in coordinator.accounts
        if (key := key_auto_answer(account.number)) is not None
    ]


# The handset's Wi-Fi power saving trades reachability for battery: with it on
# and the screen dark, the handset answers slowly or not at all for seconds at a
# time (on WP826, ping replies went from about 11 % to most of them with it
# off). Off by default so automations can decide when reachability matters.
# Verified on WP826 fw 1.0.3.35: applies live, writable by `user`, no Wi-Fi drop
# seen.
POWER_SAVE = SwitchEntityDescription(
    key="wifi_power_save",
    translation_key="wifi_power_save",
    entity_category=EntityCategory.CONFIG,
    entity_registry_enabled_default=False,
)
POWER_SAVE_DISABLED = "3"
POWER_SAVE_MODES = ("0", "4")  # generic PSM, U-APSD


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GrandstreamConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    entities: list[SwitchEntity] = [
        GrandstreamSwitch(coordinator, description, description.value_key)
        for description in (*SWITCHES, *account_switches(coordinator))
        if has_setting(coordinator, description.value_key)
    ]
    if has_setting(coordinator, KEY_WIFI_POWER_SAVE):
        entities.append(GrandstreamPowerSaveSwitch(coordinator, POWER_SAVE, KEY_WIFI_POWER_SAVE))
    async_add_entities(entities)


class GrandstreamSwitch(GrandstreamValueEntity, SwitchEntity):
    """An on/off handset setting."""

    entity_description: GrandstreamSwitchDescription

    @property
    def _on(self) -> str:
        return "0" if self.entity_description.inverted else "1"

    @property
    def is_on(self) -> bool | None:
        raw = self.raw_value
        return None if raw not in ("0", "1") else raw == self._on

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_write(self._on)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_write("1" if self._on == "0" else "0")


class GrandstreamPowerSaveSwitch(GrandstreamValueEntity, RestoreEntity, SwitchEntity):
    """Wi-Fi power save on (generic or U-APSD) or off.

    Turning it on restores the mode last seen, so a handset set to U-APSD isn't
    moved to generic power save. If it's never been seen on, generic it is.
    The mode is kept across restarts, since power save may be off through one.
    """

    _last_mode = POWER_SAVE_MODES[0]

    @callback
    def _handle_coordinator_update(self) -> None:
        if self.raw_value in POWER_SAVE_MODES:
            self._last_mode = self.raw_value
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (extra := await self.async_get_last_extra_data()) is not None:
            mode = extra.as_dict().get("last_mode")
            if mode in POWER_SAVE_MODES:
                self._last_mode = mode
        if self.raw_value in POWER_SAVE_MODES:
            self._last_mode = self.raw_value

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return RestoredExtraData({"last_mode": self._last_mode})

    @property
    def is_on(self) -> bool | None:
        raw = self.raw_value
        if raw in POWER_SAVE_MODES:
            return True
        return False if raw == POWER_SAVE_DISABLED else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_write(self._last_mode)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_write(POWER_SAVE_DISABLED)
