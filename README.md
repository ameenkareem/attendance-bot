# Attendance Bot (Telegram) + Manager Dashboard

A Telegram bot for employees to check in and out, plus a web dashboard where managers plan the monthly rota.

Every check-in and check-out records:
- **Time.** From the server's clock in Dubai time (`Asia/Dubai`), so changing the phone's clock has no effect.
- **Location.** GPS from Telegram's "Send my location" button.
- **Photo.** A selfie. Managers receive it right away, and it is saved on the server.
- **Rota comparison.** The rostered shift for that day, and whether the employee was on time, late or left early.

Built with Python 3.10+, `python-telegram-bot` v21, Flask and SQLite.

| File | Purpose |
|---|---|
| `bot.py` | The Telegram bot |
| `dashboard.py` + `templates/` | The manager web dashboard |
| `rota.py` | Monthly rota: Excel import/export, shift lookup |
| `attendance.py` | Rota vs. actual check-ins, CSV report |
| `config.py`, `db.py` | Settings (from `.env`) and the database |
| `data/` | Created when the app first runs: database, selfies, uploaded rota files. Not uploaded to GitHub. |

---

## How it works

### Employees (Telegram)
1. Open the bot and send `/start`, then type their full name **exactly as on the rota**. A manager must approve them first.
2. **✅ Check In**, then **📍 Send my location**, then send a selfie. The bot replies with the rostered shift and 🟢 on time or 🟠 late.
3. **🏁 Check Out**: the same steps. The bot shows the hours worked, and 🟠 if they left early.
4. **📋 My Status** shows whether they are checked in now.
5. **📅 My Schedule** shows their shifts for the next 14 days from the rota.

### Managers: web dashboard
Open `http://<spark-ip>:8090` and log in with `DASHBOARD_PASSWORD`.

- **Today.** Everyone on the rota for a day, with their shift, status (🟢 on time, 🟠 late, 🔴 absent, ⏳ due, 🟣 worked but not rostered),
  check-in and check-out times, selfies, map links and hours worked. Use ◀ ▶ to move between days. **⬇ Month CSV** downloads the report.
- **Rota.** The monthly schedule as an editable grid, in the same layout as the Excel ROTA sheet:
  - **Paint.** Click a shift button such as `09:00 - 17:00` or `Off`, then click or drag over cells.
  - **Type** in any cell. Shortcuts: `9-17` becomes `09:00 - 17:00`, `off` becomes `Off`. Overnight shifts like `22:00 - 06:00` work.
    `Leave`, `Sick` or any other word counts as a non-working day.
  - **Paste** a block copied from Excel or Google Sheets.
  - **＋ Add person**, **×** removes a person from that month, and the bottom row counts how many people work each day.
  - **⬆ Upload Excel** replaces the month with the file's contents. **⬇ Download Excel** gives the month in the ROTA layout,
    with drop-down lists. For a new month, the downloaded file starts with last month's people.
  - Click **💾 Save** (or Ctrl+S). The page warns you if you leave with unsaved changes.
- **Staff.** Links each rota name to the person's Telegram account. Exact name matches are linked automatically.
  You can also approve or block Telegram accounts here.

### Managers: Telegram
- Get every check-in and check-out right away, with the selfie, a map pin, the rostered shift and late or early flags.
- Approve or reject new employees with the buttons in the notification.

| Command | What it does |
|---|---|
| `/today` or `/today 2026-12-15` | Rota vs. who came in: absent, late, on time |
| `/rota` or `/rota 2027-01` | Download that month's rota as Excel |
| *send an .xlsx file* | Upload a rota: it replaces each month that is in the file |
| `/report` | CSV of all shifts this month (rota shift, late and early minutes, locations, photos) |
| `/report 2026-12-01 2026-12-31` | CSV for a date range |
| `/photo 12` | Shows both selfies of shift #12 again |
| `/employees` | Telegram accounts, their IDs, and whether they are on the rota |
| `/approve <id>` / `/block <id>` | Approve someone, or block a person who left |
| `/myid` | Shows your own Telegram ID (anyone can use this) |

---

## The rota Excel format

One sheet per month, like `Runners Attendance ROTA.xlsx`:

