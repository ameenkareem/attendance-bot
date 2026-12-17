"""
Employee attendance Telegram bot.

Employees tap "Check In" / "Check Out", share their live GPS location and send a
selfie. The bot stores the server time (not the phone's), the coordinates, the
distance from the office and the photo, compares it with the monthly rota
(late / left early), and forwards each event to the admins.
"""
import html
import io
import logging
import math
from datetime import date, datetime, timedelta, timezone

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

import attendance
import rota
from config import (
    ADMIN_IDS, BOT_TOKEN, GEOFENCE_STRICT, OFFICE_LAT, OFFICE_LON, OFFICE_RADIUS_M,
    PHOTO_DIR, STEP_TIMEOUT, TZ, UPLOAD_DIR, DASHBOARD_PORT,
)
from db import connect as db, init_db

BTN_IN = "✅ Check In"
BTN_OUT = "🏁 Check Out"
BTN_STATUS = "📋 My Status"
BTN_SCHEDULE = "📅 My Schedule"
BTN_CANCEL = "❌ Cancel"
BTN_LOCATION = "📍 Send my location"

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("attendance")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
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


def utcnow():
    return datetime.now(timezone.utc)


def fmt(ts_iso, with_date=True):
    return attendance.local(ts_iso).strftime("%d %b %Y, %H:%M" if with_date else "%H:%M")


def fmt_duration(td):
    mins = int(td.total_seconds() // 60)
    return f"{mins // 60}h {mins % 60:02d}m"


def fmt_minutes(m):
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m} min"


def distance_m(lat1, lon1, lat2, lon2):
    """Great-circle distance in metres."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def main_menu():
    return ReplyKeyboardMarkup([[BTN_IN, BTN_OUT], [BTN_STATUS, BTN_SCHEDULE]], resize_keyboard=True)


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


async def reply_long(update: Update, text: str):
    """Send HTML text, split on line breaks to stay under Telegram's 4096 limit."""
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) > 3900:
            await update.message.reply_text(chunk, parse_mode="HTML")
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await update.message.reply_text(chunk, parse_mode="HTML")


def get_flow(context):
    """Return the in-progress check-in/out flow, or None if missing / 'expired'."""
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
        await update.message.reply_text(
            "👋 Welcome! Please type your *full name* exactly as on the rota.", parse_mode="Markdown")
    elif emp["status"] == "pending":
        await update.message.reply_text("⏳ Your registration is waiting for admin approval.")
    elif emp["status"] == "blocked":
        await update.message.reply_text("⛔ Your access has been disabled. Contact your manager.")
    else:
        await update.message.reply_text(f"Hi {emp['full_name']}! Choose an option:",
                                        reply_markup=main_menu())


