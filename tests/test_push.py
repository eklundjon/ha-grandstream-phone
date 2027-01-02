"""Tests for pushed events: the webhook and the handset's event URL slots.

Slot numbers, the URL length limit and the GET-only, unauthenticated requests
are as observed on a WP826, firmware 1.0.3.35 (see fixtures/README.md).
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import CONF_WEBHOOK_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.grandstream_phone.api import GrandstreamClient, InvalidAuth
from custom_components.grandstream_phone.const import DOMAIN
from custom_components.grandstream_phone.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.grandstream_phone.push import (
    EVENT_SLOTS,
    MAX_URL_LENGTH,
    UrlTooLong,
    async_claim,
    async_release,
    build_event_urls,
)

from .conftest import UNIQUE_ID
from .fake_phone import EVENT_SLOT_KEYS, HOST, PASSWORD, USERNAME, FakePhone
from .ha_compat import MockConfigEntry, async_fire_time_changed

INTERNAL_URL = "http://192.168.1.10:8123"
FOREIGN = "http://192.168.1.99:8123/api/webhook/someone-elses?e=x"


@pytest.fixture
def internal_url(hass: HomeAssistant) -> None:
    hass.config.internal_url = INTERNAL_URL


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _ours(phone: FakePhone, entry: MockConfigEntry) -> dict[str, str]:
    path = f"/api/webhook/{entry.data[CONF_WEBHOOK_ID]}"
    return {k: phone.values[k] for k in EVENT_SLOT_KEYS if path in phone.values[k]}


def _writes(phone: FakePhone) -> list[dict[str, str]]:
    return [c.kwargs["json"]["pvalue"] for c in phone.calls_to("/cgi-bin/config_update")]


# ---- URLs --------------------------------------------------------------------- #


def test_urls_fit_and_carry_the_right_variables() -> None:
    urls = build_event_urls(INTERNAL_URL + "/", "a" * 64)
    assert set(urls) == set(EVENT_SLOTS)
    for slot, url in urls.items():
        assert len(url) <= MAX_URL_LENGTH
        parts = urlsplit(url)
        assert parts.path == "/api/webhook/" + "a" * 64
        query = parse_qs(parts.query)
        assert query["e"] == [EVENT_SLOTS[slot]]
        assert query["m"] == ["$mac"]
    assert parse_qs(urlsplit(urls["8310"]).query)["r"] == ["$remote"]
    battery = parse_qs(urlsplit(urls["22568"]).query)
    assert battery["b"] == ["$battery"]
    assert battery["l"] == ["$level"]  # 1.0.1.71 leaves $battery empty


def test_url_too_long_is_refused() -> None:
    with pytest.raises(UrlTooLong):
        build_event_urls("http://" + "x" * 200 + ":8123", "a" * 64)


# ---- claiming at setup ------------------------------------------------------- #


async def test_setup_claims_empty_slots(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    assert entry.data[CONF_WEBHOOK_ID]  # created for entries from 0.1.x
    assert set(_ours(phone, entry)) == set(EVENT_SLOT_KEYS)
    assert all(v.startswith(INTERNAL_URL) for v in _ours(phone, entry).values())
    assert entry.runtime_data.push.state == "active"


async def test_reload_rewrites_nothing(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    writes = len(_writes(phone))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    # Slots already ours are left as they are: no flash writes on restart.
    assert len(_writes(phone)) == writes
    assert set(_ours(phone, entry)) == set(EVENT_SLOT_KEYS)


async def test_foreign_slots_are_left_alone(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    phone.values["8310"] = FOREIGN
    phone.values["8316"] = "http://my-own-thing.local/dnd"
    await _setup(hass, entry)

    assert phone.values["8310"] == FOREIGN
    assert phone.values["8316"] == "http://my-own-thing.local/dnd"
    assert len(_ours(phone, entry)) == len(EVENT_SLOT_KEYS) - 2
    assert entry.runtime_data.push.state == "slots_in_use"

    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"slots_in_use_{entry.entry_id}")
    assert issue is not None and issue.is_fixable
    assert issue.translation_placeholders["events"] == "incoming, dnd_on"
    # Hosts only: the other instance's webhook ID isn't shown.
    assert issue.translation_placeholders["hosts"] == "192.168.1.99:8123, my-own-thing.local"


async def test_claim_over_a_blank_dead_session_keeps_foreign_slots() -> None:
    # On 1.0.1.71 a dead session reads every slot as empty. Claiming on that
    # read would overwrite another instance's URLs.
    phone = FakePhone(dead_session="blank")
    phone.values["8310"] = FOREIGN
    client = GrandstreamClient(phone, HOST, USERNAME, PASSWORD)  # type: ignore[arg-type]
    await client.async_login()
    phone.expire_session()

    result = await async_claim(client, build_event_urls(INTERNAL_URL, "a" * 64), "a" * 64)

    assert phone.values["8310"] == FOREIGN
    assert result.foreign == {"8310": FOREIGN}


async def test_release_over_a_blank_dead_session_clears_our_slots() -> None:
    phone = FakePhone(dead_session="blank")
    urls = build_event_urls(INTERNAL_URL, "a" * 64)
    phone.values.update(urls)
    client = GrandstreamClient(phone, HOST, USERNAME, PASSWORD)  # type: ignore[arg-type]
    await client.async_login()
    phone.expire_session()

    assert sorted(await async_release(client, "a" * 64)) == sorted(urls)
    assert all(phone.values[k] == "" for k in urls)


async def test_take_over_repair(
    hass: HomeAssistant, hass_client, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    phone.values["8310"] = FOREIGN
    await _setup(hass, entry)
    assert await async_setup_component(hass, "repairs", {})

    issue_id = f"slots_in_use_{entry.entry_id}"
    result = await _fix(hass, hass_client, issue_id)
    assert result["type"] == "create_entry"

    assert set(_ours(phone, entry)) == set(EVENT_SLOT_KEYS)
    assert entry.runtime_data.push.state == "active"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def _fix(hass: HomeAssistant, hass_client, issue_id: str) -> dict:
    """Run the issue's fix flow through the repairs API, as the UI does."""
    client = await hass_client()
    resp = await client.post("/api/repairs/issues/fix", json={"handler": DOMAIN, "issue_id": issue_id})
    assert resp.status == 200
    flow = await resp.json()
    assert flow["step_id"] == "confirm"
    resp = await client.post(f"/api/repairs/issues/fix/{flow['flow_id']}", json={})
    assert resp.status == 200
    return await resp.json()


