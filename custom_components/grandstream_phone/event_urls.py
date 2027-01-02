"""Home Assistant side of pushed events: the webhook and the handset's event URLs.

Our URLs go on the handset when the entry is set up with its device enabled.
They come off again when the entry or the device is disabled, or the entry is
removed, so a handset can move between Home Assistant instances. A plain
unload (a restart or reload) leaves them in place: clearing them would cost a
flash write on the handset each time, and miss events during the restart.
"""

from __future__ import annotations

import logging
from datetime import datetime
from urllib.parse import urlsplit

from aiohttp import web
from homeassistant.components import webhook
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, CONF_WEBHOOK_ID
from homeassistant.core import Event, HassJob, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import dt as dt_util

from .api import (
    AccountLocked,
    GrandstreamClient,
    GrandstreamError,
    InvalidAuth,
    WriteRejected,
)
from .const import DOMAIN
from .coordinator import GrandstreamConfigEntry, async_get_session
from .push import EVENT_SLOTS, UrlTooLong, async_claim, async_release, build_event_urls

_LOGGER = logging.getLogger(__name__)

# Seconds to wait before each new try at claiming the slots. A handset out of
# reach is tried at the last interval from then on; one that keeps refusing
# the URLs gets a Repairs notice instead.
CLAIM_RETRY_DELAYS = (60, 300, 900)


def slots_in_use_issue_id(entry: GrandstreamConfigEntry) -> str:
    return f"slots_in_use_{entry.entry_id}"


def no_url_issue_id(entry: GrandstreamConfigEntry) -> str:
    return f"no_url_{entry.entry_id}"


def urls_refused_issue_id(entry: GrandstreamConfigEntry) -> str:
    return f"urls_refused_{entry.entry_id}"


def ensure_webhook_id(hass: HomeAssistant, entry: GrandstreamConfigEntry) -> str:
    """The entry's webhook ID, created on first use (entries from 0.1.x lack one)."""
    if not entry.data.get(CONF_WEBHOOK_ID):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_WEBHOOK_ID: webhook.async_generate_id()}
        )
    return entry.data[CONF_WEBHOOK_ID]


def device_disabled(hass: HomeAssistant, entry: GrandstreamConfigEntry) -> bool:
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return any(device.disabled_by is not None for device in devices)


# ---- webhook -------------------------------------------------------------------- #


@callback
def async_register_webhook(hass: HomeAssistant, entry: GrandstreamConfigEntry) -> None:
    webhook_id = entry.data[CONF_WEBHOOK_ID]

    async def handle(hass: HomeAssistant, webhook_id: str, request: web.Request) -> None:
        query = request.query
        event = query.get("e", "")
        # Anyone on the LAN who learns the URL could post to it; the MAC check
        # at least keeps one handset's events from landing on another's entry.
        # format_mac returns anything it can't parse unchanged.
        mac = format_mac(query.get("m", ""))
        if mac != entry.unique_id or event not in EVENT_SLOTS.values():
            _LOGGER.debug("Ignoring webhook call for %s: event %r", entry.title, event)
            return
        if entry.runtime_data.push.state == "disabled":
            # Device disabled, but a release that failed left our URLs on the
            # handset. Its entities are off; don't wake the poll for it.
            _LOGGER.debug("Ignoring %s from %s: device disabled", event, entry.title)
            return
        entry.runtime_data.async_handle_push(event, query)

    webhook.async_register(
        hass,
        DOMAIN,
        entry.title,
        webhook_id,
        handle,
        local_only=True,
        allowed_methods=("GET",),
    )
    entry.async_on_unload(lambda: webhook.async_unregister(hass, webhook_id))


# ---- claiming and releasing the handset's slots ---------------------------------- #


