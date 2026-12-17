"""Rota vs. actual check-ins: daily status and CSV reports (used by bot and dashboard)."""
import csv
import io
from datetime import date, datetime, timedelta, timezone

from config import LATE_GRACE_MIN, TZ
from rota import find_rota_shift, is_working, load_month, shift_window, staff_for_telegram

GRACE = timedelta(minutes=LATE_GRACE_MIN)

# status -> (label, emoji)
STATUS = {
    "on_time":   ("On time", "🟢"),
    "late":      ("Late", "🟠"),
    "absent":    ("Absent", "🔴"),
    "due":       ("Due now", "⏳"),
    "upcoming":  ("Later today", "⚪"),
    "off":       ("Off", "⚫"),
    "extra":     ("Worked, not on rota", "🟣"),
}


def local(ts_iso):
    return datetime.fromisoformat(ts_iso).astimezone(TZ)


def maps_link(lat, lon):
    return f"https://maps.google.com/?q={lat:.6f},{lon:.6f}" if lat is not None else ""


def checkin_rota_info(conn, telegram_id: int, now: datetime):
    """At check-in: which rota day/shift is this and how late is it?"""
    staff = staff_for_telegram(conn, telegram_id)
    if not staff:
        return {"day": now.astimezone(TZ).date(), "value": None, "late_min": None}
    day, value, win = find_rota_shift(conn, staff["id"], now)
    late = None
    if win and now > win[0] + GRACE:
        late = int((now - win[0]).total_seconds() // 60)
    return {"day": day, "value": value, "late_min": late}


def checkout_early_min(shift_row, now: datetime):
    """At check-out: minutes left before the rota end time (None if not early)."""
    if not shift_row["sched_day"] or not shift_row["sched_value"]:
        return None
    win = shift_window(date.fromisoformat(shift_row["sched_day"]), shift_row["sched_value"])
    if win and now < win[1] - GRACE:
        return int((win[1] - now).total_seconds() // 60)
    return None


def _shifts_for_day(conn, day: date):
    lo = datetime.combine(day - timedelta(days=1), datetime.min.time(), TZ).astimezone(timezone.utc)
    hi = datetime.combine(day + timedelta(days=2), datetime.min.time(), TZ).astimezone(timezone.utc)
    rows = conn.execute(
        "SELECT s.*, e.full_name FROM shifts s JOIN employees e USING(user_id) "
        "WHERE s.in_time >= ? AND s.in_time < ? ORDER BY s.in_time",
        (lo.isoformat(), hi.isoformat())).fetchall()
    out = {}
    for r in rows:
        rd = r["sched_day"] or local(r["in_time"]).date().isoformat()
        if rd == day.isoformat():
            out.setdefault(r["user_id"], r)  # first shift of the day
    return out


def day_status(conn, day: date, now: datetime | None = None):
    """Everyone on the rota for `day` (plus anyone who checked in without being on it)."""
    now = now or datetime.now(timezone.utc)
    shifts = _shifts_for_day(conn, day)
    result = []
    for r in load_month(conn, f"{day:%Y-%m}"):
        value = r["cells"].get(day.isoformat(), "")
        s = shifts.pop(r["telegram_id"], None) if r["telegram_id"] else None
        win = shift_window(day, value)
        if s:
            status = "extra" if not win else ("late" if s["late_min"] else "on_time")
        elif win:
            if now < win[0]:
                status = "upcoming"
            elif now <= win[0] + GRACE:
                status = "due"
            else:
                status = "absent"
        else:
            status = "off"
        result.append({"name": r["name"], "designation": r["designation"],
                       "location": r["location"], "value": value, "shift": s,
                       "status": status, "linked": bool(r["telegram_id"]),
                       "working": win is not None})
    for s in shifts.values():  # checked in but not on this month's rota
        result.append({"name": s["full_name"], "designation": "", "location": "", "value": "",
                       "shift": s, "status": "extra", "linked": False, "working": False})
    return result


def summary_counts(rows):
    c = {}
    for r in rows:
        c[r["status"]] = c.get(r["status"], 0) + 1
    scheduled = sum(1 for r in rows if is_working(r["value"]))
    return c, scheduled


def fetch_shifts(conn, start_day: date, end_day: date):
    lo = datetime.combine(start_day, datetime.min.time(), TZ).astimezone(timezone.utc)
    hi = datetime.combine(end_day + timedelta(days=1), datetime.min.time(), TZ).astimezone(timezone.utc)
    return conn.execute(
        "SELECT s.*, e.full_name FROM shifts s JOIN employees e USING(user_id) "
        "WHERE s.in_time >= ? AND s.in_time < ? ORDER BY s.in_time",
        (lo.isoformat(), hi.isoformat())).fetchall()


def build_report_csv(conn, start_day: date, end_day: date) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Shift ID", "Employee", "Telegram ID", "Date", "Rota Shift", "Check In", "Check Out",
                "Hours", "Late (min)", "Left Early (min)",
                "In Location", "In Distance (m)", "In Outside Office",
                "Out Location", "Out Distance (m)", "Out Outside Office",
                "In Photo", "Out Photo"])

    def dist(v):
        return f"{v:.0f}" if v is not None else ""

    for r in fetch_shifts(conn, start_day, end_day):
        hours = ""
        if r["out_time"]:
            secs = (datetime.fromisoformat(r["out_time"]) - datetime.fromisoformat(r["in_time"])).total_seconds()
            hours = f"{secs / 3600:.2f}"
        w.writerow([
            r["id"], r["full_name"], r["user_id"],
            r["sched_day"] or local(r["in_time"]).strftime("%Y-%m-%d"),
            r["sched_value"] or "",
            local(r["in_time"]).strftime("%Y-%m-%d %H:%M"),
            local(r["out_time"]).strftime("%Y-%m-%d %H:%M") if r["out_time"] else "",
            hours, r["late_min"] or "", r["early_min"] or "",
            maps_link(r["in_lat"], r["in_lon"]), dist(r["in_distance_m"]),
            "YES" if r["in_outside"] else "",
            maps_link(r["out_lat"], r["out_lon"]), dist(r["out_distance_m"]),
            "YES" if r["out_outside"] else "",
            r["in_photo"] or "", r["out_photo"] or "",
        ])
    return buf.getvalue().encode("utf-8-sig")  # BOM so Excel shows Arabic names correctly
