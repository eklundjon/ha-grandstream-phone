"""The integration against a GRP2602P desk phone, firmware 1.0.7.11.

Close to the GRP2612P, but its screen has 8 brightness levels and it doesn't
report call volumes (see fixtures/grp2602p_1.0.7.11/README.md).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.grandstream_phone.number import LCD_BRIGHTNESS_8, numbers

from .conftest import UNIQUE_ID
from .fake_phone import EVENT_SLOT_KEYS, FakePhone
from .ha_compat import MockConfigEntry

EXPECTED = {
    "number": {"lcd_brightness", "ring_volume", "auto_answer_delay"},
    "select": {"missed_call_backlight", "headset_ringing"},
    "switch": {
        "do_not_disturb", "auto_answer_1", "auto_answer_2", "auto_answer_3", "led_incoming_call",
    },
    "binary_sensor": {
        "ringing", "in_use", "sip_registered",
        "sip_registered_2", "sip_registered_3", "sip_registered_4",
    },
    "sensor": {
        "call_state", "last_pushed_event", "unread_voicemail",
        "unread_voicemail_2", "unread_voicemail_3", "unread_voicemail_4",
    },
    "event": {"call"},
}


@pytest.fixture(autouse=True)
async def grp2602p(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    phone.become_grp2602p()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_only_the_entities_it_has(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    found: dict[str, set[str]] = {}
    for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        found.setdefault(item.domain, set()).add(item.unique_id.removeprefix(f"{UNIQUE_ID}_"))
    assert found == EXPECTED


async def test_user_can_claim_every_event_url(phone: FakePhone, entry: MockConfigEntry) -> None:
    assert entry.runtime_data.push.state == "active"
    claimed = {slot for slot, value in phone.values.items() if "/api/webhook/" in value}
    assert claimed == set(EVENT_SLOT_KEYS) - {"22568", "22570"}


@pytest.mark.parametrize(
    ("percent", "level", "shown"),
    # 10 and 60 are the night mode blueprint's defaults.
    [(0, "0", "0.0"), (10, "1", "12.5"), (50, "4", "50.0"), (60, "5", "62.5"), (100, "8", "100.0")],
)
async def test_brightness_levels_as_percent(
    hass: HomeAssistant, phone: FakePhone, percent: int, level: str, shown: str
) -> None:
    entity_id = er.async_get(hass).async_get_entity_id(
        "number", "grandstream_phone", f"{UNIQUE_ID}_lcd_brightness"
    )
    assert entity_id is not None
    assert hass.states.get(entity_id).state == "100.0"  # level 8, as shipped
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": percent}, blocking=True
    )
    assert phone.values["334"] == level
    assert hass.states.get(entity_id).state == shown


@pytest.mark.parametrize(
    ("model", "eight_levels"),
    [("GRP2601", True), ("GRP2604P", True), ("GRP2602LP", True), ("GRP2612P", False), ("WP826", False)],
)
def test_the_whole_series_has_eight_levels(model: str, eight_levels: bool) -> None:
    assert (LCD_BRIGHTNESS_8 in numbers(SimpleNamespace(model=model))) is eight_levels
