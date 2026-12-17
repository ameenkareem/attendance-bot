"""
Monthly rota (shift schedule).

The Excel layout matches the "Runners Attendance ROTA" sheet:

    row 1:  Date (merged A:D) | 2026-12-01 | 2026-12-02 | ...
    row 2:  ID | Name | Designation | Location | Tuesday | Wednesday | ...
    row 3+: 1  | Employee Name | Runner | Site A | 09:00 - 17:00 | Off | - | ...

A cell is a shift ("09:00 - 17:00"; overnight like "22:00 - 06:00" is fine),
"Off", "-" (not on the team yet / no shift), blank, or any short label
such as "Leave", "Sick" or "Training", which counts as a non-working day.
"""
import calendar
import io
import re
from collections import Counter
from datetime import date, datetime, time, timedelta

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from config import TZ

SHIFT_RE = re.compile(
    r"^\s*(\d{1,2})[:.](\d{2})\s*(?:-|–|—|to)\s*(\d{1,2})[:.](\d{2})\s*$", re.IGNORECASE)
SHORT_RE = re.compile(r"^\s*(\d{1,2})\s*(?:-|–|—|to)\s*(\d{1,2})\s*$", re.IGNORECASE)  # "9-17"
OFF_WORDS = {"off", "day off", "weekly off", "w/o", "wo", "rest"}
DASH_WORDS = {"-", "–", "—"}
DEFAULT_PRESETS = ["09:00 - 17:00", "07:00 - 15:00", "Off", "Leave", "Sick", "-"]
MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})


# --------------------------------------------------------------------------- #
# Cell values
# --------------------------------------------------------------------------- #
def normalize_value(v) -> str:
    """Turn whatever is typed in a cell into a standard value."""
    if v is None:
        return ""
    if isinstance(v, (datetime, time)):  # a lone time typed in a cell
        return v.strftime("%H:%M")
    s = re.sub(r"\s+", " ", str(v)).strip()
    if not s:
        return ""
    m = SHIFT_RE.match(s)
    if m:
        h1, m1, h2, m2 = map(int, m.groups())
        if h1 <= 24 and h2 <= 24 and m1 < 60 and m2 < 60:
            return f"{h1 % 24:02d}:{m1:02d} - {h2 % 24:02d}:{m2:02d}"
    m = SHORT_RE.match(s)
    if m and int(m.group(1)) <= 24 and int(m.group(2)) <= 24:
        return f"{int(m.group(1)) % 24:02d}:00 - {int(m.group(2)) % 24:02d}:00"
    if s in DASH_WORDS:
        return "-"
    if s.lower() in OFF_WORDS:
        return "Off"
    return s[:30]


def parse_shift(value):
    """'09:00 - 17:00' -> (time(9), time(17)); anything else -> None."""
    m = SHIFT_RE.match(value or "")
    if not m:
        return None
    h1, m1, h2, m2 = map(int, m.groups())
    return time(h1 % 24, m1), time(h2 % 24, m2)


def shift_window(day: date, value):
    """Start and end of a rota shift as timezone-aware datetimes (or None)."""
    st = parse_shift(value)
    if not st:
        return None
    start = datetime.combine(day, st[0], TZ)
    end = datetime.combine(day, st[1], TZ)
    if end <= start:  # overnight shift
        end += timedelta(days=1)
    return start, end


def is_working(value):
    return parse_shift(value) is not None


def name_key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "")).strip().lower()


def month_days(month: str):
    y, m = map(int, month.split("-"))
    return [date(y, m, d) for d in range(1, calendar.monthrange(y, m)[1] + 1)]


def valid_month(month: str) -> bool:
    try:
        y, m = map(int, month.split("-"))
        return 2000 <= y <= 2100 and 1 <= m <= 12 and len(month) == 7
    except (ValueError, AttributeError):
        return False


def shift_month(month: str, delta: int) -> str:
    y, m = map(int, month.split("-"))
    i = y * 12 + (m - 1) + delta
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def get_or_create_staff(conn, name: str) -> int:
    key = name_key(name)
    row = conn.execute("SELECT id FROM staff WHERE name_key=?", (key,)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO staff(name, name_key, created_at) VALUES (?,?,?)",
        (re.sub(r"\s+", " ", name).strip(), key, datetime.now(TZ).isoformat()))
    # Auto-link to a Telegram account registered with exactly the same name
    tg = conn.execute(
        "SELECT user_id FROM employees WHERE lower(trim(full_name))=? AND user_id NOT IN "
        "(SELECT telegram_id FROM staff WHERE telegram_id IS NOT NULL)", (key,)).fetchone()
    if tg:
        conn.execute("UPDATE staff SET telegram_id=? WHERE id=?", (tg["user_id"], cur.lastrowid))
    return cur.lastrowid


