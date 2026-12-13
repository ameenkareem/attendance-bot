# Attendance Bot (Telegram)

A Telegram bot for employees to check in and out. Every check-in and check-out records:

- **Time.** From the server's clock in Dubai time (`Asia/Dubai`), so changing the phone's clock has no effect.
- **Location.** GPS from Telegram's "Send my location" button, plus the distance from the office.
- **Photo.** A selfie. Managers receive it right away, and it is saved on the server.

Built with Python 3.10+, `python-telegram-bot` v21 and SQLite. Everything is in `bot.py`.

---

## How it works

### Employees
1. Open the bot and send `/start`, then type their full name. A manager must approve them first.
2. **✅ Check In**, then **📍 Send my location**, then send a selfie. There are 5 minutes allowed between steps.
3. **🏁 Check Out**: the same steps. The bot replies with the hours worked.
4. **📋 My Status** shows whether they are checked in now and how long they have worked.

### Managers (admins)
- Get every check-in and check-out right away, with the selfie, a map pin, the distance from the office and a ⚠️ when it was outside the office.
- Approve or reject new employees with the buttons in the notification.

| Command | What it does |
|---|---|
| `/today` | Who checked in today, who left and who has not checked in |
| `/report` | CSV file (opens in Excel) for the current month |
| `/report 2026-12-01` | CSV for one day |
| `/report 2026-12-01 2026-12-31` | CSV for a date range |
| `/photo 12` | Shows both selfies and locations of shift #12 again |
| `/employees` | All staff with their Telegram IDs and status |
| `/approve <id>` / `/block <id>` | Approve someone, or block a person who left |
| `/myid` | Shows your own Telegram ID (anyone can use this) |
| `/help` | Help (admins see the admin commands) |

---

## Before you start: things you need

1. **A bot token.** In Telegram, open **@BotFather** and send `/newbot`. Choose a name and a username ending in `bot`, then copy the token it gives you.
2. **The managers' Telegram IDs.** Each manager can get theirs after the bot first runs: they send `/myid` to the bot. You can also use @userinfobot.
3. **Optional: the office location.** In Google Maps, right-click the office and click the coordinates at the top to copy them, for example `25.197197, 55.274376`.

---

## Install on the NVIDIA DGX Spark (Linux) — step by step

The bot runs next to anything else already on the Spark, such as a dashboard. It **opens no port**: it only makes outgoing
connections to Telegram's servers. So you don't need port forwarding, a domain or HTTPS. The Spark just has to stay
on and connected to the internet. The bot uses about 50 MB of memory and almost no processor.

DGX OS is Ubuntu-based and comes with Python 3.12, which works. All the libraries are pure Python, so the Spark's ARM processor makes no difference.

### 1. Download the code (the repository is private)

```bash
sudo apt update
sudo apt install -y gh git python3-venv
gh auth login                 # choose GitHub.com → HTTPS → log in with a web browser
gh repo clone ameenkareem/attendance-bot ~/attendance-bot
cd ~/attendance-bot
```

> If `gh` is not available, make a GitHub *fine-grained personal access token* with read-only access to this repository.
> Then run `git clone https://github.com/ameenkareem/attendance-bot ~/attendance-bot` and use the token as the password.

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
| `TIMEZONE` | Default `Asia/Dubai`. |
| `OFFICE_LAT`, `OFFICE_LON` | Office coordinates. Leave `OFFICE_LAT=` empty to turn the location check off. |
| `OFFICE_RADIUS_M` | Allowed distance from the office in metres (default 200). |
| `GEOFENCE_STRICT` | `false`: check-ins outside the radius are accepted but flagged ⚠️ (good for field staff). `true`: they are refused. |
| `STEP_TIMEOUT_MIN` | Minutes allowed between sharing the location and sending the selfie (default 5). |
| `DATA_DIR` | Where the database and photos are saved (default `data`, inside the bot folder). |

**Never upload `.env` to GitHub.** It contains the bot token, and `.gitignore` already keeps it out.

### 4. Test it once by hand

```bash
cd ~/attendance-bot
.venv/bin/python bot.py
```

You should see `Bot starting (timezone Asia/Dubai, ...)`. In Telegram, send `/start` to the bot and register.
If you don't know your ID yet, send `/myid`, put that number in `ADMIN_IDS` in `.env`, and restart the bot.
Try a full check-in and check-out, then press **Ctrl+C** to stop.

### 5. Run it all the time (starts on boot, restarts if it crashes)

Copy and paste this whole block. `$USER` and `$HOME` are filled in automatically:

```bash
sudo tee /etc/systemd/system/attendance-bot.service > /dev/null <<EOF
[Unit]
Description=Telegram attendance bot
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$HOME/attendance-bot
ExecStart=$HOME/attendance-bot/.venv/bin/python bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now attendance-bot
systemctl status attendance-bot
```

The status should say **`active (running)`**. Press `q` to leave the status screen.

---

## Daily operation

| Task | Command |
|---|---|
| See the live log | `journalctl -u attendance-bot -f` (Ctrl+C to exit) |
| Restart (for example after editing `.env`) | `sudo systemctl restart attendance-bot` |
| Stop / start | `sudo systemctl stop attendance-bot` / `sudo systemctl start attendance-bot` |
| Update to the newest code | `cd ~/attendance-bot && git pull && .venv/bin/pip install -r requirements.txt && sudo systemctl restart attendance-bot` |

### Backups (important)
All records are in `~/attendance-bot/data/`:
- `attendance.db`: employees and all shifts (SQLite)
- `photos/`: every selfie, named `<telegram-id>_<date>_<time>_<in|out>.jpg`

Back this folder up regularly, for example with a daily copy to an external drive or cloud storage:
```bash
# example: daily backup at 23:30 to /mnt/backup (add with: crontab -e)
30 23 * * * tar czf /mnt/backup/attendance-$(date +\%F).tar.gz -C $HOME/attendance-bot data
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| Log shows `Conflict: terminated by other getUpdates request` | The bot is running in two places with the same token. Stop the other copy on another PC or in another terminal. Only one copy may run. |
| Managers get no notifications | Each manager must open the bot and press **Start** once, because Telegram does not let bots message people first. Check that their ID is in `ADMIN_IDS`, then restart. |
| `BOT_TOKEN is not set` | The `.env` file is missing or not in `~/attendance-bot`. |
| `Unauthorized` / `InvalidToken` | The token is wrong or was revoked. Get it again from @BotFather (`/mybots` → API Token). |
| Employee says "not approved" | Approve them with the button in the notification, or `/employees` then `/approve <id>`. |
| Everyone is flagged ⚠️ outside the office | Check `OFFICE_LAT` / `OFFICE_LON`: they may be swapped, latitude comes first. You can also increase `OFFICE_RADIUS_M`. |
| Bot stops when the Spark sleeps | Turn off sleep and suspend in the Spark's power settings. |

---

## Limits
- Telegram lets a user drop a pin by hand instead of sharing GPS. The bot refuses forwarded locations and places,
  and records the distance from the office, but no Telegram bot can fully stop a fake pin. The selfie and the ⚠️ flag are the real checks.
- Telegram cannot force the camera, so someone could send an old photo from the gallery. Forwarded photos are refused.
- If someone forgets to check out, their shift stays open until they check out, which shows long hours in the report.
  Check `/today` for anyone still checked in at the end of the day.

## Files
| File | Purpose |
|---|---|
| `bot.py` | The whole bot |
| `requirements.txt` | Python libraries |
| `.env.example` | Settings template (copy to `.env`) |
| `data/` | Created when the bot first runs: database and photos. Not uploaded to GitHub. |
