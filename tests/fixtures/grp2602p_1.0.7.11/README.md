# GRP2602P, firmware 1.0.7.11

Captured from a GRP2602P, a wired desk phone with a monochrome screen, before it was set up with a SIP account.

| | |
|---|---|
| Model | Grandstream GRP2602P |
| Firmware | prog 1.0.7.11 |
| Captured | 2026-12-23, over HTTPS |
| Accounts | `login_admin.json` as admin; everything else as user, except `model_define.json`, which needs no login |
| SIP server | none configured |

Sanitized the same way as the parent folder (see ../README.md).

Like the GRP2612P (see ../grp2612p_1.0.13.122/README.md): the role at login is plain text, a dead session answers `config_get` with empty settings, there's no battery, and the backlight timeout isn't P1413.

Differences from the GRP2612P:

- **The screen brightness (P334) goes from 0 (off) to 8**, not up to 100.
- **`user` can change everything `admin` can**, as far as tried: event URLs, volumes, brightness, headset ringing, auto-answer. Not visible in these files.
- **Every event URL slot the WP826 has is there**, except the two for the battery.
- **No speaker or earpiece volume.** `sp_vol` and `hn_vol` come back empty for both accounts.
- **DND changes made on the phone apply at once**, without the GRP2612P's accept step, and send their event.
- `AccountRegistered2` to `4` are reported.
- `api-wifi_status_get` answers with an empty status, though there's no Wi-Fi (`support_wifi` is false).
- Several logins on one account can coexist, but logging out of one ends the others, as on the WP826 with 1.0.1.87.