async def async_claim_slots(
    hass: HomeAssistant, entry: GrandstreamConfigEntry, *, take_over: bool = False
) -> bool:
    """Point the handset's event URLs here, where that's allowed. Never raises.

    Returns whether every slot now points here.
    """
    coordinator = entry.runtime_data
    webhook_id = entry.data[CONF_WEBHOOK_ID]
    try:
        base_url = get_url(hass, allow_external=False, allow_cloud=False, prefer_external=False)
        urls = build_event_urls(base_url, webhook_id)
    except (NoURLAvailableError, UrlTooLong) as err:
        _LOGGER.warning("No usable local URL for %s's events: %s", entry.title, err)
        coordinator.push.state = "no_url"
        ir.async_create_issue(
            hass,
            DOMAIN,
            no_url_issue_id(entry),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="no_url",
            translation_placeholders={"name": entry.title},
        )
        return False
    ir.async_delete_issue(hass, DOMAIN, no_url_issue_id(entry))

    try:
        result = await async_claim(coordinator.client, urls, webhook_id, take_over=take_over)
    except GrandstreamError as err:
        # Retries that fail too aren't worth another warning each.
        level = logging.DEBUG if coordinator.push.state == "error" else logging.WARNING
        _LOGGER.log(level, "Could not set %s's event URLs: %s", entry.title, err)
        coordinator.push.state = "error"
        if isinstance(err, WriteRejected):
            coordinator.push.error = "refused"
        elif isinstance(err, (InvalidAuth, AccountLocked)):
            coordinator.push.error = "auth"
        else:
            coordinator.push.error = "failed"
        if coordinator.push.error == "refused" and not coordinator.is_admin:
            # The GRP2612P lets only `admin` change its event URLs.
            ir.async_create_issue(
                hass,
                DOMAIN,
                urls_refused_issue_id(entry),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="urls_refused",
                translation_placeholders={
                    "name": entry.title,
                    "username": entry.data[CONF_USERNAME],
                },
            )
        return False
    ir.async_delete_issue(hass, DOMAIN, urls_refused_issue_id(entry))

    if coordinator.push.state == "error":
        _LOGGER.info("Set %s's event URLs after an earlier failure", entry.title)
    coordinator.push.error = None
    coordinator.push.claimed = result.claimed
    coordinator.push.foreign = sorted(result.foreign)
    if result.foreign:
        coordinator.push.state = "slots_in_use"
        hosts = sorted({urlsplit(v).netloc or v for v in result.foreign.values()})
        ir.async_create_issue(
            hass,
            DOMAIN,
            slots_in_use_issue_id(entry),
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="slots_in_use",
            translation_placeholders={
                "name": entry.title,
                "events": ", ".join(EVENT_SLOTS[slot] for slot in sorted(result.foreign)),
                "hosts": ", ".join(hosts),
            },
            data={"entry_id": entry.entry_id},
        )
        return False
    coordinator.push.state = "active"
    ir.async_delete_issue(hass, DOMAIN, slots_in_use_issue_id(entry))
    return True


async def async_release_slots(
    hass: HomeAssistant, entry: GrandstreamConfigEntry, client: GrandstreamClient
) -> None:
    """Clear our event URLs from the handset. Never raises."""
    try:
        cleared = await async_release(client, entry.data[CONF_WEBHOOK_ID])
    except GrandstreamError as err:
        _LOGGER.warning(
            "Could not clear %s's event URLs; they'll fail harmlessly until replaced: %s",
            entry.title,
            err,
        )
    else:
        if cleared:
            _LOGGER.info("Cleared %d event URLs from %s", len(cleared), entry.title)
    # Even if the handset was out of reach: the issues are about claiming its
    # slots, which this entry has stopped doing.
    for issue_id in (
        slots_in_use_issue_id(entry),
        no_url_issue_id(entry),
        urls_refused_issue_id(entry),
    ):
        ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_release_removed(hass: HomeAssistant, entry: GrandstreamConfigEntry) -> None:
    """Release after the entry is gone: it's unloaded, so log in just for this."""
    if not entry.data.get(CONF_WEBHOOK_ID):
        return
    client = GrandstreamClient(
        async_get_session(hass),
        entry.data[CONF_HOST],
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
    )
    try:
        await async_release_slots(hass, entry, client)
    finally:
        await client.async_logout()


