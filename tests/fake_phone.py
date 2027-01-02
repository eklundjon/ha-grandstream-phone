"""A scripted stand-in for a handset, behind a minimal aiohttp-like session.

Its responses come from fixtures/ (see fixtures/README.md), captured from a
Grandstream WP826 on firmware 1.0.3.35. Behavior verified only on that
model and firmware is noted where the fake reproduces it.

It answers the requests GrandstreamClient makes with the captured fixtures and
reproduces the handset behaviors the client has to cope with: the Referer check
on form POSTs, session expiry (401 on api-* endpoints, an error body on
config_get), role-restricted endpoints, and writes the handset ignores.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> Any:
    """A sanitized handset response captured from a WP826 (fw 1.0.3.35)."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


# The handset's event URL settings (P-numbers), as on a WP826.
EVENT_SLOT_KEYS = (
    "8310", "8311", "8312", "22171", "8313", "8314", "8315",
    "8328", "8329", "8316", "8317", "22568", "22570",
)

# The hardware the fixtures were captured from.
SOURCE_MODEL = "WP826"
SOURCE_FIRMWARE = "1.0.3.35"

HOST = "192.168.1.50"
USERNAME = "user"
PASSWORD = "correct horse"
NONCE = load_fixture("access")["body"]


_FIXTURE_ALIASES = {c["pvalue"]: c["alias"] for c in load_fixture("config_get")["configs"]}


def _alias(key: str) -> str:
    """The alias the handset reports for a setting it has.

    P-number settings have one; runtime (":dnd") and text-named keys don't.
    Keys outside the fixture get a made-up alias if they're P-numbers.
    """
    if key in _FIXTURE_ALIASES:
        return _FIXTURE_ALIASES[key]
    return f"test.p{key}" if key.isdigit() else ""


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# The ways a handset answers requests on a session that has ended. Not captured
# for a logout: assumed to be the same there.
DEAD_SESSION_ANSWERS = (
    (401, "<html><body><h1>Unauthorized</h1></body></html>"),
    (200, load_fixture("config_get_session_expired")),
)


@dataclass
class Call:
    method: str
    path: str
    kwargs: dict[str, Any]

    @property
    def form(self) -> Any:
        return self.kwargs.get("data")

    @property
    def headers(self) -> dict[str, str]:
        return self.kwargs.get("headers", {})


class _Resp:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self._payload = payload

    async def __aenter__(self) -> _Resp:
        # Yield like real I/O, so concurrent requests actually interleave.
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(None, (), status=self.status)  # type: ignore[arg-type]

    async def json(self, content_type: str | None = None) -> Any:
        if isinstance(self._payload, str):
            return json.loads(self._payload)
        return self._payload


