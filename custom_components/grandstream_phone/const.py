"""Constants for the Grandstream Phone integration."""

DOMAIN = "grandstream_phone"
MANUFACTURER = "Grandstream"

CONF_MODEL = "model"

# The handset's least-privileged web account. Its name is fixed by firmware.
DEFAULT_USERNAME = "user"

# Polling interval, in seconds (options flow). Pushed events cover the time in
# between, so this mostly bounds how stale settings changed on the handset get.
CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL = 30
MIN_SCAN_INTERVAL = 10
MAX_SCAN_INTERVAL = 300

# Models tested end to end, so the config flow doesn't ask for confirmation.
# Add a model here only with a contributor's report (see README).
VERIFIED_MODELS = frozenset({"GRP2602P", "GRP2612P", "WP826"})

# Untested models that run the same firmware file as a tested one, by the tested
# one. From Grandstream's release notes (WP8x6 1.0.3.40, GRP260x 1.0.7.74 and
# GRP26xx 1.0.15.23). The README has the same list.
SAME_FIRMWARE = {
    "GRP2602P": frozenset({
        "GRP2601", "GRP2601P", "GRP2602", "GRP2602G", "GRP2602W",
        "GRP2603", "GRP2603P", "GRP2604", "GRP2604P",
    }),
    "GRP2612P": frozenset({
        "GRP2610", "GRP2610P", "GRP2611G", "GRP2612", "GRP2612G", "GRP2612W", "GRP2613",
    }),
    "WP826": frozenset({"WP816", "WP836"}),
}

# Models known to report the unread voicemail count: the tested ones that have,
# and those with the same firmware. Others get the sensor once they report a
# count. An empty answer doesn't settle it: a WP826 gives one too until it knows
# the count, and a GRP2612P always has (1.0.13.122 and 1.0.15.23, with a message
# waiting and shown on its screen).
MODELS_WITH_VOICEMAIL = frozenset({"GRP2602P", "WP826"}).union(
    SAME_FIRMWARE["GRP2602P"], SAME_FIRMWARE["WP826"]
)

# Setting keys, as the handset's config API names them: P-numbers without the
# "P", runtime values with a leading colon. Verified on WP826 fw 1.0.3.35.
KEY_LCD_BRIGHTNESS = "334"  # 10-100, steps of 10
KEY_BACKLIGHT_TIMEOUT = "1413"  # seconds; 0 = never
KEY_KEYPAD_BACKLIGHT = "22234"  # 0 off, 1 on, 2 auto
KEY_MISSED_CALL_BACKLIGHT = "351"  # 0 always on, 1 timeout, 2 dim; while charging
KEY_RING_VOLUME = "8352"  # 0-10
KEY_DND = ":dnd"  # 0/1, runtime state
KEY_WIFI_POWER_SAVE = "82269"  # 0 generic PSM, 4 U-APSD, 3 disabled
# Phone-wide, all accounts. 1.0.3.40 takes 0-10 and ignores 11 and up.
KEY_AUTO_ANSWER_DELAY = "8486"  # seconds
# Sound. Verified writable by `user` on WP826 fw 1.0.3.40.
KEY_SPEAKER_VOLUME = "sp_vol"  # 1-8
KEY_EARPIECE_VOLUME = "hn_vol"  # 1-8; the handset calls it handset volume
KEY_RING_MODE = "82311"  # 0 off, 1 on, 2 on without fade-in
KEY_NOTIFICATION_SOUND = "82312"  # 0/1
KEY_VIBRATE_CALLS = "82314"  # 0/1
KEY_VIBRATE_NOTIFICATIONS = "82315"  # 0/1
KEY_SILENT_CHARGING = "22651"  # 0/1: silent while on the charger
KEY_HEADSET_RING = "1439"  # with a headset: 0 ring it only, 1 it and the speaker, 2 speaker only
# Notification LED, per reason it lights. Stored inverted: 0 lights it, 1 doesn't
# (the web UI flips them; seen on the handset, WP826 fw 1.0.3.40). Writable by
# `user`. P82287 (charging) is left out: neither the web UI nor the handset's
# menu has it.
LED_KEYS = {
    "incoming_call": "82285",
    "missed_call": "82286",
    "charged": "82288",
    "voicemail": "82289",
    "message": "82290",  # instant message
}


# Per SIP account (1-3 on WP826). The handset answers these for any account
# number, including ones it doesn't have, so the account list comes from
# api-get_accounts instead.
def key_unread_voicemail(account: int) -> str:
    return f":unread_vm_{account}"  # seen empty on a WP826 that had no voicemail yet


def key_account_registered(account: int) -> str:
    return f"AccountRegistered{account}"  # 0/1


# Account settings are P-numbers with no pattern across accounts; these come
# from the web UI's account map (/pmap/acct.pmap.js). Writable by `user`.
_AUTO_ANSWER_KEYS = {1: "90", 2: "425", 3: "525"}


def key_auto_answer(account: int) -> str | None:
    """0/1. None for an account number the map doesn't cover."""
    return _AUTO_ANSWER_KEYS.get(account)


KEY_UNREAD_VOICEMAIL = key_unread_voicemail(1)
KEY_ACCOUNT_REGISTERED = key_account_registered(1)

POLLED_KEYS = (
    KEY_LCD_BRIGHTNESS,
    KEY_BACKLIGHT_TIMEOUT,
    KEY_KEYPAD_BACKLIGHT,
    KEY_MISSED_CALL_BACKLIGHT,
    KEY_RING_VOLUME,
    KEY_DND,
    KEY_UNREAD_VOICEMAIL,
    KEY_ACCOUNT_REGISTERED,
    KEY_WIFI_POWER_SAVE,
    KEY_AUTO_ANSWER_DELAY,
    KEY_SPEAKER_VOLUME,
    KEY_EARPIECE_VOLUME,
    KEY_RING_MODE,
    KEY_NOTIFICATION_SOUND,
    KEY_VIBRATE_CALLS,
    KEY_VIBRATE_NOTIFICATIONS,
    KEY_SILENT_CHARGING,
    KEY_HEADSET_RING,
    *LED_KEYS.values(),
)

# Where to report a model that isn't in VERIFIED_MODELS.
DEVICE_SUPPORT_URL = (
    "https://github.com/eklundjon/ha-grandstream-phone/issues/new?template=device_support.yml"
)