async def test_take_over_repair_stays_when_the_handset_is_unreachable(
    hass: HomeAssistant, hass_client, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    phone.values["8310"] = FOREIGN
    await _setup(hass, entry)
    assert await async_setup_component(hass, "repairs", {})
    issue_id = f"slots_in_use_{entry.entry_id}"

    # Asleep: the slots can't be read, let alone written.
    phone.transport_errors = [aiohttp.ClientError("gone")] * 2
    result = await _fix(hass, hass_client, issue_id)
    assert result["type"] == "abort"
    assert result["reason"] == "take_over_failed"
    assert phone.values["8310"] == FOREIGN
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    # Awake again, the same issue fixes it.
    result = await _fix(hass, hass_client, issue_id)
    assert result["type"] == "create_entry"
    assert set(_ours(phone, entry)) == set(EVENT_SLOT_KEYS)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_take_over_repair_needs_a_loaded_entry(
    hass: HomeAssistant, hass_client, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    phone.values["8310"] = FOREIGN
    await _setup(hass, entry)
    assert await async_setup_component(hass, "repairs", {})
    issue_id = f"slots_in_use_{entry.entry_id}"
    # A plain unload (as for a reload) leaves the issue and the stale runtime data.
    assert await hass.config_entries.async_unload(entry.entry_id)
    writes = len(phone.calls_to("/cgi-bin/config_update"))

    result = await _fix(hass, hass_client, issue_id)
    assert result["type"] == "abort"
    assert result["reason"] == "not_loaded"
    assert len(phone.calls_to("/cgi-bin/config_update")) == writes
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_no_internal_url(hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry) -> None:
    # Without an internal URL, Home Assistant falls back to its detected local
    # address; this is the case where it has nothing at all.
    with patch(
        "custom_components.grandstream_phone.event_urls.get_url",
        side_effect=NoURLAvailableError,
    ):
        await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.push.state == "no_url"
    assert _ours(phone, entry) == {}
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"no_url_{entry.entry_id}") is not None


async def test_unreachable_during_claim_does_not_fail_setup(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    original = phone._answer

    def flaky(method, path, kwargs):
        if path == "/cgi-bin/config_get" and "8310" in kwargs["params"]["pvalues"]:
            raise aiohttp.ClientError("gone")
        return original(method, path, kwargs)

    phone._answer = flaky  # type: ignore[method-assign]
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.push.state == "error"


# ---- trying again after a failed claim --------------------------------------- #


async def _later(hass: HomeAssistant, freezer, seconds: float) -> None:
    freezer.tick(seconds)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _claim_writes(phone: FakePhone) -> int:
    return sum("8310" in values for values in _writes(phone))


def _refused_issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"urls_refused_{entry.entry_id}")


async def test_ignored_urls_are_set_on_the_next_try(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None, freezer
) -> None:
    # A GRP2612P did this right after it was added: "success", nothing set.
    phone.role = "admin"
    phone.ignored_writes = set(EVENT_SLOT_KEYS)
    await _setup(hass, entry)
    push = entry.runtime_data.push
    assert (push.state, push.error) == ("error", "refused")
    assert _refused_issue(hass, entry) is None  # not worth a notice yet

    phone.ignored_writes = set()
    await _later(hass, freezer, 61)
    assert (push.state, push.error) == ("active", None)
    assert set(_ours(phone, entry)) == set(EVENT_SLOT_KEYS)

    await _later(hass, freezer, 3600)
    assert _claim_writes(phone) == 2  # and that's the end of it


async def test_urls_refused_every_time_raise_a_notice(
    hass: HomeAssistant,
    phone: FakePhone,
    entry: MockConfigEntry,
    internal_url: None,
    freezer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    phone.role = "admin"
    phone.ignored_writes = set(EVENT_SLOT_KEYS)
    await _setup(hass, entry)
    for delay in (61, 301):
        await _later(hass, freezer, delay)
        assert _refused_issue(hass, entry) is None
    await _later(hass, freezer, 901)
    issue = _refused_issue(hass, entry)
    assert issue is not None and issue.translation_key == "urls_refused_admin"

    await _later(hass, freezer, 3600)
    assert _claim_writes(phone) == 4  # gave up
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "event URLs" in r.message]
    assert len(warnings) == 1

    phone.ignored_writes = set()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.push.state == "active"
    assert _refused_issue(hass, entry) is None


async def test_an_unreachable_handset_is_tried_until_it_answers(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None, freezer
) -> None:
    original = phone._answer

    def flaky(method, path, kwargs):
        if path == "/cgi-bin/config_get" and "8310" in kwargs["params"]["pvalues"]:
            raise aiohttp.ClientError("gone")
        return original(method, path, kwargs)

    phone._answer = flaky  # type: ignore[method-assign]
    await _setup(hass, entry)
    for delay in (61, 301, 901, 901, 901):
        await _later(hass, freezer, delay)
    assert entry.runtime_data.push.error == "failed"
    assert _refused_issue(hass, entry) is None

    phone._answer = original  # type: ignore[method-assign]
    await _later(hass, freezer, 901)
    assert entry.runtime_data.push.state == "active"


async def test_no_new_try_after_a_rejected_login(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    # Each one would count toward the handset's lockout.
    with patch(
        "custom_components.grandstream_phone.event_urls.async_claim", side_effect=InvalidAuth("wrong4", 4)
    ):
        await _setup(hass, entry)
    assert entry.runtime_data.push.error == "auth"
    assert entry.runtime_data.cancel_claim_retry is None


async def test_no_new_try_while_waiting_for_a_new_password(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None, freezer
) -> None:
    phone.ignored_writes = set(EVENT_SLOT_KEYS)
    await _setup(hass, entry)
    phone.ignored_writes = set()
    entry.runtime_data.last_exception = ConfigEntryAuthFailed()
    with patch.object(entry.runtime_data, "_async_poll", side_effect=ConfigEntryAuthFailed):
        await _later(hass, freezer, 61)
    assert _claim_writes(phone) == 1


async def test_the_next_try_waits_out_a_back_off(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None, freezer
) -> None:
    phone.ignored_writes = set(EVENT_SLOT_KEYS)
    await _setup(hass, entry)
    phone.ignored_writes = set()
    # Someone logged in to the web interface: trying now would kick them out.
    entry.runtime_data.backoff_until = dt_util.utcnow() + timedelta(seconds=200)
    await _later(hass, freezer, 61)
    assert _claim_writes(phone) == 1
    await _later(hass, freezer, 150)
    assert _claim_writes(phone) == 2
    assert entry.runtime_data.push.state == "active"


@pytest.mark.parametrize("how", ["unload", "disable device"])
async def test_no_new_try_once_the_entry_or_device_is_off(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None, freezer, how: str
) -> None:
    phone.ignored_writes = set(EVENT_SLOT_KEYS)
    await _setup(hass, entry)
    phone.ignored_writes = set()
    if how == "unload":
        assert await hass.config_entries.async_unload(entry.entry_id)
    else:
        registry = dr.async_get(hass)
        device = dr.async_entries_for_config_entry(registry, entry.entry_id)[0]
        registry.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
        await hass.async_block_till_done(wait_background_tasks=True)
    await _later(hass, freezer, 1000)
    assert _ours(phone, entry) == {}


# ---- releasing ---------------------------------------------------------------- #


async def test_disabling_the_entry_releases_only_ours(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    phone.values["8310"] = FOREIGN
    await _setup(hass, entry)
    assert _ours(phone, entry)

    assert await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert _ours(phone, entry) == {}
    assert phone.values["8310"] == FOREIGN
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"slots_in_use_{entry.entry_id}") is None


@pytest.mark.parametrize("how", ["disable", "remove"])
async def test_issues_go_even_if_the_handset_is_unreachable(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None, how: str
) -> None:
    phone.values["8310"] = FOREIGN
    await _setup(hass, entry)
    issue_id = f"slots_in_use_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    phone.transport_errors = [aiohttp.ClientError("gone")] * 20
    if how == "disable":
        assert await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
    else:
        assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert phone.values["8310"] == FOREIGN
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_removing_the_entry_releases(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    assert _ours(phone, entry)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _ours(phone, entry) == {}


async def test_removing_an_entry_that_never_loaded_leaves_the_handset_alone(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # Set up by 0.1.x and never loaded since: no webhook, so no URLs to clear.
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert phone.calls == []


async def test_other_device_changes_are_ignored(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    writes = len(_writes(phone))
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(config_entry_id=other.entry_id, identifiers={("other", "1")})
    # Another integration's device disabled, and a change other than disabling.
    registry.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    ours = dr.async_entries_for_config_entry(registry, entry.entry_id)[0]
    registry.async_update_device(ours.id, name_by_user="Kitchen phone")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_writes(phone)) == writes
    assert entry.runtime_data.push.state == "active"


async def test_plain_unload_keeps_slots(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert set(_ours(phone, entry)) == set(EVENT_SLOT_KEYS)


async def test_device_disable_releases_and_enable_claims(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    registry = dr.async_get(hass)
    device = dr.async_entries_for_config_entry(registry, entry.entry_id)[0]

    registry.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _ours(phone, entry) == {}

    registry.async_update_device(device.id, disabled_by=None)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(_ours(phone, entry)) == set(EVENT_SLOT_KEYS)


async def test_quick_disable_and_enable_ends_claimed(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    registry = dr.async_get(hass)
    device = dr.async_entries_for_config_entry(registry, entry.entry_id)[0]

    # Re-enabled before the release has touched the handset.
    registry.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    registry.async_update_device(device.id, disabled_by=None)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(_ours(phone, entry)) == set(EVENT_SLOT_KEYS)
    assert entry.runtime_data.push.state == "active"


async def test_setup_with_device_disabled_releases(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    registry = dr.async_get(hass)
    device = dr.async_entries_for_config_entry(registry, entry.entry_id)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    registry.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    assert set(_ours(phone, entry)) == set(EVENT_SLOT_KEYS)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _ours(phone, entry) == {}
    assert entry.runtime_data.push.state == "disabled"


# ---- the webhook ------------------------------------------------------------ #


async def test_webhook_records_event_and_refreshes(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    polls = len(phone.calls_to("/cgi-bin/api-get_line_status"))

    resp = await client.get(
        f"/api/webhook/{entry.data[CONF_WEBHOOK_ID]}",
        params={"e": "incoming", "m": "00:0B:82:12:34:56", "r": "+15555550100", "n": "Someone"},
    )
    assert resp.status == 200
    await hass.async_block_till_done()

    last = entry.runtime_data.push.last_event
    assert last is not None and last.event == "incoming"
    assert last.params["r"] == "+15555550100"
    # An immediate refresh, not a wait for the next poll.
    assert len(phone.calls_to("/cgi-bin/api-get_line_status")) == polls + 1


@pytest.mark.parametrize(
    "params",
    [
        {"e": "incoming", "m": "00:0B:82:AA:BB:CC"},  # another handset's MAC
        {"e": "incoming"},  # no MAC
        {"e": "something_else", "m": "00:0B:82:12:34:56"},  # not one of ours
    ],
)
async def test_webhook_ignores_strangers(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry, internal_url: None, params
) -> None:
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    resp = await client.get(f"/api/webhook/{entry.data[CONF_WEBHOOK_ID]}", params=params)
    assert resp.status == 200
    assert entry.runtime_data.push.last_event is None


async def test_webhook_ignored_while_device_disabled(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    registry = dr.async_get(hass)
    device = dr.async_entries_for_config_entry(registry, entry.entry_id)[0]
    registry.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done(wait_background_tasks=True)
    polls = len(phone.calls_to("/cgi-bin/api-get_line_status"))

    # Our URLs were left on the handset by a release that failed.
    client = await hass_client_no_auth()
    resp = await client.get(
        f"/api/webhook/{entry.data[CONF_WEBHOOK_ID]}", params={"e": "incoming", "m": "00:0B:82:12:34:56"}
    )
    assert resp.status == 200
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.push.last_event is None
    assert len(phone.calls_to("/cgi-bin/api-get_line_status")) == polls


async def test_webhook_is_get_only(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    resp = await client.post(
        f"/api/webhook/{entry.data[CONF_WEBHOOK_ID]}?e=incoming&m=00:0B:82:12:34:56"
    )
    assert entry.runtime_data.push.last_event is None
    assert resp.status in (200, 405)


async def test_diagnostics_redact_push_details(
    hass: HomeAssistant, hass_client_no_auth, phone: FakePhone, entry: MockConfigEntry, internal_url: None
) -> None:
    await _setup(hass, entry)
    client = await hass_client_no_auth()
    await client.get(
        f"/api/webhook/{entry.data[CONF_WEBHOOK_ID]}",
        params={"e": "incoming", "m": "00:0B:82:12:34:56", "r": "+15555550100", "n": "Someone"},
    )
    await hass.async_block_till_done()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = str(diag)
    for secret in (entry.data[CONF_WEBHOOK_ID], "+15555550100", "Someone", "00:0B:82:12:34:56", UNIQUE_ID):
        assert secret not in text, secret
    assert diag["push"]["state"] == "active"
    assert diag["push"]["last_event"]["event"] == "incoming"
