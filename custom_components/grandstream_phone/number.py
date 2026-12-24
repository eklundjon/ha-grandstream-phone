"""Number entities: LCD brightness, volumes and auto-answer delay."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    KEY_AUTO_ANSWER_DELAY,
    KEY_EARPIECE_VOLUME,
    KEY_LCD_BRIGHTNESS,
    KEY_RING_VOLUME,
    KEY_SPEAKER_VOLUME,
)
from .coordinator import GrandstreamConfigEntry, GrandstreamCoordinator
from .entity import GrandstreamValueEntity, has_setting

# Writes go to one small device; one at a time.
PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class GrandstreamNumberDescription(NumberEntityDescription):
    value_key: str
    # What one of the handset's own units is in the entity's.
    scale: float = 1


# The GRP2602P's screen has levels 0 (off) to 8 instead of the 10-100 other
# models use. Shown as percent all the same, so an automation can set handsets
# of either kind alike. By name prefix: the other GRP2602 variants are untested,
# but differ in Wi-Fi and power, not in the screen (as far as I know).
EIGHT_LEVEL_MODELS = "GRP2602"
LCD_BRIGHTNESS_8 = GrandstreamNumberDescription(
    key="lcd_brightness",
    translation_key="lcd_brightness",
    value_key=KEY_LCD_BRIGHTNESS,
    native_min_value=0,
    native_max_value=100,
    native_step=12.5,
    scale=12.5,
    native_unit_of_measurement=PERCENTAGE,
    mode=NumberMode.SLIDER,
    entity_category=EntityCategory.CONFIG,
)

NUMBERS = (
    # The handset's own UI offers 10-100 in steps of 10. Verified on WP826:
    # a change applies at once, without a popup, and without waking a dark
    # screen.
    GrandstreamNumberDescription(
        key="lcd_brightness",
        translation_key="lcd_brightness",
        value_key=KEY_LCD_BRIGHTNESS,
        native_min_value=10,
        native_max_value=100,
        native_step=10,
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        entity_category=EntityCategory.CONFIG,
    ),
    GrandstreamNumberDescription(
        key="ring_volume",
        translation_key="ring_volume",
        value_key=KEY_RING_VOLUME,
        native_min_value=0,
        native_max_value=10,
        native_step=1,
        mode=NumberMode.SLIDER,
        entity_category=EntityCategory.CONFIG,
    ),
    # How long a call rings before an account with auto-answer on picks it
    # up; phone-wide. WP826 fw 1.0.3.40 ignores writes above 10.
    GrandstreamNumberDescription(
        key="auto_answer_delay",
        translation_key="auto_answer_delay",
        value_key=KEY_AUTO_ANSWER_DELAY,
        device_class=NumberDeviceClass.DURATION,
        native_min_value=0,
        native_max_value=10,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
    ),
    # Call volumes, 1-8 like the web interface's sliders. Writable by `user`
    # (WP826 fw 1.0.3.40).
    GrandstreamNumberDescription(
        key="speaker_volume",
        translation_key="speaker_volume",
        value_key=KEY_SPEAKER_VOLUME,
        native_min_value=1,
        native_max_value=8,
        native_step=1,
        mode=NumberMode.SLIDER,
        entity_category=EntityCategory.CONFIG,
    ),
    GrandstreamNumberDescription(
        key="earpiece_volume",
        translation_key="earpiece_volume",
        value_key=KEY_EARPIECE_VOLUME,
        native_min_value=1,
        native_max_value=8,
        native_step=1,
        mode=NumberMode.SLIDER,
        entity_category=EntityCategory.CONFIG,
    ),
)


def numbers(coordinator: GrandstreamCoordinator) -> list[GrandstreamNumberDescription]:
    """The number entities, with the brightness scale this model uses."""
    if not coordinator.model.startswith(EIGHT_LEVEL_MODELS):
        return list(NUMBERS)
    return [LCD_BRIGHTNESS_8 if d.key == LCD_BRIGHTNESS_8.key else d for d in NUMBERS]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GrandstreamConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        GrandstreamNumber(coordinator, description, description.value_key)
        for description in numbers(coordinator)
        if has_setting(coordinator, description.value_key)
    )


class GrandstreamNumber(GrandstreamValueEntity, NumberEntity):
    """A numeric handset setting."""

    entity_description: GrandstreamNumberDescription

    @property
    def native_value(self) -> float | None:
        try:
            return float(self.raw_value) * self.entity_description.scale  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        # Home Assistant checks the range but not the step, so an action can
        # ask for 25 % brightness, which the handset's 10 % steps don't have.
        low, step = self.native_min_value, self.native_step or 1
        steps = int((value - low) / step + 0.5)
        raw = (low + steps * step) / self.entity_description.scale
        await self._async_write(str(int(raw)))
