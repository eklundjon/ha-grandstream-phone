"""The integration against a GRP2612P desk phone, firmware 1.0.13.122.

It speaks the WP826's web API but has no battery, no Wi-Fi and fewer settings
(see fixtures/grp2612p_1.0.13.122/README.md).
"""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.grandstream_phone.const import DOMAIN

from .conftest import UNIQUE_ID
from .fake_phone import HOST, FakePhone
from .ha_compat import MockConfigEntry
from .test_push_entities import _push

# Every entity it gets, by the key in its unique ID.
EXPECTED = {
    "number": {"lcd_brightness", "ring_volume", "auto_answer_delay", "speaker_volume", "earpiece_volume"},
    "select": {"missed_call_backlight", "headset_ringing"},
    "switch": {"do_not_disturb", "auto_answer_1", "auto_answer_2", "auto_answer_3"},
    "binary_sensor": {
        "ringing", "in_use", "sip_registered",
        "sip_registered_2", "sip_registered_3", "sip_registered_4",
    },
    "sensor": {
        "call_state", "last_pushed_event",
    },
    "event": {"call"},
}


@pytest.fixture(autouse=True)
def grp2612p(phone: FakePhone) -> None:
    phone.become_grp2612p()


def _claimed(phone: FakePhone) -> set[str]:
    return {slot for slot, value in phone.values.items() if "/api/webhook/" in value}


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("pushes", "fired"),
    [
        pytest.param(
            [("incoming", "70", "Lab 1 Phone"), ("established", "70", "70"), ("terminated", "70", "70")],
            [("incoming", "70", "Lab 1 Phone"), ("answered", "70", "Lab 1 Phone"), ("ended", "70", "Lab 1 Phone")],
            id="answered",
        ),
        # Auto-answered: nothing says it came in.
        pytest.param(
            [("established", "20", "Office Phone"), ("terminated", "20", "20")],
            [("answered", "20", "Office Phone"), ("ended", "20", "Office Phone")],
            id="auto-answered",
        ),
        pytest.param(
            [("outgoing", "70", "70"), ("established", "70", "70"), ("terminated", "70", "70")],
            [("outgoing", "70", "70"), ("ended", "70", "70")],
            id="outgoing",
        ),
        # In case it reports its own number once connected, as it may on hang-up.
        pytest.param(
            [("outgoing", "70", "70"), ("established", "80", "80")],
            [("outgoing", "70", "70")],
            id="outgoing, own number",
        ),
    ],
)
async def test_answered_comes_from_established(
    hass: HomeAssistant,
    hass_client_no_auth,
    phone: FakePhone,
    entry: MockConfigEntry,
    pushes: list[tuple[str, str, str]],
    fired: list[tuple[str, str, str]],
) -> None:
    # It has no event URL for an answered call.
    hass.config.internal_url = "http://192.168.1.10:8123"
    phone.role = "admin"
    await _setup(hass, entry)
    assert not entry.runtime_data.reports_answered
    client = await hass_client_no_auth()
    entity_id = er.async_get(hass).async_get_entity_id("event", DOMAIN, f"{UNIQUE_ID}_call")
    seen: list[tuple[str, str, str]] = []

    @callback
    def record(event: Event) -> None:
        a = event.data["new_state"].attributes
        seen.append((a["event_type"], a["number"], a["name"]))

    async_track_state_change_event(hass, entity_id, record)
    for event, number, name in pushes:
        await _push(hass, client, entry, event, r=number, n=name)
    assert seen == fired
    if pushes[-1][0] == "terminated":
        assert entry.runtime_data._calls == []


@pytest.mark.parametrize(
    ("role", "model"),
    # The GRP2612W runs the same firmware (this one is a GRP2612P in all but name).
    [("user", "GRP2612P"), ("admin", "GRP2612P"), ("admin", "GRP2612W")],
)
async def test_only_the_entities_it_has(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, role: str, model: str
) -> None:
    phone.model = model
    phone.role = role
    await _setup(hass, entry)
    assert entry.runtime_data.is_admin is (role == "admin")
    found: dict[str, set[str]] = {}
    for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        found.setdefault(item.domain, set()).add(item.unique_id.removeprefix(f"{UNIQUE_ID}_"))
    assert found == EXPECTED
    assert not phone.calls_to("/cgi-bin/api-wifi_status_get")
    assert not phone.calls_to("/cgi-bin/api-get_battery_status")


async def test_voicemail_sensor_appears_with_the_first_count(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # As if a later firmware reported it.
    registry = er.async_get(hass)

    def entity_id(key: str) -> str | None:
        return registry.async_get_entity_id("sensor", DOMAIN, f"{UNIQUE_ID}_{key}")

    await _setup(hass, entry)
    assert entity_id("unread_voicemail") is None

    for count in ("0", "2"):
        phone.values[":unread_vm_1"] = count
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(entity_id("unread_voicemail")).state == count
    # Each account's sensor waits for its own count.
    assert entity_id("unread_voicemail_2") is None

    # Not known again after a restart: still there, but unavailable.
    before = entity_id("unread_voicemail")
    del phone.values[":unread_vm_1"]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entity_id("unread_voicemail") == before
    assert hass.states.get(before).state == STATE_UNAVAILABLE

    phone.values[":unread_vm_1"] = "1"
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert entity_id("unread_voicemail") == before
    assert hass.states.get(before).state == "1"


async def test_voicemail_sensor_from_the_start_if_there_is_a_count(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    phone.values[":unread_vm_1"] = "3"
    await _setup(hass, entry)
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{UNIQUE_ID}_unread_voicemail")
    assert hass.states.get(entity_id).state == "3"


async def test_expired_session_does_not_blank_the_settings(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    coordinator = entry.runtime_data
    coordinator.client._last_ok -= 3600  # long enough ago not to be a takeover
    phone.expire_session()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data.values["334"] == "100"
    assert phone.logins == 2


async def test_only_the_event_urls_it_has_are_claimed(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    phone.role = "admin"
    await _setup(hass, entry)
    assert entry.runtime_data.push.state == "active"
    assert _claimed(phone) == {"8310", "8311", "8312", "8313", "8314", "8316", "8317"}


async def test_refused_event_urls_point_to_the_admin_account(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    assert not _claimed(phone)
    issue_id = f"urls_refused_{entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and not issue.is_fixable

    # What the issue says to do.
    phone.username, phone.role, phone.password = "admin", "admin", "the admin one"
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_PASSWORD: "the admin one"}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert len(_claimed(phone)) == 7
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_removing_the_entry_drops_the_refused_issue(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    await _setup(hass, entry)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"urls_refused_{entry.entry_id}") is None
