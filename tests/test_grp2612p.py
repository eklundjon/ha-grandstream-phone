"""The integration against a GRP2612P desk phone, firmware 1.0.13.122.

It speaks the WP826's web API but has no battery, no Wi-Fi and fewer settings
(see fixtures/grp2612p_1.0.13.122/README.md).
"""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.grandstream_phone.const import DOMAIN

from .conftest import UNIQUE_ID
from .fake_phone import HOST, FakePhone
from .ha_compat import MockConfigEntry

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
        "call_state", "last_pushed_event", "unread_voicemail",
        "unread_voicemail_2", "unread_voicemail_3", "unread_voicemail_4",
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


@pytest.mark.parametrize("role", ["user", "admin"])
async def test_only_the_entities_it_has(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, role: str
) -> None:
    phone.role = role
    await _setup(hass, entry)
    assert entry.runtime_data.is_admin is (role == "admin")
    found: dict[str, set[str]] = {}
    for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        found.setdefault(item.domain, set()).add(item.unique_id.removeprefix(f"{UNIQUE_ID}_"))
    assert found == EXPECTED
    assert not phone.calls_to("/cgi-bin/api-wifi_status_get")
    assert not phone.calls_to("/cgi-bin/api-get_battery_status")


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
