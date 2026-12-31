# GRP2612P, firmware 1.0.13.122

Captured from a factory-fresh GRP2612P, a wired desk phone, to see how far its web API matches the WP826's.

| | |
|---|---|
| Model | Grandstream GRP2612P |
| Firmware | prog 1.0.13.122 |
| Captured | 2026-12-23, over HTTPS |
| Accounts | `login_admin.json` as admin; everything else as user, except `model_define.json`, which needs no login |
| SIP server | none configured |

Sanitized the same way as the parent folder (see ../README.md). `login_admin.json` and `login_user.json` were rebuilt from the fields and values seen at login, with a placeholder `sid`; the rest are captured responses.

Differences from the WP826:

- **The role at login is plain text**, `user` or `admin`, not `sha256(role + sid)`.
- **A dead session gets an ordinary `config_get` answer**, with every setting empty, like the WP826 on 1.0.1.71. Runtime values such as `:dnd` are filled in even then. `config_get_logged_out.json` is that answer.
- **No Wi-Fi and no battery.** `support_wifi` is false in `model_define.json`, and `api-wifi_status_get` answers "success" without a status (`wifi_status.json`). `api-get_battery_status` is a 404 for both accounts, and there are no battery event URL slots.
- **Fewer settings.** The backlight timeout isn't P1413, and the keypad backlight, ring mode, notification sound, vibration, silent charging, LED and Wi-Fi power save settings are missing.
- **`user` can change less.** The phone answers "success" and ignores the change when `user` writes an event URL, ring volume, headset ringing or auto-answer. `admin` can write all of them. Not visible in these files; `become_grp2612p()` in `fake_phone.py` reproduces it.
- **DND events only come from the phone itself.** Turning DND on or off there sends one (once the change is accepted on screen); a remote `:dnd` write doesn't, though it does on the WP826.
- `api-get_phone_status` answers `unavailable`: no account was registered.
