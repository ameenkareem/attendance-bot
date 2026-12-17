"""
Manager dashboard (web): daily attendance, monthly rota editor, Excel upload/download,
linking Telegram accounts to rota names.

Run:  .venv/bin/python dashboard.py     then open http://<spark-ip>:8090
"""
import hmac
import io
import logging
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from flask import (Flask, abort, flash, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

import attendance
import rota
from config import (BASE_DIR, DASHBOARD_HOST, DASHBOARD_PASSWORD, DASHBOARD_PORT, DATA_DIR, LATE_GRACE_MIN,
                    PHOTO_DIR, TZ, UPLOAD_DIR)
from db import connect, init_db

log = logging.getLogger("dashboard")
app = Flask(__name__)
app.config.update(
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",   # blocks cross-site form posts
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)


def _secret_key():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    f = DATA_DIR / ".dashboard_secret"
    if not f.exists():
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text().strip()


def today():
    return datetime.now(TZ).date()


def login_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        if not session.get("ok"):
            if request.method == "POST" and request.is_json:
                return jsonify(error="Your login expired. Reload the page and log in again."), 401
            return redirect(url_for("login", next=request.full_path))
        return view(*a, **kw)
    return wrapper


@app.template_filter("hm")
def _hm(ts_iso):
    return attendance.local(ts_iso).strftime("%H:%M") if ts_iso else ""


@app.template_filter("dur")
def _dur(shift):
    if not shift or not shift["out_time"]:
        return ""
    mins = int((datetime.fromisoformat(shift["out_time"]) -
                datetime.fromisoformat(shift["in_time"])).total_seconds() // 60)
    return f"{mins // 60}h {mins % 60:02d}m"


@app.context_processor
def _globals():
    return {"STATUS": attendance.STATUS, "maps_link": attendance.maps_link}


# --------------------------------------------------------------------------- #
# Login
# --------------------------------------------------------------------------- #
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", "").encode(), DASHBOARD_PASSWORD.encode()):
            session.clear()
            session["ok"] = True
            session.permanent = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("day"))
        time.sleep(1.5)  # slow down guessing
        flash("Wrong password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def home():
    return redirect(url_for("day"))


# --------------------------------------------------------------------------- #
# Daily attendance
# --------------------------------------------------------------------------- #
@app.route("/day")
@login_required
def day():
    try:
        d = date.fromisoformat(request.args.get("date", "")) if request.args.get("date") else today()
    except ValueError:
        d = today()
    with connect() as conn:
        rows = attendance.day_status(conn, d)
    order = {"absent": 0, "late": 1, "due": 2, "on_time": 3, "extra": 4, "upcoming": 5, "off": 6}
    rows.sort(key=lambda r: (order[r["status"]], r["name"].lower()))
    counts, scheduled = attendance.summary_counts(rows)
    return render_template("day.html", d=d, rows=rows, counts=counts, scheduled=scheduled,
                           prev=d - timedelta(days=1), next=d + timedelta(days=1),
                           is_today=(d == today()), grace=LATE_GRACE_MIN, tz=str(TZ))


@app.route("/photo/<int:shift_id>/<kind>")
@login_required
def photo(shift_id, kind):
    if kind not in ("in", "out"):
        abort(404)
    with connect() as conn:
        r = conn.execute(f"SELECT {kind}_photo AS p FROM shifts WHERE id=?", (shift_id,)).fetchone()
    if not r or not r["p"]:
        abort(404)
    path = Path(r["p"])
    path = (path if path.is_absolute() else BASE_DIR / path).resolve()
    if PHOTO_DIR.resolve() not in path.parents or not path.exists():
        abort(404)
    return send_file(path, mimetype="image/jpeg", max_age=86400)


@app.route("/report.csv")
@login_required
def report_csv():
    try:
        start = date.fromisoformat(request.args["from"])
        end = date.fromisoformat(request.args["to"])
    except (KeyError, ValueError):
        end = today()
        start = end.replace(day=1)
    with connect() as conn:
        data = attendance.build_report_csv(conn, start, end)
    return send_file(io.BytesIO(data), mimetype="text/csv", as_attachment=True,
                     download_name=f"attendance_{start}_{end}.csv")


# --------------------------------------------------------------------------- #
# Rota
# --------------------------------------------------------------------------- #
def _month_arg():
    m = request.args.get("month") or f"{today():%Y-%m}"
    return m if rota.valid_month(m) else f"{today():%Y-%m}"


@app.route("/rota")
@login_required
def rota_page():
    month = _month_arg()
    with connect() as conn:
        rows = rota.load_month(conn, month)
        prev_rows = [] if rows else [
            dict(r, cells={}) for r in rota.load_month(conn, rota.shift_month(month, -1))]
        used = {}
        for r in rows:
            for v in r["cells"].values():
                if rota.is_working(v):
                    used[v] = used.get(v, 0) + 1
    presets = list(dict.fromkeys(
        [v for v, _ in sorted(used.items(), key=lambda kv: -kv[1])[:6]] + rota.DEFAULT_PRESETS))
    days = [{"iso": d.isoformat(), "num": d.day, "dow": d.strftime("%a"),
             "weekend": d.weekday() >= 5, "today": d == today()} for d in rota.month_days(month)]
    label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    return render_template("rota.html", month=month, label=label,
                           prev=rota.shift_month(month, -1), next=rota.shift_month(month, 1),
                           data={"month": month, "rows": rows, "prevRows": prev_rows,
                                 "days": days, "presets": presets,
                                 "prevLabel": datetime.strptime(rota.shift_month(month, -1), "%Y-%m")
                                 .strftime("%B %Y")})


@app.route("/rota/save", methods=["POST"])
@login_required
def rota_save():
    body = request.get_json(silent=True) or {}
    month = body.get("month", "")
    rows = body.get("rows")
    if not rota.valid_month(month) or not isinstance(rows, list):
        return jsonify(error="Bad request"), 400
    try:
        with connect() as conn:
            warnings = rota.save_month(conn, month, rows)
            fresh = rota.load_month(conn, month)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True, warnings=warnings, rows=fresh)


@app.route("/rota/upload", methods=["POST"])
@login_required
def rota_upload():
    f = request.files.get("file")
    back = request.form.get("month") or f"{today():%Y-%m}"
    if not f or not f.filename.lower().endswith(".xlsx"):
        flash("Choose an Excel file (.xlsx).", "error")
        return redirect(url_for("rota_page", month=back))
    data = f.read()
    (UPLOAD_DIR / f"{datetime.now(TZ):%Y%m%d_%H%M%S}_dashboard.xlsx").write_bytes(data)
    try:
        with connect() as conn:
            done = rota.import_workbook(conn, data)
    except ValueError as e:
        flash(f"Could not import the file: {e}", "error")
        return redirect(url_for("rota_page", month=back))
    except Exception:
        log.exception("Rota upload failed")
        flash("Could not import the file (unexpected error, see the dashboard log).", "error")
        return redirect(url_for("rota_page", month=back))
    for month, n, warnings in done:
        flash(f"Imported {datetime.strptime(month, '%Y-%m'):%B %Y}: {n} people.", "ok")
        for w in warnings:
            flash(w, "warn")
    return redirect(url_for("rota_page", month=done[0][0]))


@app.route("/rota/export")
@login_required
def rota_export():
    month = _month_arg()
    with connect() as conn:
        data = rota.export_month(conn, month)
    return send_file(io.BytesIO(data), as_attachment=True, download_name=f"ROTA_{month}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# --------------------------------------------------------------------------- #
# Staff & Telegram accounts
# --------------------------------------------------------------------------- #
@app.route("/staff")
@login_required
def staff():
    with connect() as conn:
        people = conn.execute(
            "SELECT s.*, e.full_name AS tg_name, e.username, e.status AS tg_status, "
            "(SELECT max(month) FROM rota_rows r WHERE r.staff_id = s.id) AS last_month "
            "FROM staff s LEFT JOIN employees e ON e.user_id = s.telegram_id "
            "ORDER BY last_month DESC, s.name COLLATE NOCASE").fetchall()
        accounts = conn.execute(
            "SELECT e.*, s.id AS staff_id, s.name AS staff_name FROM employees e "
            "LEFT JOIN staff s ON s.telegram_id = e.user_id "
            "ORDER BY CASE e.status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, "
            "e.full_name COLLATE NOCASE").fetchall()
    return render_template("staff.html", people=people, accounts=accounts)


@app.route("/staff/link", methods=["POST"])
@login_required
def staff_link():
    sid = request.form.get("staff_id", type=int)
    tg = request.form.get("telegram_id", type=int)
    with connect() as conn:
        if tg:
            conn.execute("UPDATE staff SET telegram_id=NULL WHERE telegram_id=?", (tg,))
        conn.execute("UPDATE staff SET telegram_id=? WHERE id=?", (tg, sid))
    flash("Link saved.", "ok")
    return redirect(url_for("staff"))


@app.route("/accounts/status", methods=["POST"])
@login_required
def account_status():
    uid = request.form.get("user_id", type=int)
    status = request.form.get("status")
    if status not in ("approved", "blocked", "pending"):
        abort(400)
    with connect() as conn:
        conn.execute("UPDATE employees SET status=? WHERE user_id=?", (status, uid))
    flash(f"Account {status}. (The employee is not messaged; tell them they can check in.)"
          if status == "approved" else f"Account {status}.", "ok")
    return redirect(url_for("staff"))


@app.route("/staff/delete", methods=["POST"])
@login_required
def staff_delete():
    sid = request.form.get("staff_id", type=int)
    with connect() as conn:
        used = conn.execute("SELECT count(*) AS n FROM rota_rows WHERE staff_id=?", (sid,)).fetchone()["n"]
        if used:
            flash("This person is still on a monthly rota. Remove them from those months first.", "error")
        else:
            conn.execute("DELETE FROM staff WHERE id=?", (sid,))
            flash("Removed.", "ok")
    return redirect(url_for("staff"))


# --------------------------------------------------------------------------- #
def main():
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    if len(DASHBOARD_PASSWORD) < 8:
        raise SystemExit("Set DASHBOARD_PASSWORD (at least 8 characters) in .env first.")
    init_db()
    app.secret_key = _secret_key()
    from waitress import serve
    log.info("Dashboard on http://%s:%s", DASHBOARD_HOST, DASHBOARD_PORT)
    serve(app, host=DASHBOARD_HOST, port=DASHBOARD_PORT, threads=4)


if __name__ == "__main__":
    main()
