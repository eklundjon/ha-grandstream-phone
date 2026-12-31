"""Tests for the config flow (fake handset modeled on a WP826, fw 1.0.3.35)."""

from __future__ import annotations

import json
from fnmatch import fnmatch
from pathlib import Path

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from custom_components import grandstream_phone
from custom_components.grandstream_phone.config_flow import _clean_host
from custom_components.grandstream_phone.const import (
    CONF_MODEL,
    DOMAIN,
    SAME_FIRMWARE,
    VERIFIED_MODELS,
)

from .conftest import UNIQUE_ID
from .fake_phone import HOST, PASSWORD, SOURCE_MODEL, USERNAME, FakePhone
from .ha_compat import MockConfigEntry


async def _start(hass: HomeAssistant, host: str = HOST):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: f"  {host} "}
    )


async def _credentials(hass: HomeAssistant, flow_id: str, password: str = PASSWORD):
    return await hass.config_entries.flow.async_configure(
        flow_id, {CONF_USERNAME: USERNAME, CONF_PASSWORD: password}
    )


# ---- adding a handset ----------------------------------------------------- #


async def test_add_verified_handset(hass: HomeAssistant, phone: FakePhone) -> None:
    result = await _start(hass)
    assert result["step_id"] == "credentials"
    assert result["description_placeholders"]["model"] == SOURCE_MODEL

    result = await _credentials(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Title carries the extension, to tell handsets apart.
    assert result["title"] == f"{SOURCE_MODEL} 10"
    assert result["data"] == {
        CONF_HOST: HOST,
        CONF_USERNAME: USERNAME,
        CONF_PASSWORD: PASSWORD,
        CONF_MODEL: SOURCE_MODEL,
    }
    assert result["result"].unique_id == UNIQUE_ID
    # The flow closes its own session before the new entry logs in.
    paths = [c.path for c in phone.calls]
    first_logout = paths.index("/cgi-bin/dologout")
    logins = [i for i, p in enumerate(paths) if p == "/cgi-bin/dologin"]
    assert logins[0] < first_logout < logins[1]


@pytest.mark.parametrize(
    ("typed", "host"),
    [
        ("192.168.1.50", "192.168.1.50"),
        ("https://192.168.1.50/", "192.168.1.50"),
        ("http://phone.lan/index.html", "phone.lan"),
        ("phone.lan/", "phone.lan"),
        ("[fd00::50]", "fd00::50"),
        ("https://[fd00::50]/", "fd00::50"),
    ],
)
def test_clean_host(typed: str, host: str) -> None:
    assert _clean_host(typed) == host


async def test_add_handset_from_a_pasted_url(hass: HomeAssistant, phone: FakePhone) -> None:
    result = await _start(hass, f"https://{HOST}/")
    assert result["step_id"] == "credentials"
    result = await _credentials(hass, result["flow_id"])
    assert result["data"][CONF_HOST] == HOST


async def test_unreachable_host(hass: HomeAssistant, phone: FakePhone) -> None:
    phone.transport_errors = [aiohttp.ClientError("a"), aiohttp.ClientError("b")]
    result = await _start(hass)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_wrong_password_then_right(hass: HomeAssistant, phone: FakePhone) -> None:
    result = await _start(hass)
    result = await _credentials(hass, result["flow_id"], password="nope")
    assert result["errors"] == {"base": "invalid_auth_attempts"}
    assert result["description_placeholders"]["attempts_left"] == "4"

    result = await _credentials(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_wrong_password_without_a_count(hass: HomeAssistant, phone: FakePhone) -> None:
    # Some answers to a wrong password carry no attempts-left count.
    original = phone._answer
    phone._answer = lambda m, p, kw: (  # type: ignore[method-assign]
        (200, {"response": "error", "body": "wrong"}) if p == "/cgi-bin/dologin" else original(m, p, kw)
    )
    result = await _start(hass)
    result = await _credentials(hass, result["flow_id"])
    assert result["errors"] == {"base": "invalid_auth"}


async def test_locked_account(hass: HomeAssistant, phone: FakePhone) -> None:
    phone.login_result = "login_locked"
    result = await _start(hass)
    result = await _credentials(hass, result["flow_id"])
    assert result["errors"] == {"base": "account_locked"}
    assert result["description_placeholders"]["minutes"] == "5"


async def test_user_web_access_disabled(hass: HomeAssistant, phone: FakePhone) -> None:
    phone._dologin = lambda form: (200, {"response": "error", "body": "user is not allow"})  # type: ignore[method-assign]
    result = await _start(hass)
    result = await _credentials(hass, result["flow_id"])
    assert result["errors"] == {"base": "user_access_disabled"}


async def test_cannot_connect_during_login(hass: HomeAssistant, phone: FakePhone) -> None:
    result = await _start(hass)
    phone.transport_errors = [aiohttp.ClientError("a"), aiohttp.ClientError("b")]
    result = await _credentials(hass, result["flow_id"])
    assert result["errors"] == {"base": "cannot_connect"}


async def test_same_handset_new_address_updates_entry(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    result = await _start(hass, host="192.168.1.77")
    result = await _credentials(hass, result["flow_id"])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.168.1.77"


async def test_untested_model_asks_first(hass: HomeAssistant, phone: FakePhone) -> None:
    phone.model = "GRP2670"
    result = await _start(hass)
    result = await _credentials(hass, result["flow_id"])
    assert result["step_id"] == "unverified_model"
    assert result["description_placeholders"]["verified"] == "GRP2602P, GRP2612P, WP826"
    assert "device_support" in result["description_placeholders"]["report_url"]

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "GRP2670 10"
    assert result["data"][CONF_MODEL] == "GRP2670"


@pytest.mark.parametrize(
    ("model", "tested"), [("WP836", "WP826"), ("GRP2604P", "GRP2602P"), ("GRP2612W", "GRP2612P")]
)
async def test_untested_model_with_tested_firmware(
    hass: HomeAssistant, phone: FakePhone, model: str, tested: str
) -> None:
    phone.model = model
    result = await _start(hass)
    result = await _credentials(hass, result["flow_id"])
    assert result["step_id"] == "same_firmware"
    assert result["description_placeholders"]["tested"] == tested
    assert "device_support" in result["description_placeholders"]["report_url"]

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MODEL] == model


def test_same_firmware_lists_only_untested_models() -> None:
    assert set(SAME_FIRMWARE) <= VERIFIED_MODELS
    listed = [model for models in SAME_FIRMWARE.values() for model in models]
    assert len(listed) == len(set(listed))
    assert not VERIFIED_MODELS & set(listed)


# ---- DHCP discovery -------------------------------------------------------- #


def _dhcp(ip: str = HOST) -> DhcpServiceInfo:
    # The fake handset's MAC, as DHCP discovery reports it.
    return DhcpServiceInfo(ip=ip, hostname="wp826", macaddress=UNIQUE_ID.replace(":", ""))


@pytest.mark.parametrize(
    ("hostname", "mac", "found"),
    [
        ("WP826", "EC74D7000001", True),
        ("GRP2602P", "EC74D7000001", True),
        ("GRP2612P", "144CFF000001", True),
        # Another maker's device, and another kind of Grandstream one.
        ("GRP2612P", "001122000001", False),
        ("GXW4216", "EC74D7000001", False),
    ],
)
def test_dhcp_matchers(hostname: str, mac: str, found: bool) -> None:
    manifest = json.loads((Path(grandstream_phone.__file__).parent / "manifest.json").read_text())
    # Home Assistant compares lowercase hostnames and uppercase MACs.
    matched = any(
        fnmatch(hostname.lower(), matcher["hostname"]) and fnmatch(mac, matcher["macaddress"])
        for matcher in manifest["dhcp"]
        if "hostname" in matcher
    )
    assert matched is found


@pytest.mark.parametrize(("model", "role"), [("GRP2602P", "user"), ("GRP2612P", "admin")])
async def test_dhcp_discovers_desk_phone(
    hass: HomeAssistant, phone: FakePhone, model: str, role: str
) -> None:
    getattr(phone, f"become_{model.lower()}")()
    phone.role = role
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=_dhcp()
    )
    assert result["step_id"] == "credentials"
    assert result["description_placeholders"]["model"] == model
    # A tested model, so no warning before it's added.
    result = await _credentials(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MODEL] == model


async def test_dhcp_discovers_handset(hass: HomeAssistant, phone: FakePhone) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=_dhcp()
    )
    assert result["step_id"] == "credentials"
    assert result["description_placeholders"]["model"] == SOURCE_MODEL
    flows = hass.config_entries.flow.async_progress()
    assert flows[0]["context"]["title_placeholders"] == {"name": f"{SOURCE_MODEL} ({HOST})"}

    result = await _credentials(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == HOST
    assert result["result"].unique_id == UNIQUE_ID


async def test_dhcp_known_handset_new_address(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=_dhcp("192.168.1.77")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.168.1.77"
    # Recognized by its MAC alone: no need to reach the handset.
    assert phone.calls == []


async def test_dhcp_web_interface_off(hass: HomeAssistant, phone: FakePhone) -> None:
    phone.transport_errors = [aiohttp.ClientError("a"), aiohttp.ClientError("b")]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=_dhcp()
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


# ---- reauth ---------------------------------------------------------------- #


async def test_reauth_updates_credentials(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    phone.password = "new password"
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: "new password"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new password"


async def test_reauth_wrong_password_shows_error(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: "nope"}
    )
    assert result["errors"] == {"base": "invalid_auth_attempts"}


async def test_reauth_keeps_the_username_tried(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    # Switching to another login and mistyping its password shouldn't put
    # the old username back in the form.
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_USERNAME: "admin"})
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: "nope"}
    )
    assert result["errors"] == {"base": "invalid_auth_attempts"}
    username = next(k for k in result["data_schema"].schema if k == CONF_USERNAME)
    assert username.default() == USERNAME


