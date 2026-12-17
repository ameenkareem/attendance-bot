"""Settings shared by the bot and the dashboard (read from .env)."""
import os
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _float(name):
    v = os.getenv(name, "").strip()
    return float(v) if v else None


BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Dubai"))

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
if not DATA_DIR.is_absolute():
    DATA_DIR = BASE_DIR / DATA_DIR
PHOTO_DIR = DATA_DIR / "photos"
UPLOAD_DIR = DATA_DIR / "rota_uploads"
DB_PATH = DATA_DIR / "attendance.db"

OFFICE_LAT = _float("OFFICE_LAT")
OFFICE_LON = _float("OFFICE_LON")
OFFICE_RADIUS_M = _float("OFFICE_RADIUS_M") or 200.0
GEOFENCE_STRICT = os.getenv("GEOFENCE_STRICT", "false").lower() in ("1", "true", "yes")
STEP_TIMEOUT = timedelta(minutes=int(os.getenv("STEP_TIMEOUT_MIN", "5")))

# Minutes after the rota start time before a check-in counts as late
# (and before the end time for a check-out to count as leaving early).
LATE_GRACE_MIN = int(os.getenv("LATE_GRACE_MIN", "10"))

DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
DASHBOARD_HOST = os.getenv("DASHBOARD_HOST", "0.0.0.0")
DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8090"))