| | A | B | C | D | E | F | … |
|---|---|---|---|---|---|---|---|
| **1** | Date *(merged A–D)* | | | | 01-Dec-2026 | 02-Dec-2026 | … |
| **2** | ID | Name | Designation | Location | Tuesday | Wednesday | … |
| **3** | 1 | Employee Name | Runner | Site A | 09:00 - 17:00 | Off | … |

- The header row must contain **Name**. The row **above it** must have the dates, as real Excel dates.
  Plain day numbers 1–31 also work if the sheet is named like `December26`.
- **ID**, **Designation** and **Location** are optional.
- A file can hold several months, one sheet each. Empty sheets are skipped.
- Uploading a month **replaces** that month completely. Every uploaded file is also kept in `data/rota_uploads/`.

---

## Before you start: things you need

1. **A bot token.** In Telegram, open **@BotFather** and send `/newbot`. Choose a name and a username ending in `bot`, then copy the token.
2. **The managers' Telegram IDs.** Each manager can get theirs after the bot first runs: they send `/myid` to the bot.
3. **A dashboard password** of at least 8 characters.

---

## Install on the NVIDIA DGX Spark (Linux) — step by step

The Spark runs two small services next to anything else on it, such as another dashboard:

- **The bot** opens **no port**. It only makes outgoing connections to Telegram's servers.
- **The dashboard** is a web page on port **8090**. Change `DASHBOARD_PORT` if another app already uses that port.

Both use the same database file, and together they use well under 200 MB of memory.
DGX OS is Ubuntu-based and comes with Python 3.12, which works. All the libraries are pure Python, so the ARM processor makes no difference.

### 1. Download the code

The repository is public, so no GitHub login is needed:

```bash
sudo apt update
sudo apt install -y git python3-venv
git clone https://github.com/ameenkareem/attendance-bot ~/attendance-bot
cd ~/attendance-bot
```

### 2. Install the Python libraries

```bash
cd ~/attendance-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 3. Configure

```bash
cp .env.example .env
nano .env
```

Fill in the values below. In `nano`, press Ctrl+O then Enter to save, and Ctrl+X to exit.

| Setting | Meaning |
|---|---|
| `BOT_TOKEN` | Token from @BotFather. **Required.** |
| `ADMIN_IDS` | Managers' Telegram IDs, separated by commas, e.g. `111111111,222222222`. |
| `DASHBOARD_PASSWORD` | Password for the web dashboard (8+ characters). **Required for the dashboard.** |
| `DASHBOARD_PORT` | Dashboard port (default 8090). |
| `TIMEZONE` | Default `Asia/Dubai`. |
| `LATE_GRACE_MIN` | Minutes after the shift start before someone counts as late (default 10). |
| `OFFICE_LAT`, `OFFICE_LON` | One office location to check distance against. **Leave empty if staff work at different sites**, or everyone gets flagged. |
| `OFFICE_RADIUS_M`, `GEOFENCE_STRICT` | Allowed distance in metres. `true` refuses check-ins outside it, `false` only flags them ⚠️. |
| `STEP_TIMEOUT_MIN` | Minutes allowed between sharing the location and sending the selfie (default 5). |
| `DATA_DIR` | Where the database and photos are saved (default `data`, inside the bot folder). |

**Never upload `.env` to GitHub.** It contains the bot token, and this repository is **public**: anyone with the token
can control the bot. `.gitignore` already keeps `.env` out. If the token ever leaks, send `/revoke` to @BotFather,
put the new token in `.env` and restart the bot.

### 4. Test both by hand

```bash
cd ~/attendance-bot
.venv/bin/python bot.py          # Ctrl+C to stop
.venv/bin/python dashboard.py    # Ctrl+C to stop
```

- **Bot:** you should see `Bot starting (...)`. In Telegram, send `/start` to the bot and register. If you don't know your ID yet,
  send `/myid`, put that number in `ADMIN_IDS` in `.env`, and restart.
- **Dashboard:** you should see `Dashboard on http://0.0.0.0:8090`. Open `http://<spark-ip>:8090` on a PC or phone on the same network.
  Run `hostname -I` on the Spark to find its IP.