async def test_reauth_against_another_handset_aborts(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    phone.mac = "00:0B:82:AA:BB:CC"
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"


# ---- reconfigure ----------------------------------------------------------- #


async def test_reconfigure_new_address(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.88"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.168.1.88"


async def test_reconfigure_unreachable(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    phone.transport_errors = [aiohttp.ClientError("a"), aiohttp.ClientError("b")]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.88"}
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_reconfigure_with_a_new_password(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    phone.password = "changed too"
    result = await entry.start_reconfigure_flow(hass)
    # No password entered: the saved one is tried, and rejected.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.88"}
    )
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_auth_attempts"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.88", CONF_PASSWORD: "changed too"}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.168.1.88"
    assert entry.data[CONF_PASSWORD] == "changed too"


async def test_reconfigure_switches_accounts(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    phone.username, phone.role, phone.password = "admin", "admin", "the admin one"
    result = await entry.start_reconfigure_flow(hass)
    # The saved password is the other account's, so it isn't tried.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_USERNAME: "admin"}
    )
    assert result["errors"] == {CONF_PASSWORD: "password_required"}
    assert not phone.calls

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_PASSWORD: "the admin one"}
    )
    assert result["reason"] == "reconfigure_successful"
    assert (entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD]) == ("admin", "the admin one")


async def test_reconfigure_locked_account_stays_on_the_address_form(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    phone.login_result = "login_locked"
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.88"}
    )
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "account_locked"}


async def test_reconfigure_to_another_handset_aborts(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    phone.mac = "00:0B:82:AA:BB:CC"
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.88"}
    )
    assert result["reason"] == "wrong_device"
    assert entry.data[CONF_HOST] == HOST


# ---- options ----------------------------------------------------------------- #


async def test_options_change_polling_interval(
    hass: HomeAssistant, phone: FakePhone, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.update_interval.total_seconds() == 30

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": 90}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert entry.options == {"scan_interval": 90}
    # Saved options reload the entry, so the new interval applies at once.
    assert entry.runtime_data.update_interval.total_seconds() == 90
