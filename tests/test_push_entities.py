"""Tests for what pushed events do to entities.

Event sequences and caller details are as observed on WP826 handsets: 1.0.3.35
and 1.0.1.87 (where the hang-up event reports the caller's number as the name).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.const import (
    CONF_WEBHOOK_ID,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import async_get as async_get_restore_state

from custom_components.grandstream_phone.binary_sensor import BINARY_SENSORS
from custom_components.grandstream_phone.const import DOMAIN, KEY_DND
from custom_components.grandstream_phone.coordinator import (
    GrandstreamData,
    apply_push,
    line_state,
)
from custom_components.grandstream_phone.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import UNIQUE_ID
from .fake_phone import FakePhone, load_fixture
from .ha_compat import (
    MockConfigEntry,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

MAC = "00:0B:82:12:34:56"
CALLER = {"r": "10", "n": "Kitchen Phone"}


@pytest.fixture(autouse=True)
def internal_url(hass: HomeAssistant) -> None:
    hass.config.internal_url = "http://192.168.1.10:8123"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_id(hass: HomeAssistant, platform: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{UNIQUE_ID}_{key}")


def _state(hass: HomeAssistant, platform: str, key: str) -> State:
    entity_id = _entity_id(hass, platform, key)
    assert entity_id is not None, f"no {platform} {key}"
    state = hass.states.get(entity_id)
    assert state is not None
    return state


async def _push(hass: HomeAssistant, client, entry: MockConfigEntry, event: str, **params: str) -> None:
    resp = await client.get(
        f"/api/webhook/{entry.data[CONF_WEBHOOK_ID]}", params={"e": event, "m": MAC, **params}
    )
    assert resp.status == 200
    await hass.async_block_till_done()


# ---- apply_push: the inferred state ----------------------------------------- #


def _data(*states: str, phone: str = "available") -> GrandstreamData:
    return GrandstreamData(
        values={KEY_DND: "0"},
        line_status=[
            {"line": i + 1, "state": s, "remotenumber": "", "remotename": ""}
            for i, s in enumerate(states)
        ],
        phone_status=phone,
    )


def _states(data: GrandstreamData) -> list[str]:
    return [line["state"] for line in data.line_status]


def test_apply_incoming_answer_hang_up() -> None:
    data = apply_push(_data("idle", "idle", "idle"), "incoming", CALLER)
    assert _states(data) == ["ringing", "idle", "idle"]
    assert data.line_status[0]["remotenumber"] == "10"
    assert data.phone_status == "ringing"

    data = apply_push(data, "answered", CALLER)
    assert _states(data) == ["connected", "idle", "idle"]
    assert data.phone_status == "busy"

    data = apply_push(data, "terminated", CALLER)
    assert _states(data) == ["idle", "idle", "idle"]
    assert data.phone_status == "available"


def test_apply_established_after_answered_is_the_same_call() -> None:
    # Both arrive for a call answered on the handset. Without a poll in between
    # (while backing off, say), the hang-up has to leave no line connected.
    data = apply_push(_data("idle", "idle"), "incoming", CALLER)
    data = apply_push(data, "answered", CALLER)
    data = apply_push(data, "established", CALLER)
    assert _states(data) == ["connected", "idle"]
    data = apply_push(data, "terminated", CALLER)
    assert _states(data) == ["idle", "idle"]
    assert data.phone_status == "available"


def test_apply_missed_and_idle() -> None:
    data = apply_push(_data("idle", "idle"), "incoming", CALLER)
    assert _states(apply_push(data, "missed", CALLER)) == ["idle", "idle"]
    data = apply_push(_data("connected", "onhold", phone="busy"), "idle", {})
    assert _states(data) == ["idle", "idle"]
    assert data.phone_status == "available"


def test_apply_outgoing_dials_then_connects() -> None:
    far_end = {"r": "*86", "n": "*86"}
    data = apply_push(_data("idle", "idle"), "outgoing", far_end)
    assert _states(data) == ["ringback", "idle"]
    assert line_state(data) == "dialing"
    assert data.phone_status == "busy"

    data = apply_push(data, "established", far_end)
    assert _states(data) == ["connected", "idle"]


def test_apply_outgoing_after_a_poll_keeps_one_line() -> None:
    # A poll can see the call ringing out before the push arrives.
    data = _data("ringback", "idle", phone="busy")
    data = apply_push(data, "outgoing", {"r": "40", "n": "40"})
    assert _states(data) == ["ringback", "idle"]
    assert data.line_status[0]["remotenumber"] == "40"


def test_apply_hang_up_leaves_other_calls() -> None:
    data = _data("connected", "connected", phone="busy")
    data.line_status[0]["remotenumber"] = "11"
    data.line_status[1]["remotenumber"] = "10"
    data = apply_push(data, "terminated", CALLER)
    assert _states(data) == ["connected", "idle"]
    assert data.phone_status == "busy"


def test_apply_anonymous_missed_call_during_a_call() -> None:
    # Call waiting: an anonymous call rings on line 2 while line 1 talks.
    data = _data("connected", "idle", phone="busy")
    data.line_status[0]["remotenumber"] = "11"
    data = apply_push(data, "incoming", {"r": "", "n": ""})
    assert _states(data) == ["connected", "ringing"]
    data = apply_push(data, "missed", {"r": "", "n": ""})
    assert _states(data) == ["connected", "idle"]
    assert data.phone_status == "busy"


def test_apply_dnd_and_ignored_events() -> None:
    data = _data("idle")
    assert apply_push(data, "dnd_on", {}).values[KEY_DND] == "1"
    assert apply_push(data, "dnd_off", {}).values[KEY_DND] == "0"
    # `busy` arrives just before `incoming`; applying it would flash "in use".
    assert apply_push(data, "busy", {}) is data


# ---- through the webhook ------------------------------------------------------- #


async def test_call_events_fire_with_caller_details(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    assert _state(hass, "event", "call").state == STATE_UNKNOWN

    await _push(hass, client, entry, "incoming", **CALLER)
    state = _state(hass, "event", "call")
    assert state.attributes["event_type"] == "incoming"
    assert state.attributes["number"] == "10"
    assert state.attributes["name"] == "Kitchen Phone"

    await _push(hass, client, entry, "answered", **CALLER)
    assert _state(hass, "event", "call").attributes["event_type"] == "answered"

    # 1.0.1.87 reports the number as the name on hang-up; the entity keeps the name.
    await _push(hass, client, entry, "terminated", r="10", n="10")
    state = _state(hass, "event", "call")
    assert state.attributes["event_type"] == "ended"
    assert state.attributes["name"] == "Kitchen Phone"


async def test_outgoing_call_ends_with_the_far_end(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # After an outgoing call, the hang-up reports the handset's own number and
    # name (seen on 1.0.1.71 and 1.0.3.35). The entity reports who was called.
    await _setup(hass, entry)
    client = await hass_client_no_auth()

    await _push(hass, client, entry, "outgoing", r="21", n="21")
    await _push(hass, client, entry, "terminated", r="30", n="Bedroom Phone")
    state = _state(hass, "event", "call")
    assert state.attributes["event_type"] == "ended"
    assert (state.attributes["number"], state.attributes["name"]) == ("21", "21")

    # The next incoming call is reported as sent, hang-up included.
    await _push(hass, client, entry, "incoming", **CALLER)
    await _push(hass, client, entry, "terminated", **CALLER)
    state = _state(hass, "event", "call")
    assert (state.attributes["number"], state.attributes["name"]) == ("10", "Kitchen Phone")


async def test_outgoing_call_cancelled_while_ringing_ends(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # Hanging up before the far end answers sends idle alone, no terminated.
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    entity_id = _entity_id(hass, "event", "call")
    fired: list[tuple[str, str, str]] = []

    @callback
    def record(event: Event) -> None:
        a = event.data["new_state"].attributes
        fired.append((a["event_type"], a["number"], a["name"]))

    async_track_state_change_event(hass, entity_id, record)

    await _push(hass, client, entry, "outgoing", r="30", n="30")
    await _push(hass, client, entry, "idle")
    assert fired == [("outgoing", "30", "30"), ("ended", "30", "30")]

    # A call that connected ends once, on terminated; the idle after it adds nothing.
    fired.clear()
    await _push(hass, client, entry, "outgoing", r="31", n="31")
    await _push(hass, client, entry, "established", r="31", n="31")
    await _push(hass, client, entry, "terminated", r="40", n="Office Phone")
    await _push(hass, client, entry, "idle")
    assert fired == [("outgoing", "31", "31"), ("ended", "31", "31")]

    # A missed incoming call goes idle just before missed (1.0.3.40). That idle
    # ends nothing, and the caller's name survives it for a missed event that
    # carries the number as the name (as 1.0.1.87's hang-ups do).
    fired.clear()
    await _push(hass, client, entry, "incoming", **CALLER)
    await _push(hass, client, entry, "idle")
    await _push(hass, client, entry, "missed", r="10", n="10")
    assert fired == [("incoming", "10", "Kitchen Phone"), ("missed", "10", "Kitchen Phone")]

    # Declined on the handset: busy, incoming, then rejected and nothing more
    # (1.0.3.40). It's not a missed call, and the call is done with.
    fired.clear()
    await _push(hass, client, entry, "busy")
    await _push(hass, client, entry, "incoming", **CALLER)
    await _push(hass, client, entry, "rejected", r="10", n="10")
    assert fired == [("incoming", "10", "Kitchen Phone"), ("rejected", "10", "Kitchen Phone")]
    assert entry.runtime_data._calls == []


async def test_call_waiting_keeps_each_calls_details(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # A call comes in during an outgoing one and is missed. Each call's
    # events keep their own details: the missed call's name, and the outgoing
    # call's far end on its hang-up (which reports the handset's own number).
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    fired: list[tuple[str, str, str]] = []

    @callback
    def record(event: Event) -> None:
        a = event.data["new_state"].attributes
        fired.append((a["event_type"], a["number"], a["name"]))

    async_track_state_change_event(hass, _entity_id(hass, "event", "call"), record)
    with patch.object(entry.runtime_data, "async_request_refresh", AsyncMock()):
        await _push(hass, client, entry, "outgoing", r="21", n="21")
        await _push(hass, client, entry, "established", r="21", n="21")
        await _push(hass, client, entry, "incoming", **CALLER)
        await _push(hass, client, entry, "missed", r="10", n="10")
        await _push(hass, client, entry, "terminated", r="30", n="Bedroom Phone")
    assert fired == [
        ("outgoing", "21", "21"),
        ("incoming", "10", "Kitchen Phone"),
        ("missed", "10", "Kitchen Phone"),
        ("ended", "21", "21"),
    ]


async def test_call_after_a_failed_poll_fires_from_available(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # A missed poll (common with Wi-Fi power save) leaves the entities
    # unavailable. The call that wakes the handset must not fire as a change
    # from unavailable: automations skip those as stale replays.
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    coordinator = entry.runtime_data
    entity_id = _entity_id(hass, "event", "call")
    changes: list[tuple[str, str]] = []

    @callback
    def record(event: Event) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        changes.append((old.state if old else "", new.attributes.get("event_type", new.state)))

    phone.transport_errors = [aiohttp.ClientConnectionError()] * 2
    await coordinator.async_refresh()
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    async_track_state_change_event(hass, entity_id, record)

    with patch.object(coordinator, "async_request_refresh", AsyncMock()):
        await _push(hass, client, entry, "incoming", **CALLER)
    assert changes[-1] == (STATE_UNKNOWN, "incoming")
    assert all(new != STATE_UNAVAILABLE for _, new in changes)


async def test_push_during_an_outage_doesnt_log_it_again(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry, caplog
) -> None:
    # A push brings the entities back, but polls keep failing: the outage is
    # still one outage, logged once when it starts and once when it ends.
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    coordinator = entry.runtime_data
    entity_id = _entity_id(hass, "sensor", "call_state")

    phone.transport_errors = [aiohttp.ClientConnectionError()] * 2
    await coordinator.async_refresh()
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE

    with patch.object(coordinator, "async_request_refresh", AsyncMock()):
        await _push(hass, client, entry, "incoming", **CALLER)
    assert hass.states.get(entity_id).state == "ringing"

    phone.transport_errors = [aiohttp.ClientConnectionError()] * 2
    await coordinator.async_refresh()
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE

    await coordinator.async_refresh()
    assert hass.states.get(entity_id).state != STATE_UNAVAILABLE
    assert caplog.text.count("Error fetching") == 1
    assert caplog.text.count("data recovered") == 1


async def test_repeated_call_event_is_dropped(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry, freezer
) -> None:
    # 1.0.3.35 sends outgoing twice, ~35 ms apart. The repeat would fire the
    # event again and mark a second line as dialing.
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    coordinator = entry.runtime_data
    fired: list[str] = []

    @callback
    def record(event: Event) -> None:
        fired.append(event.data["new_state"].attributes["event_type"])

    async_track_state_change_event(hass, _entity_id(hass, "event", "call"), record)

    with patch.object(coordinator, "async_request_refresh", AsyncMock()):
        await _push(hass, client, entry, "outgoing", r="40", n="40")
        await _push(hass, client, entry, "outgoing", r="40", n="40")
        assert fired == ["outgoing"]
        assert _states(coordinator.data).count("ringback") == 1

        # The same call placed again later is a new call.
        await _push(hass, client, entry, "idle")
        freezer.tick(2)
        await _push(hass, client, entry, "outgoing", r="40", n="40")
    assert fired == ["outgoing", "ended", "outgoing"]


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        (("ringback", "idle"), "dialing"),
        (("dialing",), "dialing"),
        (("calling",), "dialing"),
        (("conference",), "connected"),
        (("onhold", "dialing"), "dialing"),  # e.g. calling someone to transfer to
        (("ringing", "connected"), "ringing"),
        (("idle", "idle"), "idle"),
        (("failed",), None),
        ((), None),  # no lines listed: not known to be idle
    ],
)
def test_line_state_from_raw_states(states: tuple[str, ...], expected: str | None) -> None:
    data = _data(*states)
    assert line_state(data) == expected
    in_use = next(d for d in BINARY_SENSORS if d.key == "in_use")
    assert in_use.is_on_fn(data) == (expected in ("connected", "dialing", "on_hold"))


async def test_non_call_events_do_not_fire_call_events(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    for event in ("busy", "idle", "established", "dnd_on"):
        await _push(hass, client, entry, event, **CALLER)
    assert _state(hass, "event", "call").state == STATE_UNKNOWN


async def test_pushed_events_update_entities_without_a_fetch(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    coordinator = entry.runtime_data
    with patch.object(coordinator, "async_request_refresh", AsyncMock()):
        await _push(hass, client, entry, "incoming", **CALLER)
        assert _state(hass, "binary_sensor", "ringing").state == STATE_ON
        assert _state(hass, "sensor", "call_state").state == "ringing"

        await _push(hass, client, entry, "answered", **CALLER)
        assert _state(hass, "binary_sensor", "ringing").state == STATE_OFF
        assert _state(hass, "binary_sensor", "in_use").state == STATE_ON
        assert _state(hass, "sensor", "call_state").state == "connected"

        await _push(hass, client, entry, "terminated", **CALLER)
        assert _state(hass, "binary_sensor", "in_use").state == STATE_OFF
        assert _state(hass, "sensor", "call_state").state == "idle"

        await _push(hass, client, entry, "dnd_on")
        assert _state(hass, "switch", "do_not_disturb").state == STATE_ON


async def test_each_push_updates_entities_once(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    coordinator = entry.runtime_data
    updates: list[None] = []
    remove = coordinator.async_add_listener(lambda: updates.append(None))
    with patch.object(coordinator, "async_request_refresh", AsyncMock()):
        await _push(hass, client, entry, "incoming", **CALLER)  # changes the data
        assert len(updates) == 1
        await _push(hass, client, entry, "busy")  # doesn't, but is still news
        assert len(updates) == 2
    remove()


# ---- battery low --------------------------------------------------------------- #


async def test_battery_low_follows_crossings(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    assert _state(hass, "binary_sensor", "battery_low").state == STATE_UNKNOWN

    await _push(hass, client, entry, "battery_low", b="19")
    state = _state(hass, "binary_sensor", "battery_low")
    assert state.state == STATE_ON
    assert state.attributes["level"] == 19

    await _push(hass, client, entry, "battery_ok", b="61")
    assert _state(hass, "binary_sensor", "battery_low").state == STATE_OFF


async def test_battery_level_falls_back_to_level_variable(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # 1.0.1.71 sends $battery empty; $level arrives as e.g. "82%".
    await _setup(hass, entry)
    client = await hass_client_no_auth()

    await _push(hass, client, entry, "battery_low", b="", l="82%")
    assert _state(hass, "binary_sensor", "battery_low").attributes["level"] == 82

    await _push(hass, client, entry, "battery_low", b="19", l="19%")
    assert _state(hass, "binary_sensor", "battery_low").attributes["level"] == 19


async def test_battery_low_restores_after_restart(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entity_id = f"binary_sensor.{entry.title.lower().replace(' ', '_')}_battery_low"
    er.async_get(hass).async_get_or_create(
        "binary_sensor", DOMAIN, f"{UNIQUE_ID}_battery_low", suggested_object_id=entity_id.split(".")[1]
    )
    mock_restore_cache(hass, [State(entity_id, STATE_ON, {"level": 18, "reported": "2026-10-04T12:00:00+00:00"})])
    await _setup(hass, entry)
    state = hass.states.get(entity_id)
    assert state is not None and state.state == STATE_ON
    assert state.attributes["level"] == 18


async def test_battery_low_restores_a_reading_saved_while_unavailable(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # Home Assistant stopped while the handset was unreachable: the saved state
    # is "unavailable", and only the extra data has the reading.
    entity_id = f"binary_sensor.{entry.title.lower().replace(' ', '_')}_battery_low"
    er.async_get(hass).async_get_or_create(
        "binary_sensor", DOMAIN, f"{UNIQUE_ID}_battery_low", suggested_object_id=entity_id.split(".")[1]
    )
    mock_restore_cache_with_extra_data(
        hass,
        [(State(entity_id, STATE_UNAVAILABLE), {"on": True, "level": 18, "reported": "2026-10-04T12:00:00+00:00"})],
    )
    await _setup(hass, entry)
    state = hass.states.get(entity_id)
    assert state is not None and state.state == STATE_ON
    assert state.attributes["level"] == 18

    stored = {s.state.entity_id: s for s in async_get_restore_state(hass).async_get_stored_states()}
    assert stored[entity_id].extra_data is not None
    assert stored[entity_id].extra_data.as_dict() == {
        "on": True,
        "level": 18,
        "reported": "2026-10-04T12:00:00+00:00",
    }


# ---- on charger (admin) ---------------------------------------------------------- #


@pytest.mark.parametrize(
    ("status", "expected"), [("Full", STATE_ON), ("Charging", STATE_ON), ("Discharging", STATE_OFF)]
)
async def test_on_charger_for_admin(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, status: str, expected: str
) -> None:
    phone.role = "admin"
    original = phone._answer
    battery = {**load_fixture("battery_status"), "battery": {**load_fixture("battery_status")["battery"], "status": status}}
    phone._answer = lambda m, p, kw: (  # type: ignore[method-assign]
        (200, battery) if p.endswith("battery_status") and phone._authed(kw) else original(m, p, kw)
    )
    await _setup(hass, entry)
    assert _state(hass, "binary_sensor", "on_charger").state == expected


async def test_no_on_charger_for_user(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    await _setup(hass, entry)
    assert _entity_id(hass, "binary_sensor", "on_charger") is None


async def test_admin_only_entities_go_when_the_login_is_user(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # Set up as admin, then reauthenticated as user: the battery entities
    # leave the registry rather than stay behind, unavailable.
    phone.role = "admin"
    await _setup(hass, entry)
    assert _entity_id(hass, "sensor", "battery") is not None
    assert _entity_id(hass, "binary_sensor", "on_charger") is not None

    phone.role = "user"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _entity_id(hass, "sensor", "battery") is None
    assert _entity_id(hass, "binary_sensor", "on_charger") is None
    assert _entity_id(hass, "binary_sensor", "battery_low") is not None


# ---- last pushed event, diagnostics ------------------------------------------------ #


async def test_last_pushed_event_sensor(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    assert _state(hass, "sensor", "last_pushed_event").state == STATE_UNKNOWN
    client = await hass_client_no_auth()
    await _push(hass, client, entry, "dnd_off")
    state = _state(hass, "sensor", "last_pushed_event")
    assert state.state != STATE_UNKNOWN
    assert state.attributes["event"] == "dnd_off"


async def test_diagnostics_for_a_disabled_entry(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    assert await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert set(diag) == {"entry"}
    assert diag["entry"]["data"]["password"] == "**REDACTED**"