async def register(update: Update, context: ContextTypes.DEFAULT_TYPE, name: str):
    user = update.effective_user
    name = " ".join(name.split())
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
        # Link to the rota row with the same name, if it is not linked yet
        staff = conn.execute("SELECT * FROM staff WHERE name_key=? AND telegram_id IS NULL",
                             (rota.name_key(name),)).fetchone()
        if staff:
            conn.execute("UPDATE staff SET telegram_id=? WHERE id=?", (user.id, staff["id"]))
            name = staff["name"]  # use the spelling from the rota
            conn.execute("UPDATE employees SET full_name=? WHERE user_id=?", (name, user.id))
    context.user_data.pop("awaiting_name", None)
    linked = "✅ matched to the rota" if staff else "⚠️ not found on the rota — link it in the dashboard"
    if status == "approved":
        await update.message.reply_text(f"✅ Registered as {name}.", reply_markup=main_menu())
        return
    await update.message.reply_text("📨 Thanks! An admin needs to approve you before you can check in.")
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"approve:{user.id}"),
        InlineKeyboardButton("⛔ Reject", callback_data=f"block:{user.id}"),
    ]])
    uname = f" (@{user.username})" if user.username else ""
    await notify_admins(context, f"🆕 New registration\n{name}{uname}\nID: {user.id}\n{linked}",
                        markup=markup)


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
    rota_line = ""
    with db() as conn:
        if kind == "in":
            if shift:  # checked in from another device in the meantime
                context.user_data.pop("flow", None)
                await msg.reply_text("You are already checked in.", reply_markup=main_menu())
                return
            info = attendance.checkin_rota_info(conn, user.id, now)
            cur = conn.execute(
                "INSERT INTO shifts(user_id, in_time, in_lat, in_lon, in_accuracy, in_distance_m, "
                "in_outside, in_photo, in_photo_id, sched_day, sched_value, late_min) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (user.id, now.isoformat(), flow["lat"], flow["lon"], flow["accuracy"],
                 flow["dist"], int(flow["outside"]), str(path), photo.file_id,
                 info["day"].isoformat(), info["value"], info["late_min"]),
            )
            shift_id = cur.lastrowid
            if info["value"] is None:
                rota_line = ""
            elif rota.is_working(info["value"]):
                rota_line = f"\n📅 Rota: {info['value']}"
                rota_line += (f" — 🟠 late {fmt_minutes(info['late_min'])}" if info["late_min"]
                              else " — 🟢 on time")
            else:
                rota_line = f"\n📅 Rota: {info['value'] or 'no shift'} — 🟣 not scheduled today"
        else:
            if not shift:
                context.user_data.pop("flow", None)
                await msg.reply_text("You are not checked in.", reply_markup=main_menu())
                return
            early = attendance.checkout_early_min(shift, now)
            conn.execute(
                "UPDATE shifts SET out_time=?, out_lat=?, out_lon=?, out_accuracy=?, "
                "out_distance_m=?, out_outside=?, out_photo=?, out_photo_id=?, early_min=? WHERE id=?",
                (now.isoformat(), flow["lat"], flow["lon"], flow["accuracy"], flow["dist"],
                 int(flow["outside"]), str(path), photo.file_id, early, shift["id"]),
            )
            shift_id = shift["id"]
            if shift["sched_value"] and rota.is_working(shift["sched_value"]):
                rota_line = f"\n📅 Rota: {shift['sched_value']}"
                rota_line += f" — 🟠 left {fmt_minutes(early)} early" if early else ""
    context.user_data.pop("flow", None)

    when = fmt(now.isoformat())
    worked = ""
    if kind == "out":
        worked = f"\n⏱ Worked: {fmt_duration(now - datetime.fromisoformat(shift['in_time']))}"
    where = ""
    if flow["dist"] is not None:
        where = f"\n📏 {flow['dist']:.0f} m from office" + (" ⚠️ OUTSIDE" if flow["outside"] else "")

    title = "✅ Checked IN" if kind == "in" else "🏁 Checked OUT"
    await msg.reply_text(f"{title} at {when}{worked}{rota_line}", reply_markup=main_menu())
    await notify_admins(
        context,
        f"{title}: {emp['full_name']}\n🕒 {when}{worked}{rota_line}{where}\n#shift{shift_id}",
        photo_id=photo.file_id, lat=flow["lat"], lon=flow["lon"],
    )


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


