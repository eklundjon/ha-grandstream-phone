"""The automation blueprints in blueprints/: each validates, and the ones with logic behave."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.automation.config import (
    AUTOMATION_BLUEPRINT_SCHEMA,
    async_validate_config_item,
)
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util.yaml import load_yaml_dict
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.grandstream_phone.sensor import SENSORS

BLUEPRINTS = Path(__file__).parent.parent / "blueprints" / "automation" / "grandstream_phone"

CALL = "event.kitchen_call"
PLAYER = "media_player.living_room"
# Scene restore checks what a player supports before resuming it.
PLAYER_ATTRS = {"supported_features": int(MediaPlayerEntityFeature.PAUSE | MediaPlayerEntityFeature.PLAY)}

# Inputs for each blueprint, as a user would fill them in.
INPUTS: dict[str, dict[str, Any]] = {
    "night_mode": {
        "brightness_entities": ["number.kitchen_lcd_brightness"],
        "timeout_entities": ["select.kitchen_backlight_timeout"],
        "missed_call_entities": ["select.kitchen_missed_call_backlight_while_charging"],
    },
    "pause_media_during_calls": {
        "call_events": [CALL],
        "media_players": [PLAYER, "media_player.kitchen"],
    },
    "missed_call_notification": {
        "call_events": [CALL],
        "notify": [
            {"action": "test.notify", "data": {"message": "Missed call from {{ call.caller }}"}}
        ],
    },
    "dnd_follows_entity": {
        "control": "input_boolean.sleep_mode",
        "dnd_switches": ["switch.kitchen_do_not_disturb"],
    },
}


def _automation(name: str, **overrides: Any) -> dict[str, Any]:
    path = BLUEPRINTS / f"{name}.yaml"
    blueprint = Blueprint(
        load_yaml_dict(path), expected_domain="automation", schema=AUTOMATION_BLUEPRINT_SCHEMA
    )
    inputs = BlueprintInputs(
        blueprint,
        {"use_blueprint": {"path": path.name, "input": {**INPUTS[name], **overrides}}},
    )
    inputs.validate()
    return {"id": name, "alias": name, **inputs.async_substitute()}


def test_every_blueprint_has_inputs() -> None:
    assert sorted(p.stem for p in BLUEPRINTS.glob("*.yaml")) == sorted(INPUTS)


@pytest.mark.parametrize("name", sorted(INPUTS))
async def test_blueprint_validates(hass: HomeAssistant, name: str) -> None:
    # Raises on anything Home Assistant would reject when saving the automation.
    assert await async_validate_config_item(hass, name, _automation(name)) is not None


async def _start(hass: HomeAssistant, name: str, **overrides: Any) -> None:
    assert await async_setup_component(
        hass, "automation", {"automation": [_automation(name, **overrides)]}
    )
    await hass.async_block_till_done()


def _call(hass: HomeAssistant, event_type: str, n: int, **attributes: str) -> None:
    # Each event entity update is a new timestamp state.
    hass.states.async_set(
        CALL, f"2026-11-06T20:00:{n:02d}+00:00", {"event_type": event_type, **attributes}
    )


async def test_pause_media_resumes_after_call(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "scene", {})
    hass.states.async_set(CALL, "2026-11-06T19:00:00+00:00", {"event_type": "ended"})
    hass.states.async_set(PLAYER, "playing", PLAYER_ATTRS)
    hass.states.async_set("media_player.kitchen", "idle", PLAYER_ATTRS)
    pause = async_mock_service(hass, "media_player", "media_pause")
    play = async_mock_service(hass, "media_player", "media_play")
    await _start(hass, "pause_media_during_calls")

    _call(hass, "incoming", 1)
    await hass.async_block_till_done()
    # Only what was playing.
    assert [c.data["entity_id"] for c in pause] == [[PLAYER]]
    hass.states.async_set(PLAYER, "paused", PLAYER_ATTRS)

    _call(hass, "answered", 2)
    await hass.async_block_till_done()
    assert len(pause) == 1

    _call(hass, "ended", 3)
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in play] == [PLAYER]
    # The snapshot is gone, so a later call without music resumes nothing.
    assert hass.states.get("scene.pause_media_during_calls_media") is None


async def test_pause_media_on_answer_ignores_unanswered_ring(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "scene", {})
    hass.states.async_set(CALL, "2026-11-06T19:00:00+00:00", {"event_type": "ended"})
    hass.states.async_set(PLAYER, "playing", PLAYER_ATTRS)
    hass.states.async_set("media_player.kitchen", "idle", PLAYER_ATTRS)
    pause = async_mock_service(hass, "media_player", "media_pause")
    play = async_mock_service(hass, "media_player", "media_play")
    await _start(hass, "pause_media_during_calls", pause_on="answered")

    _call(hass, "incoming", 1)
    _call(hass, "missed", 2)
    await hass.async_block_till_done()
    assert pause == []
    assert play == []


async def test_missed_call_notification(hass: HomeAssistant) -> None:
    hass.states.async_set(CALL, "2026-11-06T19:00:00+00:00", {"event_type": "ended"})
    notify = async_mock_service(hass, "test", "notify")
    await _start(hass, "missed_call_notification")

    _call(hass, "answered", 1, number="+15555550100", name="Kitchen Phone")
    _call(hass, "missed", 2, number="+15555550100", name="Kitchen Phone")
    _call(hass, "missed", 3, number="+15555550100", name="")
    await hass.async_block_till_done()
    assert [c.data["message"] for c in notify] == [
        "Missed call from Kitchen Phone",
        # No name: falls back to the number.
        "Missed call from +15555550100",
    ]


async def test_dnd_follows_entity_inverted(hass: HomeAssistant) -> None:
    hass.states.async_set("input_boolean.sleep_mode", "on")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    await _start(hass, "dnd_follows_entity", invert=True)

    hass.states.async_set("input_boolean.sleep_mode", "off")
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in turn_on] == [["switch.kitchen_do_not_disturb"]]
    hass.states.async_set("input_boolean.sleep_mode", "on")
    await hass.async_block_till_done()
    assert len(turn_off) == 1


@pytest.mark.parametrize("name", ["missed_call_notification", "pause_media_during_calls"])
async def test_first_call_ever_triggers(hass: HomeAssistant, name: str) -> None:
    # A new event entity is unknown until its first event; that event counts.
    # A change from unavailable doesn't: it's the last event coming back.
    assert await async_setup_component(hass, "scene", {})
    hass.states.async_set(CALL, "unknown")
    hass.states.async_set(PLAYER, "playing", PLAYER_ATTRS)
    hass.states.async_set("media_player.kitchen", "idle", PLAYER_ATTRS)
    notify = async_mock_service(hass, "test", "notify")
    pause = async_mock_service(hass, "media_player", "media_pause")
    await _start(hass, name)

    event = "missed" if name == "missed_call_notification" else "incoming"
    hass.states.async_set(CALL, "unavailable")
    await hass.async_block_till_done()
    _call(hass, event, 1, number="10", name="Kitchen Phone")
    await hass.async_block_till_done()
    assert notify == [] and pause == []

    hass.states.async_set(CALL, "unknown")
    await hass.async_block_till_done()
    _call(hass, event, 2, number="10", name="Kitchen Phone")
    await hass.async_block_till_done()
    assert len(notify) + len(pause) == 1


# The Call state sensor's options, which is how the blueprint finds it.
CALL_STATE_ATTRS = {"options": next(d.options for d in SENSORS if d.key == "call_state")}


def _handset(hass: HomeAssistant, name: str) -> tuple[str, str]:
    """A handset device with a Call event entity and a Call state sensor."""
    entry = MockConfigEntry(domain="grandstream_phone")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("grandstream_phone", name)}
    )
    ent_reg = er.async_get(hass)
    event = ent_reg.async_get_or_create(
        "event", "grandstream_phone", f"{name}_call", device_id=device.id,
        suggested_object_id=f"{name}_call",
    ).entity_id
    sensor = ent_reg.async_get_or_create(
        "sensor", "grandstream_phone", f"{name}_call_state", device_id=device.id,
        suggested_object_id=f"{name}_call_state",
    ).entity_id
    hass.states.async_set(sensor, "idle", CALL_STATE_ATTRS)
    return event, sensor



async def test_pause_media_waits_for_every_call_to_end(hass: HomeAssistant) -> None:
    # Call waiting: a second call rings during the first and goes unanswered.
    # Its missed event mustn't resume the music while the first call is up.
    assert await async_setup_component(hass, "scene", {})
    call, call_state = _handset(hass, "kitchen")
    other_call, other_state = _handset(hass, "garage")
    hass.states.async_set(call, "2026-11-06T19:00:00+00:00", {"event_type": "ended"})
    hass.states.async_set(other_call, "2026-11-06T19:00:00+00:00", {"event_type": "ended"})
    hass.states.async_set(PLAYER, "playing", PLAYER_ATTRS)
    hass.states.async_set("media_player.kitchen", "idle", PLAYER_ATTRS)
    pause = async_mock_service(hass, "media_player", "media_pause")
    play = async_mock_service(hass, "media_player", "media_play")
    await _start(hass, "pause_media_during_calls", call_events=[call, other_call])

    def fire(entity_id: str, event_type: str, n: int) -> None:
        hass.states.async_set(entity_id, f"2026-11-06T20:00:{n:02d}+00:00", {"event_type": event_type})

    hass.states.async_set(call_state, "ringing", CALL_STATE_ATTRS)
    fire(call, "incoming", 1)
    await hass.async_block_till_done()
    assert len(pause) == 1
    hass.states.async_set(PLAYER, "paused", PLAYER_ATTRS)

    # The second call rings and is missed; the first is still connected.
    hass.states.async_set(call_state, "connected", CALL_STATE_ATTRS)
    fire(call, "incoming", 2)
    fire(call, "missed", 3)
    await hass.async_block_till_done()
    assert play == []

    # A ring group: the other handset's missed call while this one talks.
    fire(other_call, "missed", 4)
    await hass.async_block_till_done()
    assert play == []

    hass.states.async_set(call_state, "idle", CALL_STATE_ATTRS)
    fire(call, "ended", 5)
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in play] == [PLAYER]
    assert hass.states.get(other_state).state == "idle"