def load_month(conn, month: str):
    """Rows of a month's sheet, each with a {day: value} dict of cells."""
    days = month_days(month)
    rows = conn.execute(
        "SELECT r.*, s.name, s.telegram_id FROM rota_rows r JOIN staff s ON s.id = r.staff_id "
        "WHERE r.month=? ORDER BY r.position", (month,)).fetchall()
    cells = {}
    for c in conn.execute("SELECT * FROM rota_cells WHERE day BETWEEN ? AND ?",
                          (days[0].isoformat(), days[-1].isoformat())):
        cells.setdefault(c["staff_id"], {})[c["day"]] = c["value"]
    return [{
        "staff_id": r["staff_id"], "code": r["code"] or "", "name": r["name"],
        "designation": r["designation"] or "", "location": r["location"] or "",
        "telegram_id": r["telegram_id"], "cells": cells.get(r["staff_id"], {}),
    } for r in rows]


def save_month(conn, month: str, rows: list) -> list:
    """Replace a whole month with `rows` (list of dicts like load_month gives).
    Returns a list of warning strings. Raises ValueError on bad input."""
    if not valid_month(month):
        raise ValueError(f"Bad month: {month}")
    day_set = {d.isoformat() for d in month_days(month)}
    seen, clean = set(), []
    for i, r in enumerate(rows):
        name = re.sub(r"\s+", " ", str(r.get("name") or "")).strip()
        if not name:
            if any(normalize_value(v) for v in (r.get("cells") or {}).values()):
                raise ValueError(f"Row {i + 1} has shifts but no name.")
            continue
        if name_key(name) in seen:
            raise ValueError(f"'{name}' appears twice in the month.")
        seen.add(name_key(name))
        clean.append((name, r))

    warnings = []
    days = sorted(day_set)
    for pos, (name, r) in enumerate(clean, start=1):
        sid = r.get("staff_id")
        if sid:  # existing person: allow renaming
            other = conn.execute("SELECT id FROM staff WHERE name_key=? AND id<>?",
                                 (name_key(name), sid)).fetchone()
            if other:
                raise ValueError(f"Another person is already called '{name}'.")
            conn.execute("UPDATE staff SET name=?, name_key=? WHERE id=?",
                         (name, name_key(name), sid))
        else:
            sid = get_or_create_staff(conn, name)
        r["_sid"] = sid
    # Replace the whole month
    conn.execute("DELETE FROM rota_rows WHERE month=?", (month,))
    conn.execute("DELETE FROM rota_cells WHERE day BETWEEN ? AND ?", (days[0], days[-1]))
    for pos, (name, r) in enumerate(clean, start=1):
        sid = r["_sid"]
        conn.execute(
            "INSERT INTO rota_rows(month, staff_id, position, code, designation, location) "
            "VALUES (?,?,?,?,?,?)",
            (month, sid, pos, str(r.get("code") or pos).strip()[:20],
             str(r.get("designation") or "").strip()[:60], str(r.get("location") or "").strip()[:80]))
        for day, value in (r.get("cells") or {}).items():
            v = normalize_value(value)
            if v and day in day_set:
                conn.execute("INSERT INTO rota_cells(staff_id, day, value) VALUES (?,?,?)",
                             (sid, day, v))
    unlinked = [n for n, r in clean if not conn.execute(
        "SELECT telegram_id FROM staff WHERE id=?", (r["_sid"],)).fetchone()["telegram_id"]]
    if unlinked:
        warnings.append(f"{len(unlinked)} people are not linked to a Telegram account yet "
                        f"(Staff page): " + ", ".join(unlinked[:8]) + ("…" if len(unlinked) > 8 else ""))
    return warnings


def scheduled_value(conn, staff_id: int, day: date) -> str:
    row = conn.execute("SELECT value FROM rota_cells WHERE staff_id=? AND day=?",
                       (staff_id, day.isoformat())).fetchone()
    return row["value"] if row else ""