async def show_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    emp = await require_approved(update)
    if not emp:
        return
    with db() as conn:
        staff = rota.staff_for_telegram(conn, emp["user_id"])
        if not staff:
            await update.message.reply_text(
                "Your Telegram account is not linked to the rota yet. Please ask your manager.",
                reply_markup=main_menu())
            return
        today = datetime.now(TZ).date()
        lines = ["📅 <b>Your schedule</b>\n"]
        for i in range(14):
            d = today + timedelta(days=i)
            v = rota.scheduled_value(conn, staff["id"], d) or "—"
            mark = "👉 " if i == 0 else ""
            lines.append(f"{mark}<code>{d:%a %d %b}</code>  {html.escape(v)}")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=main_menu())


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
    elif text == BTN_SCHEDULE:
        await show_schedule(update, context)
    else:
        flow = context.user_data.get("flow")
        if flow and flow["step"] == "location":
            await update.message.reply_text(f"Please tap *{BTN_LOCATION}*.", parse_mode="Markdown",
                                            reply_markup=location_kb())
        elif flow and flow["step"] == "photo":
            await update.message.reply_text("Please send a selfie photo.", reply_markup=cancel_kb())
        else:
            await start(update, context)


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Images sent as files are refused; admins can upload the rota .xlsx here."""
    doc = update.message.document
    name = (doc.file_name or "").lower()
    if name.endswith(".xlsx"):
        if not is_admin(update):
            await update.message.reply_text("Only managers can upload the rota.")
            return
        if doc.file_size and doc.file_size > 5 * 1024 * 1024:
            await update.message.reply_text("File too big (max 5 MB).")
            return
        data = bytes(await (await doc.get_file()).download_as_bytearray())
        (UPLOAD_DIR / f"{datetime.now(TZ):%Y%m%d_%H%M%S}_{update.effective_user.id}.xlsx").write_bytes(data)
        try:
            with db() as conn:
                done = rota.import_workbook(conn, data)
        except ValueError as e:
            await update.message.reply_text(f"❌ Could not import the rota:\n{e}")
            return
        except Exception:
            log.exception("Rota import failed")
            await update.message.reply_text("❌ Could not import the rota (unexpected error, see the bot log).")
            return
        lines = ["✅ Rota imported:"]
        for month, n, warnings in done:
            lines.append(f"• {datetime.strptime(month, '%Y-%m'):%B %Y}: {n} people")
            lines += [f"   ⚠️ {w}" for w in warnings]
        await update.message.reply_text("\n".join(lines))
    elif doc.mime_type and doc.mime_type.startswith("image/"):
        await update.message.reply_text("Please send the selfie as a normal *photo*, not as a file.",
                                        parse_mode="Markdown")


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
        rows = conn.execute(
            "SELECT e.*, s.name AS rota_name FROM employees e "
            "LEFT JOIN staff s ON s.telegram_id = e.user_id ORDER BY e.status, e.full_name").fetchall()
    if not rows:
        await update.message.reply_text("No employees yet.")
        return
    icon = {"approved": "✅", "pending": "⏳", "blocked": "⛔"}
    lines = [f"{icon.get(r['status'], '?')} {html.escape(r['full_name'])} — <code>{r['user_id']}</code>"
             + ("" if r["rota_name"] else " <i>(not on rota)</i>") for r in rows]
    await reply_long(update, "👥 Employees\n\n" + "\n".join(lines))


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


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/today or /today 2026-12-15 : rota vs. actual for a day."""
    if not await admin_only(update):
        return
    try:
        day = date.fromisoformat(context.args[0]) if context.args else datetime.now(TZ).date()
    except ValueError:
        await update.message.reply_text("Usage: /today [YYYY-MM-DD]")
        return
    with db() as conn:
        rows = attendance.day_status(conn, day)
    if not rows:
        await update.message.reply_text(f"No rota and no check-ins for {day:%d %b %Y}.")
        return
    lines = [f"📅 {day:%A %d %b %Y}\n"]
    order = ["absent", "late", "due", "on_time", "extra", "upcoming", "off"]
    for st in order:
        group = [r for r in rows if r["status"] == st]
        if not group or st == "off":
            continue
        label, emoji = attendance.STATUS[st]
        lines.append(f"{emoji} <b>{label}</b> ({len(group)})")
        for r in group:
            s = r["shift"]
            detail = r["value"] or ""
            if s:
                detail += f" | in {fmt(s['in_time'], False)}"
                detail += f" out {fmt(s['out_time'], False)}" if s["out_time"] else " (still in)"
                if s["late_min"]:
                    detail += f" | late {fmt_minutes(s['late_min'])}"
                if s["early_min"]:
                    detail += f" | left {fmt_minutes(s['early_min'])} early"
                if s["in_outside"] or s["out_outside"]:
                    detail += " ⚠️"
            lines.append(f"  • {html.escape(r['name'])} — {html.escape(detail.strip(' |'))}")
        lines.append("")
    off = sum(1 for r in rows if r["status"] == "off")
    if off:
        lines.append(f"⚫ Off / not scheduled: {off}")
    await reply_long(update, "\n".join(lines))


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
    with db() as conn:
        data = attendance.build_report_csv(conn, start_day, end_day)
    await update.message.reply_document(
        document=io.BytesIO(data),
        filename=f"attendance_{start_day}_{end_day}.csv",
        caption=f"📊 Attendance {start_day} → {end_day}",
    )


