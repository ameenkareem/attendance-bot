"""
Employee attendance Telegram bot.

Employees tap "Check In" / "Check Out", share their live GPS location and send a
selfie. The bot stores the server time (not the phone's), the coordinates, the
distance from the office and the photo, and forwards each event to the admins.
"""
import csv
import io
import logging
import math
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Dubai"))
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
PHOTO_DIR = DATA_DIR / "photos"
DB_PATH = DATA_DIR / "attendance.db"


def _float_env(name):
    v = os.getenv(name, "").strip()
    return float(v) if v else None


OFFICE_LAT = _float_env("OFFICE_LAT")
OFFICE_LON = _float_env("OFFICE_LON")
OFFICE_RADIUS_M = _float_env("OFFICE_RADIUS_M") or 200.0
# true  -> refuse check-in/out outside the radius
# false -> accept it but flag it ⚠️ for the admin
GEOFENCE_STRICT = os.getenv("GEOFENCE_STRICT", "false").lower() in ("1", "true", "yes")
STEP_TIMEOUT = timedelta(minutes=int(os.getenv("STEP_TIMEOUT_MIN", "5")))

BTN_IN = "✅ Check In"
BTN_OUT = "🏁 Check Out"
BTN_STATUS = "📋 My Status"
BTN_CANCEL = "❌ Cancel"
BTN_LOCATION = "📍 Send my location"

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("attendance")

# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS employees (
    user_id    INTEGER PRIMARY KEY,
    full_name  TEXT NOT NULL,
    username   TEXT,
    status     TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | blocked
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shifts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL REFERENCES employees(user_id),
    in_time        TEXT NOT NULL,      -- UTC ISO-8601
    in_lat         REAL, in_lon REAL, in_accuracy REAL,
    in_distance_m  REAL, in_outside INTEGER DEFAULT 0,
    in_photo       TEXT, in_photo_id TEXT,
    out_time       TEXT,
    out_lat        REAL, out_lon REAL, out_accuracy REAL,
    out_distance_m REAL, out_outside INTEGER DEFAULT 0,
    out_photo      TEXT, out_photo_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_shifts_user ON shifts(user_id, in_time);
CREATE INDEX IF NOT EXISTS idx_shifts_time ON shifts(in_time);
"""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(SCHEMA)


def get_employee(user_id):
    with db() as conn:
        return conn.execute("SELECT * FROM employees WHERE user_id=?", (user_id,)).fetchone()


def get_open_shift(user_id):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM shifts WHERE user_id=? AND out_time IS NULL ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()


def set_status(user_id, status):
    with db() as conn:
        conn.execute("UPDATE employees SET status=? WHERE user_id=?", (status, user_id))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def utcnow():
    return datetime.now(timezone.utc)


def local(ts_iso):
    return datetime.fromisoformat(ts_iso).astimezone(TZ)


def fmt(ts_iso, with_date=True):
    return local(ts_iso).strftime("%d %b %Y, %H:%M" if with_date else "%H:%M")


def fmt_duration(td):
    mins = int(td.total_seconds() // 60)
    return f"{mins // 60}h {mins % 60:02d}m"


def maps_link(lat, lon):
    return f"https://maps.google.com/?q={lat:.6f},{lon:.6f}" if lat is not None else ""


def distance_m(lat1, lon1, lat2, lon2):
    """Great-circle distance in metres."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def main_menu():
    return ReplyKeyboardMarkup([[BTN_IN, BTN_OUT], [BTN_STATUS]], resize_keyboard=True)