def staff_for_telegram(conn, telegram_id: int):
    return conn.execute("SELECT * FROM staff WHERE telegram_id=?", (telegram_id,)).fetchone()


def find_rota_shift(conn, staff_id: int, now: datetime):
    """Which rota day does a check-in at `now` belong to?
    Returns (day, value, window). Handles overnight shifts from yesterday."""
    today = now.astimezone(TZ).date()
    for day in (today, today - timedelta(days=1)):
        value = scheduled_value(conn, staff_id, day)
        win = shift_window(day, value)
        if win and win[0] - timedelta(hours=4) <= now <= win[1]:
            return day, value, win
    value = scheduled_value(conn, staff_id, today)
    return today, value, shift_window(today, value)


# --------------------------------------------------------------------------- #
# Excel import
# --------------------------------------------------------------------------- #
def _month_from_title(title: str):
    """'December26', 'Dec 2026', 'January-27' -> (year, month) or None."""
    m = re.match(r"^\s*([A-Za-z]+)[\s\-_']*(\d{2}|\d{4})\s*$", title or "")
    if not m or m.group(1).lower() not in MONTHS:
        return None
    y = int(m.group(2))
    return (2000 + y if y < 100 else y), MONTHS[m.group(1).lower()]


def _to_date(v, hint):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if 1 <= v <= 31 and hint and float(v).is_integer():
            try:
                return date(hint[0], hint[1], int(v))
            except ValueError:
                return None
        if 30000 < v < 80000:  # Excel serial date
            return date(1899, 12, 30) + timedelta(days=int(v))
        return None
    if isinstance(v, str):
        s = v.strip()
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y",
                    "%d %B %Y", "%m-%d-%y"):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                pass
        if hint:
            for fmt in ("%d-%b", "%d %b", "%d-%B", "%d %B"):
                try:
                    d = datetime.strptime(s, fmt)
                    return date(hint[0], d.month, d.day)
                except ValueError:
                    pass
    return None


def parse_sheet(ws):
    """Read one sheet. Returns (month, rows, warnings) or None if it is not a rota."""
    data = [list(r) for r in ws.iter_rows(values_only=True)]
    hint = _month_from_title(ws.title)
    hdr = None
    for i, r in enumerate(data[:20]):
        if "name" in [str(c).strip().lower() if c is not None else "" for c in r]:
            hdr = i
            break
    if hdr is None:
        return None
    labels = [str(c).strip().lower() if c is not None else "" for c in data[hdr]]
    col = {k: labels.index(k) for k in ("id", "name", "designation", "location") if k in labels}

    day_cols = {}
    for j in [*range(hdr - 1, -1, -1), hdr]:  # the date row is above the header
        cand = {ci: d for ci, c in enumerate(data[j]) if (d := _to_date(c, hint))}
        if len(cand) >= 7:
            day_cols = cand
            break
    if not day_cols:
        return None

    month = Counter(f"{d:%Y-%m}" for d in day_cols.values()).most_common(1)[0][0]
    warnings = []
    other = [d for d in day_cols.values() if f"{d:%Y-%m}" != month]
    if other:
        warnings.append(f"Sheet '{ws.title}': {len(other)} date columns outside {month} were skipped.")
    day_cols = {ci: d for ci, d in day_cols.items() if f"{d:%Y-%m}" == month}

    def cell(r, key):
        ci = col.get(key)
        return r[ci] if ci is not None and ci < len(r) else None

    rows, odd = [], Counter()
    for r in data[hdr + 1:]:
        name = cell(r, "name")
        if name is None or not str(name).strip():
            continue
        cells = {}
        for ci, d in day_cols.items():
            v = normalize_value(r[ci] if ci < len(r) else None)
            if v:
                cells[d.isoformat()] = v
                if not is_working(v) and v not in ("Off", "-"):
                    odd[v] += 1
        code = cell(r, "id")
        rows.append({
            "staff_id": None, "name": str(name).strip(),
            "code": str(int(code)) if isinstance(code, float) and code.is_integer() else str(code or ""),
            "designation": str(cell(r, "designation") or "").strip(),
            "location": str(cell(r, "location") or "").strip(),
            "cells": cells,
        })
    if odd:
        warnings.append("These labels were saved as non-working days: " +
                        ", ".join(f"'{k}' ×{n}" for k, n in odd.most_common(8)))
    return month, rows, warnings


