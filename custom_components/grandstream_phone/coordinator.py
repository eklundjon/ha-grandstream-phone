"""Polling coordinator: one per handset."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    ROLE_ADMIN,
    AccountLocked,
    CannotConnect,
    GrandstreamClient,
    GrandstreamError,
    InvalidAuth,
    LoginInfo,
    SessionTakenOver,
    WriteRejected,
    async_get_model_info,
)
from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    KEY_DND,
    MODELS_WITH_VOICEMAIL,
    POLLED_KEYS,
    key_account_registered,
    key_auto_answer,
    key_unread_voicemail,
)
from .push import ANSWERED_SLOT, BATTERY_SLOTS, EVENT_SLOTS

_LOGGER = logging.getLogger(__name__)

type GrandstreamConfigEntry = ConfigEntry[GrandstreamCoordinator]

# Handset event -> the Call event entity's event type.
CALL_EVENT_TYPES = {
    "incoming": "incoming",
    "answered": "answered",
    "outgoing": "outgoing",
    "missed": "missed",
    # Declined on the handset (1.0.3.40: no idle or missed with it).
    "rejected": "rejected",
    "terminated": "ended",
}


# A session that dies this soon after a successful request was taken over by
# another login (polls keep an idle session alive), so leave the handset alone
# for a while instead of taking it straight back.
TAKEOVER_WINDOW = timedelta(minutes=2)

# The handset sends some call events twice, a few tens of ms apart (outgoing on
# 1.0.3.35); an identical one within this long is that repeat.
REPEAT_WINDOW = timedelta(seconds=1)

# Line states of an outgoing call not yet answered (the call state sensor's Dialing).
DIALING_STATES = ("dialing", "calling", "ringback")
TAKEOVER_BACKOFF = timedelta(minutes=5)

# Calls remembered for their later events: one per line on a WP826. Past that,
# the oldest goes (its last event was probably lost).
MAX_CALLS = 4


def signal_call(entry_id: str) -> str:
    """Dispatcher signal for call events of one entry."""
    return f"{DOMAIN}_{entry_id}_call"


def async_get_session(hass: HomeAssistant) -> aiohttp.ClientSession:
    """The HTTP session handset clients use.

    Home Assistant's shared session. The client turns certificate checks off
    per request (each handset has a certificate from Grandstream's private CA)
    and sends its own session cookie, so nothing else is needed.
    """
    return async_get_clientsession(hass)


@dataclass(frozen=True)
class GrandstreamData:
    """One poll's worth of handset state."""

    values: dict[str, str] = field(default_factory=dict)
    line_status: list[dict[str, Any]] = field(default_factory=list)
    phone_status: str | None = None
    # None on a model without Wi-Fi.
    wifi: dict[str, Any] | None = None
    # None when the session's role can't read it (the `user` account), or on a
    # model without a battery.
    battery: dict[str, Any] | None = None


@dataclass(frozen=True)
class SipAccount:
    """One of the handset's SIP accounts, as found at setup."""

    number: int
    # Has a SIP ID. Entities of unconfigured accounts start disabled.
    configured: bool


@dataclass(frozen=True)
class PushEvent:
    """The last event the handset pushed."""

    event: str
    received: datetime
    params: dict[str, str]


@dataclass
class PushStatus:
    """Whether the handset's event URLs point here, and what came in last."""

    # off: not set up (yet), active: our URLs are on the handset,
    # disabled: device disabled, slots released, slots_in_use: some slots point
    # elsewhere, no_url: Home Assistant has no internal URL, error: the handset
    # couldn't be updated.
    state: str = "off"
    claimed: list[str] = field(default_factory=list)
    foreign: list[str] = field(default_factory=list)
    last_event: PushEvent | None = None
    # Why, with state "error". refused: the handset answered "success" but kept
    # its old URLs, auth: it rejected the login, failed: anything else.
    error: str | None = None


@dataclass(frozen=True)
class BatteryEvent:
    """The last battery threshold crossing the handset pushed."""

    low: bool
    level: int | None
    received: datetime


# Line states, most significant first, and the option each is reported as.
# Seen on a WP826: ringing, connected, onhold, and ringback while an outgoing
# call rings at the far end. dialing, calling and conference are from the web
# UI's own state table. Its others (ending, failed, transfer, ...) stay unknown.
LINE_STATES = {
    "ringing": "ringing",
    "connected": "connected",
    "conference": "connected",
    "dialing": "dialing",
    "calling": "dialing",
    "ringback": "dialing",
    "onhold": "on_hold",
}


def line_state(data: GrandstreamData) -> str | None:
    """The handset's overall call state, from its per-line states."""
    states = {str(line.get("state")) for line in data.line_status if isinstance(line, dict)}
    for raw, option in LINE_STATES.items():
        if raw in states:
            return option
    if states == {"idle"}:
        return "idle"
    # No lines listed, or only states this integration doesn't know.
    return None


def apply_push(data: GrandstreamData, event: str, params: Mapping[str, str]) -> GrandstreamData:
    """The handset's state right after an event, as best it can be inferred.

    Applied at once so entities don't wait for a fetch: Home Assistant spaces
    requested refreshes 10 s apart, longer than it takes to answer a call. The
    fetch that follows replaces this guess with what the handset reports.
    `busy` is ignored on purpose: it arrives just before `incoming` and would
    flash "in use" before "ringing".
    """
    if event in ("dnd_on", "dnd_off"):
        return replace(data, values={**data.values, KEY_DND: "1" if event == "dnd_on" else "0"})

    number = params.get("r", "")
    lines = [dict(line) for line in data.line_status]
    phone = data.phone_status

    def first(state: str | None = None, *, busy: bool = False) -> dict[str, Any] | None:
        for line in lines:
            current = line.get("state")
            if (busy and current != "idle") or (not busy and current == state):
                return line
        return None

    def dialing() -> dict[str, Any] | None:
        return next((line for line in lines if line.get("state") in DIALING_STATES), None)

    if event == "incoming":
        line = first("idle")
        if line is not None:
            line.update(state="ringing", remotenumber=number, remotename="")
        if phone == "available":
            phone = "ringing"
    elif event == "outgoing":
        # It rings at the far end until established; the handset calls that ringback.
        line = dialing() or first("idle")
        if line is not None:
            line.update(state="ringback", remotenumber=number)
        phone = "busy"
    elif event in ("answered", "established"):
        # A call answered on the handset sends both: the second is the same line.
        same = any(ln.get("state") == "connected" and ln.get("remotenumber") == number for ln in lines)
        line = None if same else first("ringing") or dialing() or first("idle")
        if line is not None:
            line.update(state="connected", remotenumber=number or line.get("remotenumber", ""))
        phone = "busy"
    elif event in ("terminated", "missed", "rejected"):
        matching = next(
            (ln for ln in lines if ln.get("state") != "idle" and number and ln.get("remotenumber") == number),
            None,
        )
        # Without a number to match (an anonymous caller), a call that was
        # never answered is the ringing one, not whichever call comes first.
        unanswered = first("ringing") if event in ("missed", "rejected") else None
        line = matching or unanswered or first(busy=True)
        if line is not None:
            line.update(state="idle", remotenumber="", remotename="")
        if all(ln.get("state") == "idle" for ln in lines):
            phone = "available"
    elif event == "idle":
        for line in lines:
            line.update(state="idle", remotenumber="", remotename="")
        phone = "available"
    else:
        return data
    return replace(data, line_status=lines, phone_status=phone)


class GrandstreamCoordinator(DataUpdateCoordinator[GrandstreamData]):
    """Polls one handset and writes settings to it."""

    config_entry: GrandstreamConfigEntry

    def __init__(self, hass: HomeAssistant, entry: GrandstreamConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {entry.data[CONF_HOST]}",
            config_entry=entry,
            update_interval=timedelta(
                seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self.client = GrandstreamClient(
            async_get_session(hass),
            entry.data[CONF_HOST],
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            takeover_window=TAKEOVER_WINDOW.total_seconds(),
        )
        # While set, polls leave the handset alone (someone else has the session).
        self.backoff_until: datetime | None = None
        # Set when a push arrives while polls are failing: the handset is up, so
        # entities show what it pushed. last_update_success stays False, so
        # the outage is logged once, and its end once. The next poll clears it.
        self.pushed_during_outage = False
        self.push = PushStatus()
        # Held while claiming or releasing the handset's event URLs, so a quick
        # disable and re-enable of the device can't interleave the two.
        self.slots_lock = asyncio.Lock()
        # Cancels the next try at claiming the event URLs, while one is due.
        self.cancel_claim_retry: CALLBACK_TYPE | None = None
        self.battery_event: BatteryEvent | None = None
        self.accounts: list[SipAccount] = []
        self.model = ""
        # What the hardware has, as found at setup. A desk phone has neither.
        self.has_wifi = True
        self.has_battery = True
        # Whether it pushes `answered`. The GRP2612P has no URL for that, only
        # `established`, which it sends for calls either way.
        self.reports_answered = True
        self._polled_keys: tuple[str, ...] = POLLED_KEYS
        # (number, name, outgoing) of each call in progress, oldest first, for
        # their later events. More than one with call waiting.
        self._calls: list[tuple[str, str, bool]] = []
        # (event, number, name, received) of the last call event, to drop repeats.
        self._last_call_push: tuple[str, str, str, datetime] | None = None

    @property
    def login_info(self) -> LoginInfo | None:
        return self.client.login_info

    @property
    def is_admin(self) -> bool:
        info = self.client.login_info
        return info is not None and info.role == ROLE_ADMIN

    def reports_voicemail(self, key: str) -> bool:
        """Whether the handset is known to report this unread voicemail count.

        True for a model known to, or once there's a count to show.
        """
        return self.model in MODELS_WITH_VOICEMAIL or to_int(self.data.values.get(key)) is not None

    @property
    def reads_battery(self) -> bool:
        """Whether polls include the battery status, which only `admin` may read."""
        return self.has_battery and self.is_admin

    async def _async_setup(self) -> None:
        """Log in once before the first poll, so a bad password fails setup."""
        try:
            await self.client.async_login()
            accounts = await self.client.async_get_accounts()
            model = await async_get_model_info(async_get_session(self.hass), self.client.host)
            slots = await self.client.async_get_values((*BATTERY_SLOTS, ANSWERED_SLOT))
        except (InvalidAuth, AccountLocked) as err:
            raise _auth_failed(err) from err
        except GrandstreamError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err
        self.model = str(model["model"])
        defines = model.get("defines")
        # The GRP2612P answers the Wi-Fi status request with "success" and no
        # status, so go by the model definition instead.
        self.has_wifi = not isinstance(defines, dict) or defines.get("support_wifi") is not False
        # The model definition doesn't mention a battery. A handset with one has
        # the battery event URLs, and `user` can see those too.
        self.has_battery = any(slot in slots for slot in BATTERY_SLOTS)
        self.reports_answered = ANSWERED_SLOT in slots
        self.accounts = [
            SipAccount(int(a["id"]), bool(a.get("sip_id")))
            for a in accounts
            if isinstance(a, dict) and str(a.get("id", "")).isdigit()
        ]
        # Account 1's status keys are in POLLED_KEYS already.
        self._polled_keys = (
            *POLLED_KEYS,
            *(
                key
                for account in self.accounts
                if account.number > 1
                for key in (
                    key_account_registered(account.number),
                    key_unread_voicemail(account.number),
                )
            ),
            *(
                key
                for account in self.accounts
                if (key := key_auto_answer(account.number)) is not None
            ),
        )

    async def _async_update_data(self) -> GrandstreamData:
        pushed, self.pushed_during_outage = self.pushed_during_outage, False
        try:
            return await self._async_poll()
        except Exception:
            # Still failing. Entities that came back on a push go unavailable
            # again, unless another push arrived meanwhile. The coordinator
            # tells them only when success changes, and here it hasn't.
            if pushed and not self.pushed_during_outage:
                self.async_update_listeners()
            raise

    async def _async_poll(self) -> GrandstreamData:
        if self.backoff_until is not None:
            if dt_util.utcnow() < self.backoff_until and self.data is not None:
                return self.data
            self.backoff_until = None
        try:
            values = await self.client.async_get_values(self._polled_keys)
            line_status = await self.client.async_get_line_status()
            phone_status = await self.client.async_get_phone_status()
            wifi = await self.client.async_get_wifi_status() if self.has_wifi else None
            # Admin-only. Asking as `user` costs a fresh login on every poll
            # before the handset's 401 is believed, so don't ask.
            battery = await self.client.async_get_battery_status() if self.reads_battery else None
        except (InvalidAuth, AccountLocked) as err:
            # Stop polling: retrying a rejected password walks the handset
            # into its lockout. The user re-enters credentials via reauth.
            raise _auth_failed(err) from err
        except SessionTakenOver as err:
            self.backoff_until = dt_util.utcnow() + TAKEOVER_BACKOFF
            _LOGGER.info(
                "%s; leaving %s alone until %s (pushed events still arrive)",
                err,
                self.config_entry.title,
                dt_util.as_local(self.backoff_until).strftime("%H:%M:%S"),
            )
            if self.data is None:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="session_taken_over",
                    translation_placeholders={"minutes": str(int(TAKEOVER_BACKOFF.total_seconds() // 60))},
                ) from err
            return self.data
        except GrandstreamError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        return GrandstreamData(
            values=values,
            line_status=line_status,
            phone_status=phone_status,
            wifi=wifi,
            battery=battery,
        )

    async def async_set_values(self, values: Mapping[str, str]) -> None:
        """Write settings and publish them without waiting for the next poll.

        A write is deliberate, so it logs back in even if another login took
        the session, and ends any back-off.
        """
        try:
            try:
                await self.client.async_set_values(values)
            except SessionTakenOver:
                await self.client.async_login()
                await self.client.async_set_values(values)
            self.backoff_until = None
        except WriteRejected as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_rejected",
                translation_placeholders={"keys": ", ".join(err.keys)},
            ) from err
        except (InvalidAuth, AccountLocked) as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except CannotConnect as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err
        except GrandstreamError as err:
            # PermissionDenied, or another takeover right after logging back in.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_refused",
                translation_placeholders={"error": str(err)},
            ) from err
        if self.data is not None:
            merged = {**self.data.values, **{str(k): str(v) for k, v in values.items()}}
            self.async_set_updated_data(replace(self.data, values=merged))

    @callback
    def async_handle_push(self, event: str, params: Mapping[str, str]) -> None:
        """An event the handset pushed to our webhook."""
        _LOGGER.debug("Push from %s: %s", self.client.host, event)
        now = dt_util.utcnow()
        self.push.last_event = PushEvent(event, now, dict(params))

        if event in BATTERY_SLOTS.values():
            level = to_int(params.get("b"))
            if level is None:
                level = to_int(str(params.get("l", "")).removesuffix("%"))
            self.battery_event = BatteryEvent(event == "battery_low", level, now)
            self.async_update_listeners()
            return

        if event in CALL_EVENT_TYPES:
            key = (event, params.get("r", ""), params.get("n", ""))
            last = self._last_call_push
            if last is not None and last[:3] == key and now - last[3] < REPEAT_WINDOW:
                _LOGGER.debug("Ignoring repeated %s from %s", event, self.client.host)
                return
            self._last_call_push = (*key, now)

        calls: list[tuple[str, dict[str, str]]] = []
        if event == "established" and not self.reports_answered and self._is_incoming(params):
            attributes = self._call_attributes("answered", params)
            calls.append((CALL_EVENT_TYPES["answered"], attributes))
            number, name = attributes["number"], attributes["name"]
            if all(call[0] != number for call in self._calls):
                # Auto-answered. Keep the name for the hang-up, which may not have it.
                self._calls = [*self._calls[-(MAX_CALLS - 1) :], (number, name, False)]
        if event == "idle":
            # An outgoing call hung up before it was answered ends with idle
            # alone, no terminated. A terminated would have cleared the call.
            # An incoming call is left alone: its idle comes just before missed.
            for number, name, outgoing in self._calls:
                if outgoing:
                    calls.append((CALL_EVENT_TYPES["terminated"], {"number": number, "name": name}))
            self._calls = [call for call in self._calls if not call[2]]
        if event in CALL_EVENT_TYPES:
            attributes = self._call_attributes(event, params)
            calls.append((CALL_EVENT_TYPES[event], attributes))
            # Match the hang-up to the right line by the corrected number.
            params = {**params, "r": attributes["number"]}
        updated = apply_push(self.data, event, params) if self.data is not None else None
        if updated is not None and updated is not self.data:
            if self.last_update_success:
                self.async_set_updated_data(updated)
            else:
                # Not async_set_updated_data: that would end the outage, and
                # the next failed poll would log it all over again.
                self.data = updated
                self.pushed_during_outage = True
                self.async_update_listeners()
        else:
            # Still news: the last pushed event sensor shows every push.
            self.async_update_listeners()
        # Fire call events only now. After a failed poll the entities are
        # unavailable until the update above; an event fired before it would
        # show up as a change from unavailable, which automations ignore.
        for event_type, attributes in calls:
            async_dispatcher_send(
                self.hass, signal_call(self.config_entry.entry_id), event_type, attributes
            )
        if event in EVENT_SLOTS.values():
            # Confirm with what the handset reports, rather than wait for the poll.
            self.config_entry.async_create_task(self.hass, self.async_request_refresh())

    def _is_incoming(self, params: Mapping[str, str]) -> bool:
        """Whether a call just established came in, rather than went out.

        An auto-answered call on the GRP2612P has no `incoming` before it, so a
        number that matches no call in progress is one of those, unless an
        outgoing call is waiting to be answered.
        """
        number = params.get("r", "")
        call = next((c for c in reversed(self._calls) if c[0] == number), None)
        if call is not None:
            return not call[2]
        return not any(outgoing for _, _, outgoing in self._calls)

    def _call_attributes(self, event: str, params: Mapping[str, str]) -> dict[str, str]:
        """The other party's details for a call event.

        Both come from the event that started the call where the handset gets
        them wrong: on 1.0.1.87 the hang-up after an incoming call has the
        number where the name should be, and after an outgoing call every
        firmware seen (1.0.1.71, 1.0.3.35) reports the handset's own number and
        name instead of the far end's.
        """
        number, name = params.get("r", ""), params.get("n", "")
        if event in ("incoming", "outgoing"):
            self._calls = [*self._calls[-(MAX_CALLS - 1) :], (number, name, event == "outgoing")]
            return {"number": number, "name": name}
        # The call this event is about: the latest with its number, or for a
        # hang-up reporting the handset's own number, the latest outgoing one.
        call = next((c for c in reversed(self._calls) if c[0] == number), None)
        if call is None and event == "terminated":
            call = next((c for c in reversed(self._calls) if c[2]), None)
        if call is None and event in ("missed", "rejected", "terminated") and len(self._calls) == 1:
            # The only call there is; drop it rather than keep it forever.
            self._calls.clear()
        if call is not None:
            known_number, known_name, outgoing = call
            if event == "terminated" and outgoing:
                number, name = known_number, known_name
            elif name in ("", number):
                name = known_name
            if event in ("missed", "rejected", "terminated"):
                self._calls.remove(call)
        return {"number": number, "name": name}

    @callback
    def async_cancel_claim_retry(self) -> None:
        if self.cancel_claim_retry is not None:
            self.cancel_claim_retry()
            self.cancel_claim_retry = None

    async def async_shutdown(self) -> None:
        self.async_cancel_claim_retry()
        await super().async_shutdown()
        await self.client.async_logout()


def _auth_failed(err: InvalidAuth | AccountLocked) -> ConfigEntryAuthFailed:
    if isinstance(err, AccountLocked):
        return ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="account_locked")
    return ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="auth_failed")


def to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
