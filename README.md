# Attendance Bot (Telegram)

Employees check in and check out in Telegram. Each record holds:
- **Time.** This is the server's clock, so changing the phone's clock does nothing. Times show in Dubai time.
- **Location.** GPS from the "Send my location" button, plus the distance from the office.
- **Photo.** A selfie, sent to managers and saved on the server.

## Employee flow
1. `/start`, then type full name. This waits until a manager approves it.
2. **✅ Check In**, then **📍 Send my location**, then send a selfie.
3. **🏁 Check Out**: the same steps. The bot shows the hours worked.
4. **📋 My Status** shows whether they are checked in now.

## Manager (admin) features
- Gets every check-in and check-out right away, with the selfie, a map pin and a ⚠️ when it was outside the office.
- Approves or rejects new employees with buttons.
- `/today`: who is in, who has left and who has not checked in.
- `/report`: Excel-ready CSV for this month. `/report 2026-12-01 2026-12-15` for a date range.
- `/photo 12`: shows both selfies of shift #12 again.
- `/employees`, `/approve <id>`, `/block <id>` (for staff who leave).

## Setup (about 10 minutes)
1. In Telegram, open **@BotFather**, send `/newbot` and copy the token.
2. On the server or PC that will run the bot (Python 3.10+):
   ```bash
   pip install -r requirements.txt
   cp .env.example .env      # then edit .env
   python bot.py
   ```
3. Put the token in `.env`. Start the bot, send `/myid` and put that number in `ADMIN_IDS`. Restart the bot.
4. Optional: set `OFFICE_LAT` / `OFFICE_LON`. In Google Maps, right-click the office and click the coordinates to copy them.
   - `GEOFENCE_STRICT=false`: check-ins outside the radius are accepted and flagged ⚠️ (good for field staff).
   - `GEOFENCE_STRICT=true`: check-ins outside the radius are refused.

Data is saved in `data/attendance.db` (SQLite) and the selfies in `data/photos/`. Back up that folder.

The bot must run all the time, so use a small VPS (for example Hetzner, DigitalOcean or AWS Lightsail) with
`systemd`, `pm2` or `screen`. It uses polling, so no domain or HTTPS is needed.

## Limits
- Telegram lets a user drop a pin by hand instead of sharing GPS. The bot refuses forwarded locations and
  places, and records the distance from the office, but no Telegram bot can fully stop a fake pin.
  The selfie, plus manager review of ⚠️ entries, is the real check.
- Telegram cannot force the camera, so someone could send an old photo from the gallery. Forwarded photos are refused.