@dataclass
class FakePhone:
    """Handset state plus knobs for the failure modes under test."""

    role: str = "user"
    # The web account that can log in.
    username: str = USERNAME
    password: str = PASSWORD
    values: dict[str, str] = field(
        default_factory=lambda: {
            **{c["pvalue"]: c["value"] for c in load_fixture("config_get")["configs"]},
            "82269": "0",  # Wi-Fi power save: generic, as shipped
            # Accounts 2 and 3 as read from a WP826 that only uses account 1:
            # not registered, and no voicemail value at all.
            "AccountRegistered2": "0",
            "AccountRegistered3": "0",
            "351": "0",  # missed-call backlight: always on, as on the fixture handset
            # Auto-answer off on accounts 1-3, no delay, as shipped.
            "90": "0",
            "425": "0",
            "525": "0",
            "8486": "0",
            # Sound settings the fixture lacks, as seen on WP826 handsets.
            "hn_vol": "6",
            "82311": "1",
            "82312": "1",
            "82314": "0",
            "82315": "0",
            "22651": "0",
            "1439": "1",
            # Notification LEDs, stored inverted: all on.
            **dict.fromkeys(("82285", "82286", "82288", "82289", "82290"), "0"),
            # The event URL settings ("Action URLs"), empty as shipped.
            **dict.fromkeys(EVENT_SLOT_KEYS, ""),
        }
    )
    # api-get_accounts body: account 1 configured, 2 and 3 empty, as shipped.
    accounts: list[dict[str, Any]] = field(default_factory=lambda: load_fixture("accounts")["body"])
    # Keys whose writes the handset acknowledges but ignores.
    ignored_writes: set[str] = field(default_factory=set)
    # The same, but only for a `user` session.
    user_ignored_writes: set[str] = field(default_factory=set)
    # Paths only an admin session may use (401 otherwise).
    admin_only: set[str] = field(default_factory=lambda: {"/cgi-bin/api-get_battery_status"})
    # Exceptions to raise, in order, before answering any request.
    transport_errors: list[Exception] = field(default_factory=list)
    login_result: str = "success"  # or a fixture name like "login_wrong"
    # Override what the handset reports, e.g. an untested model or another handset.
    model: str = SOURCE_MODEL
    mac: str | None = None
    # Which captured call state the status endpoints report.
    line_fixture: str = "line_status_idle"
    phone_fixture: str = "phone_status_available"
    # How config_get answers a dead session: "error" like 1.0.3.35 and 1.0.1.87,
    # "blank" like 1.0.1.71 (an ordinary answer with every value empty).
    dead_session: str = "error"
    # Whole answers by path, for a model that answers differently. None is a 404.
    answers: dict[str, Any] = field(default_factory=dict)
    # Merged into the model definition's feature flags.
    defines: dict[str, Any] = field(default_factory=dict)
    # Report the role at login as is (GRP2612P) instead of hashed (WP826).
    plain_role: bool = False
    # Answer to a logout, as (status, payload), instead of "success".
    logout_answer: tuple[int, Any] | None = None
    calls: list[Call] = field(default_factory=list)
    sid: str | None = None
    logins: int = 0

    def become_grp2612p(self) -> None:
        """Answer like a GRP2612P desk phone, from its own captures."""
        self._become_desk_phone("grp2612p_1.0.13.122")
        # Acknowledged but ignored for `user`, as tried on the phone.
        self.user_ignored_writes = {*EVENT_SLOT_KEYS, "8352", "1439", "90", "425", "525", "625"}

    def become_grp2602p(self) -> None:
        """Answer like a GRP2602P desk phone, from its own captures."""
        self._become_desk_phone("grp2602p_1.0.7.11")

    def _become_desk_phone(self, folder: str) -> None:
        definition = load_fixture(f"{folder}/model_define")
        self.model = definition["model"]
        self.defines = definition["defines"]
        self.values = {
            c["pvalue"]: c["value"]
            for c in load_fixture(f"{folder}/config_get")["configs"]
            if c["alias"] or c["value"]
        }
        self.accounts = load_fixture(f"{folder}/accounts")["body"]
        self.line_fixture = f"{folder}/line_status_idle"
        self.phone_fixture = f"{folder}/phone_status_unavailable"
        self.answers = {
            "/cgi-bin/api-wifi_status_get": load_fixture(f"{folder}/wifi_status"),
            "/cgi-bin/api-get_battery_status": None,
        }
        self.plain_role = True
        self.dead_session = "blank"

    def expire_session(self) -> None:
        self.sid = None

    # ---- aiohttp.ClientSession surface ---------------------------------- #

    def request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        parts = urlsplit(url)
        path = parts.path
        self.calls.append(Call(method, path, kwargs))
        if self.transport_errors:
            raise self.transport_errors.pop(0)
        # Form POSTs need a same-origin Referer (bare HTML 403 otherwise).
        referer = kwargs.get("headers", {}).get("Referer", "")
        if method == "POST" and referer != f"https://{parts.netloc}/":
            return _Resp(403, "<html><body><h1>Forbidden</h1></body></html>")
        status, payload = self._answer(method, path, kwargs)
        return _Resp(status, payload)

    def get(self, url: str, **kwargs: Any) -> _Resp:
        return self.request("GET", url, **kwargs)

    # ---- handset behavior ------------------------------------------------ #

    def calls_to(self, path: str) -> list[Call]:
        return [c for c in self.calls if c.path == path]

    def _authed(self, kwargs: dict[str, Any]) -> bool:
        cookie = kwargs.get("headers", {}).get("Cookie", "")
        return self.sid is not None and cookie == f"sid={self.sid}"

    def _answer(self, method: str, path: str, kwargs: dict[str, Any]) -> tuple[int, Any]:
        if path == "/json/configs/model.define.js":
            definition = load_fixture("model_define")
            defines = {**definition["defines"], **self.defines}
            return 200, json.dumps({**definition, "model": self.model, "defines": defines})
        if path in self.answers:
            if self.answers[path] is None:
                return 404, "<html><body<h1>Not Found</h1></body></html>"
            return 200, self.answers[path]

        if path == "/cgi-bin/access":
            assert kwargs["data"] == {"access": sha256(self.username)}
            return 200, load_fixture("access")
        if path == "/cgi-bin/dologin":
            return self._dologin(kwargs["data"])
        if path == "/cgi-bin/dologout":
            if self.logout_answer is not None:
                return self.logout_answer
            self.sid = None
            return 200, {"response": "success", "body": "logout"}

        if path == "/cgi-bin/config_get":
            keys = kwargs["params"]["pvalues"].split(",")
            if not self._authed(kwargs):
                if self.dead_session == "blank":
                    # As captured in fixtures/wp826_1.0.1.71/config_get_kicked.json.
                    return 200, {
                        "configs": [
                            {"alias": _alias(k) if k in self.values else "", "pvalue": k, "value": ""}
                            for k in keys
                        ]
                    }
                return 200, load_fixture("config_get_session_expired")
            # Like the WP826: every key asked for is answered. A key the
            # handset doesn't have comes back with an empty value and alias.
            return 200, {
                "configs": [
                    {"alias": _alias(k), "pvalue": k, "value": self.values[k]}
                    if k in self.values
                    else {"alias": "", "pvalue": k, "value": ""}
                    for k in keys
                ]
            }
        if path == "/cgi-bin/config_update":
            if not self._authed(kwargs):
                if self.dead_session == "blank":
                    return 200, load_fixture("config_get_session_expired")
                return 401, "<html><body><h1>Unauthorized</h1></body></html>"
            for k, v in kwargs["json"]["pvalue"].items():
                refused = self.user_ignored_writes if self.role == "user" else set()
                if k not in self.ignored_writes | refused:
                    self.values[k] = v
            return 200, load_fixture("config_update_ok")

        fixtures = {
            "/cgi-bin/api-get_line_status": self.line_fixture,
            "/cgi-bin/api-get_phone_status": self.phone_fixture,
            "/cgi-bin/api-get_battery_status": "battery_status",
            "/cgi-bin/api-wifi_status_get": "wifi_status",
        }
        if path in fixtures:
            if not self._authed(kwargs) or (path in self.admin_only and self.role != "admin"):
                return 401, "<html><body><h1>Unauthorized</h1></body></html>"
            return 200, load_fixture(fixtures[path])
        if path == "/cgi-bin/api-get_accounts":
            if not self._authed(kwargs):
                return 401, "<html><body><h1>Unauthorized</h1></body></html>"
            return 200, {"response": "success", "body": self.accounts}
        return 404, "<html><body<h1>Not Found</h1></body></html>"

    def _dologin(self, form: dict[str, str]) -> tuple[int, Any]:
        if self.login_result != "success":
            return 200, load_fixture(self.login_result)
        if form["username"] != self.username or form["password"] != sha256(self.password + NONCE):
            return 200, load_fixture("login_wrong")
        self.logins += 1
        self.sid = f"{self.logins:064x}"
        body = dict(load_fixture(f"login_{self.role}")["body"])
        body["sid"] = self.sid
        body["role"] = self.role if self.plain_role else sha256(self.role + self.sid)
        if self.mac:
            body["mac"] = self.mac
        return 200, {"response": "success", "body": body}