async def cmd_rota(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/rota or /rota 2027-01 : download the month's rota as Excel (to edit and send back)."""
    if not await admin_only(update):
        return
    month = context.args[0] if context.args else f"{datetime.now(TZ):%Y-%m}"
    if not rota.valid_month(month):
        await update.message.reply_text("Usage: /rota [YYYY-MM]")
        return
    with db() as conn:
        data = rota.export_month(conn, month)
    await update.message.reply_document(
        document=io.BytesIO(data), filename=f"ROTA_{month}.xlsx",
        caption=f"📅 Rota {month}. Edit it in Excel and send the file back here to update it.")


async def cmd_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/photo <shift_id> -> resend the check-in and check-out selfies and locations."""
    if not await admin_only(update):
        return
    arg = context.args[0].removeprefix("#").removeprefix("shift") if context.args else ""
    if not arg.isdigit():
        await update.message.reply_text("Usage: /photo <shift_id>")
        return
    with db() as conn:
        r = conn.execute("SELECT s.*, e.full_name FROM shifts s JOIN employees e USING(user_id) "
                         "WHERE s.id=?", (int(arg),)).fetchone()
    if not r:
        await update.message.reply_text("Shift not found.")
        return
    for kind in ("in", "out"):
        if r[f"{kind}_time"]:
            await update.message.reply_photo(
                r[f"{kind}_photo_id"],
                caption=f"{r['full_name']} — check {kind} {fmt(r[f'{kind}_time'])}\n"
                        f"{attendance.maps_link(r[f'{kind}_lat'], r[f'{kind}_lon'])}")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = ("Employees: use the buttons ✅ Check In / 🏁 Check Out / 📋 My Status / 📅 My Schedule.\n"
            "Each check needs your live location and a selfie.")
    if is_admin(update):
        text += ("\n\nAdmin commands:\n"
                 "/today [date] — rota vs. who came in\n"
                 "/report [from] [to] — CSV export (default: this month)\n"
                 "/rota [YYYY-MM] — download the month's rota as Excel\n"
                 "Send a rota .xlsx file here to upload it\n"
                 "/photo <shift_id> — show selfies of a shift\n"
                 "/employees — list staff and IDs\n"
                 "/approve <id> · /block <id>\n"
                 "/myid — show your Telegram ID\n"
                 f"\nDashboard: http://<spark-ip>:{DASHBOARD_PORT}")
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
    app.add_handler(CommandHandler("rota", cmd_rota))
    app.add_handler(CommandHandler("photo", cmd_photo))
    app.add_handler(CommandHandler("employees", cmd_employees))
    app.add_handler(CommandHandler("approve", cmd_approve))
    app.add_handler(CommandHandler("block", cmd_block))
    app.add_handler(CallbackQueryHandler(on_admin_button, pattern=r"^(approve|block):\d+$"))
    app.add_handler(MessageHandler(private & filters.LOCATION & filters.UpdateType.MESSAGE, on_location))
    app.add_handler(MessageHandler(private & filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(private & filters.Document.ALL, on_document))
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