def location_kb():
    return ReplyKeyboardMarkup(
        [[KeyboardButton(BTN_LOCATION, request_location=True)], [BTN_CANCEL]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def cancel_kb():
    return ReplyKeyboardMarkup([[BTN_CANCEL]], resize_keyboard=True)


def is_admin(update: Update):
    return update.effective_user and update.effective_user.id in ADMIN_IDS


async def notify_admins(context, text, photo_id=None, lat=None, lon=None, markup=None):
    for admin_id in ADMIN_IDS:
        try:
            if photo_id:
                await context.bot.send_photo(admin_id, photo_id, caption=text, reply_markup=markup)
            else:
                await context.bot.send_message(admin_id, text, reply_markup=markup)
            if lat is not None:
                await context.bot.send_location(admin_id, latitude=lat, longitude=lon)
        except Exception as e:  # admin may not have started the bot yet
            log.warning("Could not notify admin %s: %s", admin_id, e)


def get_flow(context):
    """Return the in-progress check-in/out flow, or None if missing/expired."""
    flow = context.user_data.get("flow")
    if flow and utcnow() - flow["step_started"] > STEP_TIMEOUT:
        context.user_data.pop("flow", None)
        return "expired"
    return flow


# --------------------------------------------------------------------------- #
# Employee side
# --------------------------------------------------------------------------- #
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    emp = get_employee(update.effective_user.id)
    if not emp:
        context.user_data["awaiting_name"] = True
        await update.message.reply_text("👋 Welcome! Please type your *full name* to register.",
                                        parse_mode="Markdown")
    elif emp["status"] == "pending":
        await update.message.reply_text("⏳ Your registration is waiting for admin approval.")
    elif emp["status"] == "blocked":
        await update.message.reply_text("⛔ Your access has been disabled. Contact your manager.")
    else:
        await update.message.reply_text(f"Hi {emp['full_name']}! Choose an option:",
                                        reply_markup=main_menu())


async def register(update: Update, context: ContextTypes.DEFAULT_TYPE, name: str):
    user = update.effective_user
    if len(name) < 3 or len(name) > 80:
        await update.message.reply_text("Please send your full name (3–80 characters).")
        return
    status = "approved" if user.id in ADMIN_IDS else "pending"
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO employees(user_id, full_name, username, status, created_at) "
            "VALUES (?,?,?,?,?)",
            (user.id, name, user.username, status, utcnow().isoformat()),
        )
    context.user_data.pop("awaiting_name", None)
    if status == "approved":
        await update.message.reply_text(f"✅ Registered as {name}.", reply_markup=main_menu())
        return
    await update.message.reply_text("📨 Thanks! An admin needs to approve you before you can check in.")
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"approve:{user.id}"),
        InlineKeyboardButton("⛔ Reject", callback_data=f"block:{user.id}"),
    ]])
    uname = f" (@{user.username})" if user.username else ""
    await notify_admins(context, f"🆕 New registration\n{name}{uname}\nID: {user.id}", markup=markup)


async def require_approved(update: Update):
    emp = get_employee(update.effective_user.id)
    if not emp:
        await update.message.reply_text("Please send /start to register first.")
        return None
    if emp["status"] != "approved":
        await update.message.reply_text("⏳ You are not approved yet.")
        return None
    return emp


async def begin_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str):
    emp = await require_approved(update)
    if not emp:
        return
    shift = get_open_shift(emp["user_id"])
    if kind == "in" and shift:
        await update.message.reply_text(
            f"You are already checked in since {fmt(shift['in_time'])}. Check out first.",
            reply_markup=main_menu())
        return
    if kind == "out" and not shift:
        await update.message.reply_text("You are not checked in.", reply_markup=main_menu())
        return
    context.user_data["flow"] = {"kind": kind, "step": "location", "step_started": utcnow()}
    label = "CHECK IN" if kind == "in" else "CHECK OUT"
    await update.message.reply_text(
        f"*{label}* — step 1 of 2\n\nTap *{BTN_LOCATION}* below to share where you are right now.",
        parse_mode="Markdown", reply_markup=location_kb())