def read_workbook(data: bytes):
    """Parse every rota sheet in an .xlsx file -> list of (month, rows, warnings)."""
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    except Exception:
        raise ValueError("This is not a valid Excel (.xlsx) file. In Excel use File → Save As → "
                         "Excel Workbook (.xlsx).")
    found = []
    for ws in wb.worksheets:
        parsed = parse_sheet(ws)
        if parsed and parsed[1]:
            found.append(parsed)
    return found


def import_workbook(conn, data: bytes):
    """Import an .xlsx. Each month found replaces that month in the database.
    Returns a list of (month, number_of_people, warnings)."""
    sheets = read_workbook(data)
    if not sheets:
        raise ValueError("No rota found. The sheet needs a 'Name' column header with a row of "
                         "dates above it, like the ROTA template.")
    done = []
    months = Counter(m for m, _, _ in sheets)
    if any(n > 1 for n in months.values()):
        raise ValueError("Two sheets are for the same month: "
                         + ", ".join(m for m, n in months.items() if n > 1))
    for month, rows, warnings in sheets:
        warnings = warnings + save_month(conn, month, rows)
        done.append((month, len(rows), warnings))
    return done


# --------------------------------------------------------------------------- #
# Excel export (same layout as the template)
# --------------------------------------------------------------------------- #
def export_month(conn, month: str) -> bytes:
    rows = load_month(conn, month)
    if not rows:  # start from last month's people, with empty days
        rows = [dict(r, cells={}) for r in load_month(conn, shift_month(month, -1))]
    days = month_days(month)
    used = Counter(v for r in rows for v in r["cells"].values() if is_working(v))
    presets = list(dict.fromkeys([v for v, _ in used.most_common(6)] + DEFAULT_PRESETS))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"{calendar.month_name[days[0].month]}{days[0]:%y}"
    font, bold = Font(name="Aptos Narrow", size=12), Font(name="Aptos Narrow", size=12, bold=True)
    center = Alignment(horizontal="center", vertical="center")
    thin = Side(style="thin", color="D0D5DD")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_fill = PatternFill("solid", fgColor="E8EEF7")
    weekend_fill = PatternFill("solid", fgColor="F5F5F5")

    ws.merge_cells("A1:D1")
    ws["A1"] = "Date"
    ws.append([])  # row 2 written below
    for i, d in enumerate(days):
        c1 = ws.cell(row=1, column=5 + i, value=datetime(d.year, d.month, d.day))
        c1.number_format = "dd-mmm"
        ws.cell(row=2, column=5 + i, value=d.strftime("%A"))
    for i, h in enumerate(["ID", "Name", "Designation", "Location"]):
        ws.cell(row=2, column=1 + i, value=h)
    for r_i, r in enumerate(rows, start=3):
        ws.cell(row=r_i, column=1, value=int(r["code"]) if str(r["code"]).isdigit() else r["code"])
        ws.cell(row=r_i, column=2, value=r["name"])
        ws.cell(row=r_i, column=3, value=r["designation"])
        ws.cell(row=r_i, column=4, value=r["location"])
        for i, d in enumerate(days):
            ws.cell(row=r_i, column=5 + i, value=r["cells"].get(d.isoformat(), ""))

    last_row = max(2, len(rows) + 2) + 20  # leave 20 empty rows to add people
    last_col = 4 + len(days)
    for row in ws.iter_rows(min_row=1, max_row=last_row, max_col=last_col):
        for c in row:
            c.font = bold if c.row <= 2 else font
            c.alignment = center
            c.border = border
            if c.row <= 2:
                c.fill = head_fill
            elif c.column > 4 and days[c.column - 5].weekday() >= 5:
                c.fill = weekend_fill
    ws.column_dimensions["A"].width = 5
    ws.column_dimensions["B"].width = 26
    ws.column_dimensions["C"].width = 13
    ws.column_dimensions["D"].width = 22
    for i in range(len(days)):
        ws.column_dimensions[get_column_letter(5 + i)].width = 14
    ws.freeze_panes = "E3"

    # Drop-down with common values; typing anything else is still allowed
    dv = DataValidation(type="list", formula1='"' + ",".join(presets) + '"',
                        allow_blank=True, showErrorMessage=False)
    ws.add_data_validation(dv)
    dv.add(f"E3:{get_column_letter(last_col)}{last_row}")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