### 5. Run both all the time (start on boot, restart if they crash)

Copy and paste this whole block. `$USER` and `$HOME` are filled in automatically:

```bash
for svc in bot dashboard; do
sudo tee /etc/systemd/system/attendance-$svc.service > /dev/null <<EOF
[Unit]
Description=Attendance $svc
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$HOME/attendance-bot
ExecStart=$HOME/attendance-bot/.venv/bin/python $svc.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
done

sudo systemctl daemon-reload
sudo systemctl enable --now attendance-bot attendance-dashboard
systemctl status attendance-bot attendance-dashboard --no-pager
```

Both should say **`active (running)`**.

> **Upgrading from the first version** (which had only `attendance-bot.service`)? Run
> `cd ~/attendance-bot && git pull && .venv/bin/pip install -r requirements.txt`, add `DASHBOARD_PASSWORD` to `.env`,
> then run step 5 again. Existing check-ins are kept, because the database is upgraded automatically.

### 6. Load the rota and link staff
1. Open the dashboard, go to **Rota**, then **⬆ Upload Excel** and choose your ROTA file. You can also build the month in the grid.
2. Ask each employee to register in the bot with their name **exactly as on the rota**. They are linked automatically.
3. On the **Staff** page, link anyone who did not match by choosing their Telegram account from the list.

### Opening the dashboard from outside the office network
The dashboard uses plain HTTP and a password. Keep it on the local network, or reach it the same way as your other
dashboard on the Spark, for example **Tailscale** or a **Cloudflare Tunnel**, which add HTTPS. Do not open the port directly to the internet.

---

## Daily operation

| Task | Command |
|---|---|
| Live logs | `journalctl -u attendance-bot -f` / `journalctl -u attendance-dashboard -f` |
| Restart after editing `.env` | `sudo systemctl restart attendance-bot attendance-dashboard` |
| Update to the newest code | `cd ~/attendance-bot && git pull && .venv/bin/pip install -r requirements.txt && sudo systemctl restart attendance-bot attendance-dashboard` |

### Backups (important)
Everything is in `~/attendance-bot/data/`:
- `attendance.db`: employees, rota and all shifts (SQLite)
- `photos/`: every selfie
- `rota_uploads/`: every rota Excel file that was uploaded

```bash
# example: daily backup at 23:30 to /mnt/backup (add with: crontab -e)
30 23 * * * tar czf /mnt/backup/attendance-$(date +\%F).tar.gz -C $HOME/attendance-bot data
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `Conflict: terminated by other getUpdates request` | The bot is running in two places with the same token. Only one copy may run. |
| Managers get no notifications | Each manager must open the bot and press **Start** once. Check that their ID is in `ADMIN_IDS`, then restart. |
| Dashboard says `Set DASHBOARD_PASSWORD` | Add `DASHBOARD_PASSWORD=...` (8+ characters) to `.env`, then restart the dashboard. |
| Dashboard does not open from another device | Use the Spark's IP (`hostname -I`), not `localhost`. Check the port is not used by another app (`sudo ss -ltnp \| grep 8090`) and that a firewall allows it (`sudo ufw allow 8090/tcp` if ufw is on). |
| "Not linked" or no rota info at check-in | Link the person on the dashboard **Staff** page. |
| Upload says "No rota found" | The sheet needs a `Name` header with a row of dates directly above it, as in the template. Download one with **⬇ Download Excel** and fill it in. |
| Everyone is flagged ⚠️ outside the office | Staff work at several sites: leave `OFFICE_LAT` empty. Otherwise check the coordinates are not swapped. |
| Bot stops when the Spark sleeps | Turn off sleep and suspend in the Spark's power settings. |

---

## Limits
- Telegram lets a user drop a pin by hand instead of sharing GPS. The bot refuses forwarded locations, but cannot fully stop a fake pin.
  The selfie and the map link are the real checks.
- Telegram cannot force the camera, so someone could send an old photo from the gallery. Forwarded photos are refused.
- If someone forgets to check out, their shift stays open until they do. Check `/today` or the dashboard at the end of the day.
- If two managers edit the same month in the dashboard at the same time, the last one to save wins.