async def async_sync_slots(
    hass: HomeAssistant, entry: GrandstreamConfigEntry, *, retries: int = 0
) -> None:
    """Claim or release the handset's slots, whichever the device's state calls for.

    Decided under the lock, from the device's state then, so that when the
    device is disabled and re-enabled in quick succession, the last one wins.

    A claim that fails is tried again later; ``retries`` counts those so far.
    """
    coordinator = entry.runtime_data
    async with coordinator.slots_lock:
        coordinator.async_cancel_claim_retry()
        if device_disabled(hass, entry):
            coordinator.push.state = "disabled"
            await async_release_slots(hass, entry, coordinator.client)
        else:
            await async_claim_slots(hass, entry)
            if coordinator.push.state == "error":
                _async_claim_failed(hass, entry, retries)


@callback
def _async_claim_failed(hass: HomeAssistant, entry: GrandstreamConfigEntry, retries: int) -> None:
    """Try again later, or tell the user when that's no use.

    Setup is the only other time the slots are claimed, so without this one bad
    moment (a handset asleep, or a GRP2612P that ignored the URLs right after it
    was added) would leave pushed events off until the next restart.
    """
    coordinator = entry.runtime_data
    if coordinator.push.error == "auth":
        # Another try would count toward the lockout. The next poll asks the
        # user to log in again, which reloads the entry.
        return
    if coordinator.push.error == "refused" and retries >= len(CLAIM_RETRY_DELAYS):
        if coordinator.is_admin:  # for `user`, there's a notice since the first refusal
            ir.async_create_issue(
                hass,
                DOMAIN,
                urls_refused_issue_id(entry),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="urls_refused_admin",
                translation_placeholders={"name": entry.title},
            )
        return
    delay = CLAIM_RETRY_DELAYS[min(retries, len(CLAIM_RETRY_DELAYS) - 1)]
    _async_retry_claim_in(hass, entry, delay, retries + 1)


@callback
def _async_retry_claim_in(
    hass: HomeAssistant, entry: GrandstreamConfigEntry, delay: float, retries: int
) -> None:
    coordinator = entry.runtime_data

    @callback
    def retry(_now: datetime) -> None:
        coordinator.cancel_claim_retry = None
        if isinstance(coordinator.last_exception, ConfigEntryAuthFailed):
            return  # waiting for the user to log in again
        if coordinator.backoff_until is not None:
            left = (coordinator.backoff_until - dt_util.utcnow()).total_seconds()
            if left > 0:
                # Someone else has the session; a claim would take it back.
                _async_retry_claim_in(hass, entry, left + 1, retries)
                return
        entry.async_create_background_task(
            hass,
            async_sync_slots(hass, entry, retries=retries),
            f"{DOMAIN} event URLs retry {entry.entry_id}",
        )

    coordinator.cancel_claim_retry = async_call_later(
        hass, delay, HassJob(retry, cancel_on_shutdown=True)
    )


@callback
def async_track_device_disable(hass: HomeAssistant, entry: GrandstreamConfigEntry) -> None:
    """Release when the handset's device is disabled; claim again when re-enabled."""

    @callback
    def changed(event: Event) -> None:
        if event.data.get("action") != "update" or "disabled_by" not in event.data.get("changes", {}):
            return
        device = dr.async_get(hass).async_get(event.data["device_id"])
        if device is None or not _belongs_to(device, entry.entry_id):
            return
        if device.disabled_by is not None:
            # Right away, so pushes stop counting before the release is done.
            entry.runtime_data.push.state = "disabled"
        # A background task: unloading cancels it rather than wait for it after
        # the session has been logged out.
        entry.async_create_background_task(
            hass, async_sync_slots(hass, entry), f"{DOMAIN} event URLs {entry.entry_id}"
        )

    entry.async_on_unload(hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, changed))


def _belongs_to(device: dr.DeviceEntry, entry_id: str) -> bool:
    """Whether the device is this entry's.

    Newer Home Assistant gives a device a single `config_entry_id`; reading the
    older `config_entries` set there logs a deprecation warning (it goes away in
    2027.10). The minimum supported version (2025.4) only has the set.
    """
    owner = getattr(device, "config_entry_id", None)
    if owner is not None:
        return owner == entry_id
    return entry_id in getattr(device, "config_entries", ())
