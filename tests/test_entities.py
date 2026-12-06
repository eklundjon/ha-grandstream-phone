"""Tests for the entity platforms.

The fake handset serves states captured from a WP826, firmware 1.0.3.35,
including live ringing / connected / on-hold calls (fixtures/README.md).
"""

from __future__ import annotations

import pytest
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.grandstream_phone.const import (
    DOMAIN,
    KEY_BACKLIGHT_TIMEOUT,
    KEY_DND,
    KEY_KEYPAD_BACKLIGHT,
    KEY_LCD_BRIGHTNESS,
    KEY_MISSED_CALL_BACKLIGHT,
    KEY_RING_VOLUME,
    KEY_UNREAD_VOICEMAIL,
)

from .conftest import UNIQUE_ID
from .fake_phone import FakePhone, load_fixture


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_id(hass: HomeAssistant, platform: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{UNIQUE_ID}_{key}")


def _state(hass: HomeAssistant, platform: str, key: str) -> str:
    entity_id = _entity_id(hass, platform, key)
    assert entity_id is not None, f"no {platform} {key}"
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


# ---- what gets created ------------------------------------------------------ #


async def test_entities_as_user(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    assert _state(hass, "number", "lcd_brightness") == "60.0"
    assert _state(hass, "number", "ring_volume") == "8.0"
    assert _state(hass, "select", "backlight_timeout") == "never"
    assert _state(hass, "select", "keypad_backlight") == "auto"
    assert _state(hass, "select", "missed_call_backlight") == "always_on"
    assert _state(hass, "switch", "do_not_disturb") == STATE_OFF
    assert _state(hass, "sensor", "call_state") == "idle"
    assert _state(hass, "sensor", "unread_voicemail") == "0"
    assert _state(hass, "sensor", "wifi_signal") == "4"
    assert _state(hass, "binary_sensor", "ringing") == STATE_OFF
    assert _state(hass, "binary_sensor", "in_use") == STATE_OFF
    assert _state(hass, "binary_sensor", "sip_registered") == STATE_ON
    # Battery is admin-only, so a `user` session doesn't get the entity.
    assert _entity_id(hass, "sensor", "battery") is None


async def test_battery_as_admin(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    phone.role = "admin"
    await _setup(hass, entry)
    expected = load_fixture("battery_status")["battery"]["capacity"]
    assert _state(hass, "sensor", "battery") == str(expected)


async def test_entity_names_follow_the_device(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    assert _entity_id(hass, "number", "lcd_brightness") == "number.wp826_10_lcd_brightness"
    assert _entity_id(hass, "switch", "do_not_disturb") == "switch.wp826_10_do_not_disturb"


# ---- calls ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("line", "phone_status", "call_state", "ringing", "in_use"),
    [
        ("line_status_ringing", "phone_status_ringing", "ringing", STATE_ON, STATE_OFF),
        ("line_status_connected", "phone_status_busy", "connected", STATE_OFF, STATE_ON),
        ("line_status_onhold", "phone_status_busy", "on_hold", STATE_OFF, STATE_ON),
    ],
)
async def test_call_states(
    hass: HomeAssistant,
    phone: FakePhone,
    entry: MockConfigEntry,
    line: str,
    phone_status: str,
    call_state: str,
    ringing: str,
    in_use: str,
) -> None:
    await _setup(hass, entry)
    phone.line_fixture = line
    phone.phone_fixture = phone_status
    await _refresh(hass, entry)
    assert _state(hass, "sensor", "call_state") == call_state
    assert _state(hass, "binary_sensor", "ringing") == ringing
    assert _state(hass, "binary_sensor", "in_use") == in_use


async def test_unknown_line_state_is_unknown(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    original = phone._answer
    phone._answer = lambda m, p, kw: (  # type: ignore[method-assign]
        (200, {"response": "success", "body": [{"line": 1, "state": "failed"}]})
        if p.endswith("line_status") and phone._authed(kw)
        else original(m, p, kw)
    )
    await _refresh(hass, entry)
    assert _state(hass, "sensor", "call_state") == STATE_UNKNOWN


async def test_voicemail_count(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    phone.values[KEY_UNREAD_VOICEMAIL] = "2"
    await _refresh(hass, entry)
    assert _state(hass, "sensor", "unread_voicemail") == "2"


# ---- writing settings -------------------------------------------------------- #


async def test_set_brightness(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": _entity_id(hass, "number", "lcd_brightness"), "value": 10},
        blocking=True,
    )
    assert phone.values[KEY_LCD_BRIGHTNESS] == "10"
    assert _state(hass, "number", "lcd_brightness") == "10.0"


@pytest.mark.parametrize(("value", "written"), [(25, "30"), (94, "90"), (10.4, "10"), (100, "100")])
async def test_brightness_snaps_to_the_handsets_steps(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, value: float, written: str
) -> None:
    # Home Assistant enforces the range but not the step.
    await _setup(hass, entry)
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": _entity_id(hass, "number", "lcd_brightness"), "value": value},
        blocking=True,
    )
    assert phone.values[KEY_LCD_BRIGHTNESS] == written


async def test_set_ring_volume(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": _entity_id(hass, "number", "ring_volume"), "value": 3},
        blocking=True,
    )
    assert phone.values[KEY_RING_VOLUME] == "3"


async def test_select_backlight_timeout(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": _entity_id(hass, "select", "backlight_timeout"), "option": "15_s"},
        blocking=True,
    )
    assert phone.values[KEY_BACKLIGHT_TIMEOUT] == "15"
    assert _state(hass, "select", "backlight_timeout") == "15_s"


# ---- SIP accounts beyond the first ---------------------------------------- #


async def test_unconfigured_accounts_start_disabled(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    registry = er.async_get(hass)
    for number in (2, 3):
        for platform, key in (("binary_sensor", "sip_registered"), ("sensor", "unread_voicemail")):
            entity_id = _entity_id(hass, platform, f"{key}_{number}")
            assert entity_id is not None, f"no {platform} {key}_{number}"
            assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    # No account 4 on a handset that lists three.
    assert _entity_id(hass, "binary_sensor", "sip_registered_4") is None
    polled = "".join(c.kwargs.get("params", {}).get("pvalues", "") for c in phone.calls)
    assert "AccountRegistered2" in polled
    assert "AccountRegistered4" not in polled


async def test_configured_second_account(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    phone.accounts[1] = {**phone.accounts[1], "sip_id": "20", "reg": 1}
    phone.values["AccountRegistered2"] = "1"
    phone.values[":unread_vm_2"] = "3"
    await _setup(hass, entry)
    assert _state(hass, "binary_sensor", "sip_registered_2") == STATE_ON
    assert _state(hass, "sensor", "unread_voicemail_2") == "3"
    state = hass.states.get(_entity_id(hass, "binary_sensor", "sip_registered_2"))
    assert state.attributes["friendly_name"].endswith("Account 2 SIP registered")
    # Account 1 keeps its original entities and names.
    assert _state(hass, "binary_sensor", "sip_registered") == STATE_ON
    assert _state(hass, "sensor", "unread_voicemail") == "0"

    phone.values["AccountRegistered2"] = "0"
    await _refresh(hass, entry)
    assert _state(hass, "binary_sensor", "sip_registered_2") == STATE_OFF


async def test_configured_account_without_voicemail_value(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    phone.accounts[1] = {**phone.accounts[1], "sip_id": "20"}
    await _setup(hass, entry)
    assert _state(hass, "sensor", "unread_voicemail_2") == STATE_UNAVAILABLE


# ---- auto-answer ----------------------------------------------------------- #


async def test_auto_answer_per_account(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # Account 2 set up as an intercom line; account 3 unused.
    phone.accounts[1] = {**phone.accounts[1], "sip_id": "20"}
    await _setup(hass, entry)
    registry = er.async_get(hass)
    assert registry.async_get(_entity_id(hass, "switch", "auto_answer_1")).disabled_by is None
    assert registry.async_get(_entity_id(hass, "switch", "auto_answer_3")).disabled_by is (
        er.RegistryEntryDisabler.INTEGRATION
    )
    entity_id = _entity_id(hass, "switch", "auto_answer_2")
    assert hass.states.get(entity_id).attributes["friendly_name"].endswith("Account 2 auto-answer")
    assert hass.states.get(entity_id).state == STATE_OFF

    # Each account's own P-number, not a pattern.
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    assert (phone.values["90"], phone.values["425"], phone.values["525"]) == ("0", "1", "0")
    assert hass.states.get(entity_id).state == STATE_ON

    # Changed on the handset: picked up by the next poll.
    phone.values["425"] = "0"
    await _refresh(hass, entry)
    assert hass.states.get(entity_id).state == STATE_OFF


async def test_auto_answer_delay(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    assert _state(hass, "number", "auto_answer_delay") == "0.0"
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": _entity_id(hass, "number", "auto_answer_delay"), "value": 3},
        blocking=True,
    )
    assert phone.values["8486"] == "3"


# ---- sound ------------------------------------------------------------------ #


async def test_sound_entities(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    assert _state(hass, "number", "speaker_volume") == "8.0"
    assert _state(hass, "number", "earpiece_volume") == "6.0"
    assert _state(hass, "select", "ringer") == "on"
    assert _state(hass, "switch", "notification_sound") == STATE_ON
    assert _state(hass, "switch", "silent_while_charging") == STATE_OFF
    # Rarely changed: there, but disabled until wanted.
    registry = er.async_get(hass)
    for platform, key in (
        ("switch", "vibrate_on_calls"),
        ("switch", "vibrate_on_notifications"),
        ("select", "headset_ringing"),
    ):
        entity_id = _entity_id(hass, platform, key)
        assert entity_id is not None, key
        assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION


@pytest.mark.parametrize(
    ("platform", "key", "service", "data", "pvalue", "written"),
    [
        ("number", "speaker_volume", "set_value", {"value": 3}, "sp_vol", "3"),
        ("number", "earpiece_volume", "set_value", {"value": 8}, "hn_vol", "8"),
        ("select", "ringer", "select_option", {"option": "off"}, "82311", "0"),
        ("select", "ringer", "select_option", {"option": "on_no_fade_in"}, "82311", "2"),
        ("switch", "notification_sound", "turn_off", {}, "82312", "0"),
        ("switch", "silent_while_charging", "turn_on", {}, "22651", "1"),
    ],
)
async def test_sound_writes(
    hass: HomeAssistant,
    phone: FakePhone,
    entry: MockConfigEntry,
    platform: str,
    key: str,
    service: str,
    data: dict,
    pvalue: str,
    written: str,
) -> None:
    await _setup(hass, entry)
    await hass.services.async_call(
        platform, service, {"entity_id": _entity_id(hass, platform, key), **data}, blocking=True
    )
    assert phone.values[pvalue] == written


# ---- notification LEDs ------------------------------------------------------ #


async def test_led_switches(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    registry = er.async_get(hass)
    for reason in ("incoming_call", "missed_call", "charged", "voicemail", "message"):
        entity_id = _entity_id(hass, "switch", f"led_{reason}")
        assert entity_id is not None, reason
        assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
        registry.async_update_entity(entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _entity_id(hass, "switch", "led_charging") is None

    # Stored inverted: "0" lights the LED.
    entity_id = _entity_id(hass, "switch", "led_missed_call")
    assert hass.states.get(entity_id).state == STATE_ON
    assert hass.states.get(entity_id).attributes["friendly_name"].endswith("Missed call LED")
    await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
    assert phone.values["82286"] == "1"
    assert hass.states.get(entity_id).state == STATE_OFF
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    assert phone.values["82286"] == "0"
    assert hass.states.get(entity_id).state == STATE_ON
    assert phone.values["82285"] == "0"


async def test_select_keypad_backlight(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": _entity_id(hass, "select", "keypad_backlight"), "option": "off"},
        blocking=True,
    )
    assert phone.values[KEY_KEYPAD_BACKLIGHT] == "0"


async def test_select_missed_call_backlight(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": _entity_id(hass, "select", "missed_call_backlight"), "option": "timeout"},
        blocking=True,
    )
    assert phone.values[KEY_MISSED_CALL_BACKLIGHT] == "1"
    assert _state(hass, "select", "missed_call_backlight") == "timeout"


async def test_dnd_switch(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    entity_id = _entity_id(hass, "switch", "do_not_disturb")
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    assert phone.values[KEY_DND] == "1"
    assert _state(hass, "switch", "do_not_disturb") == STATE_ON
    await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
    assert phone.values[KEY_DND] == "0"


async def test_rejected_write_is_reported(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    phone.ignored_writes = {KEY_DND}
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "switch", "turn_on",
            {"entity_id": _entity_id(hass, "switch", "do_not_disturb")},
            blocking=True,
        )
    # The translated message reaches the user, placeholders filled in. (HA
    # drops the final period when it formats the message.)
    assert str(err.value) == (
        "The handset did not apply the change (:dnd). "
        "The account may not be allowed to change that setting"
    )
    assert _state(hass, "switch", "do_not_disturb") == STATE_OFF


async def test_refused_write_is_reported(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    # The handset ends the session on every write, even straight after a new
    # login (as when another login keeps taking it). The error is translated,
    # not a raw client exception.
    await _setup(hass, entry)
    original = phone._answer

    def refuse(method, path, kwargs):
        if path == "/cgi-bin/config_update":
            return 401, "<html><body><h1>Unauthorized</h1></body></html>"
        return original(method, path, kwargs)

    phone._answer = refuse  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "switch", "turn_on",
            {"entity_id": _entity_id(hass, "switch", "do_not_disturb")},
            blocking=True,
        )
    assert str(err.value).startswith("The handset refused the change, even after logging in again: ")
    assert _state(hass, "switch", "do_not_disturb") == STATE_OFF


# ---- values the handset doesn't report ------------------------------------- #


async def test_unrecognized_values_read_as_unknown(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # A model or firmware with other choices than the WP826's.
    phone.values[KEY_BACKLIGHT_TIMEOUT] = "45"
    phone.values[KEY_DND] = "2"
    phone.values[KEY_LCD_BRIGHTNESS] = "bright"
    await _setup(hass, entry)
    assert _state(hass, "select", "backlight_timeout") == STATE_UNKNOWN
    assert _state(hass, "switch", "do_not_disturb") == STATE_UNKNOWN
    assert _state(hass, "number", "lcd_brightness") == STATE_UNKNOWN


async def test_missing_settings_are_unavailable(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    for key in (KEY_RING_VOLUME, KEY_DND, KEY_UNREAD_VOICEMAIL, "AccountRegistered1"):
        del phone.values[key]
    await _refresh(hass, entry)
    assert _state(hass, "number", "ring_volume") == STATE_UNAVAILABLE
    assert _state(hass, "switch", "do_not_disturb") == STATE_UNAVAILABLE
    assert _state(hass, "sensor", "unread_voicemail") == STATE_UNAVAILABLE
    assert _state(hass, "binary_sensor", "sip_registered") == STATE_UNAVAILABLE
    # Others carry on.
    assert _state(hass, "number", "lcd_brightness") == "60.0"


async def test_unreachable_handset_makes_everything_unavailable(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    import aiohttp

    await _setup(hass, entry)
    phone.transport_errors = [aiohttp.ClientError("a"), aiohttp.ClientError("b")]
    await _refresh(hass, entry)
    assert _state(hass, "number", "lcd_brightness") == STATE_UNAVAILABLE
    assert _state(hass, "sensor", "call_state") == STATE_UNAVAILABLE


# ---- Wi-Fi power save (disabled by default) ----------------------------------- #


async def _enable_power_save(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    registry = er.async_get(hass)
    entity_id = _entity_id(hass, "switch", "wifi_power_save")
    assert entity_id is not None
    assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    registry.async_update_entity(entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return entity_id


@pytest.mark.parametrize("mode", ["0", "4"])
async def test_power_save_switch_keeps_the_mode(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, mode: str
) -> None:
    phone.values["82269"] = mode
    await _setup(hass, entry)
    entity_id = await _enable_power_save(hass, entry)
    assert hass.states.get(entity_id).state == STATE_ON

    await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
    assert phone.values["82269"] == "3"
    assert hass.states.get(entity_id).state == STATE_OFF

    # Back to the mode it had (U-APSD stays U-APSD), not always generic.
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    assert phone.values["82269"] == mode


async def test_power_save_switch_defaults_to_generic(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    phone.values["82269"] = "3"
    await _setup(hass, entry)
    entity_id = await _enable_power_save(hass, entry)
    assert hass.states.get(entity_id).state == STATE_OFF
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    assert phone.values["82269"] == "0"


async def test_power_save_switch_remembers_the_mode_across_restarts(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # U-APSD, turned off by an automation, then Home Assistant restarts.
    # Turning it back on should still mean U-APSD.
    entity_id = er.async_get(hass).async_get_or_create(
        "switch", DOMAIN, f"{UNIQUE_ID}_wifi_power_save", suggested_object_id="wp826_10_wi_fi_power_save"
    ).entity_id
    mock_restore_cache_with_extra_data(hass, [(State(entity_id, STATE_OFF), {"last_mode": "4"})])
    phone.values["82269"] = "3"
    await _setup(hass, entry)
    assert hass.states.get(entity_id).state == STATE_OFF
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    assert phone.values["82269"] == "4"


async def test_power_save_unknown_value(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    phone.values["82269"] = "7"
    await _setup(hass, entry)
    entity_id = await _enable_power_save(hass, entry)
    assert hass.states.get(entity_id).state == STATE_UNKNOWN