async def on_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    flow = get_flow(context)
    if flow == "expired":
        await msg.reply_text("⌛ That took too long. Please start again.", reply_markup=main_menu())
        return
    if not flow or flow["step"] != "location":
        await msg.reply_text("Tap Check In or Check Out first.", reply_markup=main_menu())
        return
    if msg.forward_origin or msg.venue:
        await msg.reply_text("❌ Forwarded locations and places are not accepted. "
                             f"Use the *{BTN_LOCATION}* button.", parse_mode="Markdown",
                             reply_markup=location_kb())
        return

    loc = msg.location
    dist = None
    outside = False
    if OFFICE_LAT is not None and OFFICE_LON is not None:
        dist = distance_m(loc.latitude, loc.longitude, OFFICE_LAT, OFFICE_LON)
        outside = dist > OFFICE_RADIUS_M
        if outside and GEOFENCE_STRICT:
            await msg.reply_text(
                f"📍 You are about {dist:.0f} m from the office (allowed: {OFFICE_RADIUS_M:.0f} m).\n"
                "Move closer and try again.", reply_markup=location_kb())
            return

    flow.update(lat=loc.latitude, lon=loc.longitude, accuracy=loc.horizontal_accuracy,
                dist=dist, outside=outside, step="photo", step_started=utcnow())
    await msg.reply_text("Step 2 of 2 📸\n\nTake a *selfie* now and send it as a photo.",
                         parse_mode="Markdown", reply_markup=cancel_kb())


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = update.effective_user
    flow = get_flow(context)
    if flow == "expired":
        await msg.reply_text("⌛ That took too long. Please start again.", reply_markup=main_menu())
        return
    if not flow or flow["step"] != "photo":
        await msg.reply_text("Tap Check In or Check Out first.", reply_markup=main_menu())
        return
    if msg.forward_origin:
        await msg.reply_text("❌ Forwarded photos are not accepted. Take a new selfie.")
        return
    emp = get_employee(user.id)
    if not emp or emp["status"] != "approved":
        context.user_data.pop("flow", None)
        await msg.reply_text("⏳ You are not approved.")
        return

    now = utcnow()
    kind = flow["kind"]
    photo = msg.photo[-1]  # largest size
    path = PHOTO_DIR / f"{user.id}_{now.astimezone(TZ):%Y%m%d_%H%M%S}_{kind}.jpg"
    tg_file = await photo.get_file()
    await tg_file.download_to_drive(path)

    shift = get_open_shift(user.id)
    with db() as conn:
        if kind == "in":
            if shift:  # checked in from another device in the meantime
                context.user_data.pop("flow", None)
                await msg.reply_text("You are already checked in.", reply_markup=main_menu())
                return
            cur = conn.execute(
                "INSERT INTO shifts(user_id, in_time, in_lat, in_lon, in_accuracy, in_distance_m, "
                "in_outside, in_photo, in_photo_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (user.id, now.isoformat(), flow["lat"], flow["lon"], flow["accuracy"],
                 flow["dist"], int(flow["outside"]), str(path), photo.file_id),
            )
            shift_id = cur.lastrowid
        else:
            if not shift:
                context.user_data.pop("flow", None)
                await msg.reply_text("You are not checked in.", reply_markup=main_menu())
                return
            conn.execute(
                "UPDATE shifts SET out_time=?, out_lat=?, out_lon=?, out_accuracy=?, "
                "out_distance_m=?, out_outside=?, out_photo=?, out_photo_id=? WHERE id=?",
                (now.isoformat(), flow["lat"], flow["lon"], flow["accuracy"], flow["dist"],
                 int(flow["outside"]), str(path), photo.file_id, shift["id"]),
            )
            shift_id = shift["id"]
    context.user_data.pop("flow", None)

    when = fmt(now.isoformat())
    worked = ""
    if kind == "out":
        worked = f"\n⏱ Worked: {fmt_duration(now - datetime.fromisoformat(shift['in_time']))}"
    where = ""
    if flow["dist"] is not None:
        where = f"\n📏 {flow['dist']:.0f} m from office" + (" ⚠️ OUTSIDE" if flow["outside"] else "")

    title = "✅ Checked IN" if kind == "in" else "🏁 Checked OUT"
    await msg.reply_text(f"{title} at {when}{worked}", reply_markup=main_menu())
    await notify_admins(
        context,
        f"{title}: {emp['full_name']}\n🕒 {when}{worked}{where}\n#shift{shift_id}",
        photo_id=photo.file_id, lat=flow["lat"], lon=flow["lon"],
    )


async def on_image_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Please send the selfie as a normal *photo*, not as a file.",
                                    parse_mode="Markdown")


async def show_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    emp = await require_approved(update)
    if not emp:
        return
    shift = get_open_shift(emp["user_id"])
    if shift:
        elapsed = fmt_duration(utcnow() - datetime.fromisoformat(shift["in_time"]))
        text = f"🟢 Checked in since {fmt(shift['in_time'])} ({elapsed} so far)."
    else:
        with db() as conn:
            last = conn.execute("SELECT * FROM shifts WHERE user_id=? ORDER BY id DESC LIMIT 1",
                                (emp["user_id"],)).fetchone()
        text = "⚪ Not checked in."
        if last:
            dur = datetime.fromisoformat(last["out_time"]) - datetime.fromisoformat(last["in_time"])
            text += (f"\nLast shift: {fmt(last['in_time'])} → {fmt(last['out_time'], False)}"
                     f" ({fmt_duration(dur)})")
    await update.message.reply_text(text, reply_markup=main_menu())


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if context.user_data.get("awaiting_name"):
        await register(update, context, text)
        return
    if text == BTN_CANCEL:
        context.user_data.pop("flow", None)
        await update.message.reply_text("Cancelled.", reply_markup=main_menu())
    elif text == BTN_IN:
        await begin_flow(update, context, "in")
    elif text == BTN_OUT:
        await begin_flow(update, context, "out")
    elif text == BTN_STATUS:
        await show_status(update, context)
    else:
        flow = context.user_data.get("flow")
        if flow and flow["step"] == "location":
            await update.message.reply_text(f"Please tap *{BTN_LOCATION}*.", parse_mode="Markdown",
                                            reply_markup=location_kb())
        elif flow and flow["step"] == "photo":
            await update.message.reply_text("Please send a selfie photo.", reply_markup=cancel_kb())
        else:
            await start(update, context)


# --------------------------------------------------------------------------- #
# Admin side
# --------------------------------------------------------------------------- #
async def on_admin_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        await q.answer("Admins only", show_alert=True)
        return
    action, uid = q.data.split(":")
    uid = int(uid)
    emp = get_employee(uid)
    if not emp:
        await q.answer("Employee not found", show_alert=True)
        return
    set_status(uid, "approved" if action == "approve" else "blocked")
    await q.answer("Done")
    verdict = "✅ Approved" if action == "approve" else "⛔ Rejected"
    await q.edit_message_text(f"{q.message.text}\n\n{verdict} by {q.from_user.first_name}")
    try:
        if action == "approve":
            await context.bot.send_message(uid, "🎉 You're approved! You can now check in.",
                                           reply_markup=main_menu())
        else:
            await context.bot.send_message(uid, "⛔ Your registration was rejected.")
    except Exception as e:
        log.warning("Could not message %s: %s", uid, e)


async def admin_only(update: Update):
    if not is_admin(update):
        await update.message.reply_text("Admins only.")
        return False
    return True


async def cmd_employees(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_only(update):
        return
    with db() as conn:
        rows = conn.execute("SELECT * FROM employees ORDER BY status, full_name").fetchall()
    if not rows:
        await update.message.reply_text("No employees yet.")
        return
    icon = {"approved": "✅", "pending": "⏳", "blocked": "⛔"}
    lines = [f"{icon.get(r['status'], '?')} {r['full_name']} — `{r['user_id']}`" for r in rows]
    await update.message.reply_text("👥 Employees\n\n" + "\n".join(lines), parse_mode="Markdown")


async def cmd_set_status(update: Update, context: ContextTypes.DEFAULT_TYPE, status: str):
    if not await admin_only(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(f"Usage: /{'approve' if status == 'approved' else 'block'} <user_id>")
        return
    uid = int(context.args[0])
    if not get_employee(uid):
        await update.message.reply_text("No employee with that ID. See /employees")
        return
    set_status(uid, status)
    await update.message.reply_text(f"Employee {uid} is now {status}.")


async def cmd_approve(update, context):
    await cmd_set_status(update, context, "approved")


async def cmd_block(update, context):
    await cmd_set_status(update, context, "blocked")


def local_day_bounds_utc(start_day: date, end_day: date):
    """Local calendar days [start_day, end_day] -> UTC ISO strings [lo, hi)."""
    lo = datetime.combine(start_day, datetime.min.time(), TZ).astimezone(timezone.utc)
    hi = datetime.combine(end_day + timedelta(days=1), datetime.min.time(), TZ).astimezone(timezone.utc)
    return lo.isoformat(), hi.isoformat()


def fetch_shifts(start_day: date, end_day: date):
    lo, hi = local_day_bounds_utc(start_day, end_day)
    with db() as conn:
        return conn.execute(
            "SELECT s.*, e.full_name FROM shifts s JOIN employees e USING(user_id) "
            "WHERE s.in_time >= ? AND s.in_time < ? ORDER BY s.in_time",
            (lo, hi),
        ).fetchall()


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_only(update):
        return
    today = datetime.now(TZ).date()
    rows = fetch_shifts(today, today)
    with db() as conn:
        approved = conn.execute(
            "SELECT full_name, user_id FROM employees WHERE status='approved' ORDER BY full_name"
        ).fetchall()
    seen = {r["user_id"] for r in rows}
    lines = [f"📅 Today — {today:%d %b %Y}\n"]
    for r in rows:
        flag = " ⚠️" if r["in_outside"] or r["out_outside"] else ""
        out = fmt(r["out_time"], False) if r["out_time"] else "still in 🟢"
        lines.append(f"• {r['full_name']}: {fmt(r['in_time'], False)} → {out}{flag}  #shift{r['id']}")
    absent = [a["full_name"] for a in approved if a["user_id"] not in seen]
    if absent:
        lines.append("\n❌ Not checked in: " + ", ".join(absent))
    await update.message.reply_text("\n".join(lines))


def build_report_csv(start_day: date, end_day: date) -> bytes:
    rows = fetch_shifts(start_day, end_day)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Shift ID", "Employee", "Telegram ID", "Date", "Check In", "Check Out", "Hours",
                "In Location", "In Distance (m)", "In Outside Office",
                "Out Location", "Out Distance (m)", "Out Outside Office",
                "In Photo", "Out Photo"])
    for r in rows:
        hours = ""
        if r["out_time"]:
            secs = (datetime.fromisoformat(r["out_time"]) - datetime.fromisoformat(r["in_time"])).total_seconds()
            hours = f"{secs / 3600:.2f}"
        dist = lambda v: f"{v:.0f}" if v is not None else ""
        w.writerow([
            r["id"], r["full_name"], r["user_id"],
            local(r["in_time"]).strftime("%Y-%m-%d"),
            local(r["in_time"]).strftime("%H:%M:%S"),
            local(r["out_time"]).strftime("%Y-%m-%d %H:%M:%S") if r["out_time"] else "",
            hours,
            maps_link(r["in_lat"], r["in_lon"]), dist(r["in_distance_m"]),
            "YES" if r["in_outside"] else "",
            maps_link(r["out_lat"], r["out_lon"]), dist(r["out_distance_m"]),
            "YES" if r["out_outside"] else "",
            r["in_photo"] or "", r["out_photo"] or "",
        ])
    # UTF-8 BOM so Excel opens Arabic names correctly
    return buf.getvalue().encode("utf-8-sig")


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/report                      -> this month
       /report 2026-12-01            -> that day
       /report 2026-12-01 2026-12-15 -> date range"""
    if not await admin_only(update):
        return
    try:
        if len(context.args) >= 2:
            start_day, end_day = date.fromisoformat(context.args[0]), date.fromisoformat(context.args[1])
        elif len(context.args) == 1:
            start_day = end_day = date.fromisoformat(context.args[0])
        else:
            end_day = datetime.now(TZ).date()
            start_day = end_day.replace(day=1)
    except ValueError:
        await update.message.reply_text("Dates must look like 2026-12-01.\nUsage: /report [from] [to]")
        return
    data = build_report_csv(start_day, end_day)
    await update.message.reply_document(
        document=io.BytesIO(data),
        filename=f"attendance_{start_day}_{end_day}.csv",
        caption=f"📊 Attendance {start_day} → {end_day}",
    )


async def cmd_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/photo <shift_id> -> resend the check-in and check-out selfies and locations."""
    if not await admin_only(update):
        return
    if not context.args or not context.args[0].lstrip("#shift").isdigit():
        await update.message.reply_text("Usage: /photo <shift_id>")
        return
    sid = int(context.args[0].lstrip("#shift"))
    with db() as conn:
        r = conn.execute("SELECT s.*, e.full_name FROM shifts s JOIN employees e USING(user_id) "
                         "WHERE s.id=?", (sid,)).fetchone()
    if not r:
        await update.message.reply_text("Shift not found.")
        return
    for kind in ("in", "out"):
        if r[f"{kind}_time"]:
            await update.message.reply_photo(
                r[f"{kind}_photo_id"],
                caption=f"{r['full_name']} — check {kind} {fmt(r[f'{kind}_time'])}\n"
                        f"{maps_link(r[f'{kind}_lat'], r[f'{kind}_lon'])}")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = ("Employees: use the buttons ✅ Check In / 🏁 Check Out / 📋 My Status.\n"
            "Each check needs your live location and a selfie.")
    if is_admin(update):
        text += ("\n\nAdmin commands:\n"
                 "/today — who is in today\n"
                 "/report [from] [to] — CSV export (default: this month)\n"
                 "/photo <shift_id> — show selfies of a shift\n"
                 "/employees — list staff and IDs\n"
                 "/approve <id> · /block <id>\n"
                 "/myid — show your Telegram ID")
    await update.message.reply_text(text)


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Your Telegram ID: `{update.effective_user.id}`",
                                    parse_mode="Markdown")


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Error while handling update", exc_info=context.error)


# --------------------------------------------------------------------------- #
def build_app() -> Application:
    app = Application.builder().token(BOT_TOKEN).build()
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start, filters=private))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CommandHandler("photo", cmd_photo))
    app.add_handler(CommandHandler("employees", cmd_employees))
    app.add_handler(CommandHandler("approve", cmd_approve))
    app.add_handler(CommandHandler("block", cmd_block))
    app.add_handler(CallbackQueryHandler(on_admin_button, pattern=r"^(approve|block):\d+$"))
    app.add_handler(MessageHandler(private & filters.LOCATION & filters.UpdateType.MESSAGE, on_location))
    app.add_handler(MessageHandler(private & filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(private & filters.Document.IMAGE, on_image_document))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    return app


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is not set. Copy .env.example to .env and fill it in.")
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty: nobody can approve employees or get reports.")
    init_db()
    log.info("Bot starting (timezone %s, geofence %s)", TZ,
             f"{OFFICE_RADIUS_M:.0f} m" if OFFICE_LAT is not None else "off")
    build_app().run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
