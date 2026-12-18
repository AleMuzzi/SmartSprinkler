import json
import sqlite3
from pathlib import Path

from .local_time import now as now_local

DB_DIR = Path(__file__).resolve().parent.parent.parent / "data"
DB_PATH = DB_DIR / "sprinkler.db"


def get_connection() -> sqlite3.Connection:
    DB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sensor_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                plant_type TEXT NOT NULL,
                soil_moisture TEXT NOT NULL,
                air_temperature TEXT NOT NULL,
                air_humidity TEXT NOT NULL,
                cloud_cover TEXT NOT NULL,
                rain_forecast TEXT NOT NULL,
                need_water TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sensor_history_timestamp
            ON sensor_history(timestamp)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS service_config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS plant_telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                plant_type TEXT NOT NULL,
                soil_moisture_pct REAL,
                air_temperature_c REAL,
                air_humidity_pct REAL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_plant_telemetry_timestamp
            ON plant_telemetry(timestamp)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL,
                doses TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                opened_at TEXT,
                read_at TEXT
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_notifications_created_at
            ON notifications(created_at)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS light_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                mode TEXT NOT NULL,
                profile TEXT,
                current_percent REAL,
                target_percent REAL,
                relay INTEGER,
                state TEXT,
                temperature_c REAL,
                reason TEXT
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_light_history_timestamp
            ON light_history(timestamp)
        """)
        conn.commit()


def get_service_config(key: str, default: str | None = None) -> str | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT value FROM service_config WHERE key = ?", (key,)
        ).fetchone()
    if row is None:
        return default
    return row["value"]


def set_service_config(key: str, value: str) -> None:
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO service_config (key, value)
               VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, value),
        )
        conn.commit()


def get_all_service_config() -> dict:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT key, value FROM service_config ORDER BY key"
        ).fetchall()
    return {row["key"]: row["value"] for row in rows}


def insert_record(plant_type: str, soil_moisture: str, air_temperature: str,
                  air_humidity: str, cloud_cover: str, rain_forecast: str,
                  need_water: str):
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO sensor_history
               (timestamp, plant_type, soil_moisture, air_temperature,
                air_humidity, cloud_cover, rain_forecast, need_water)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (now_local().isoformat(), plant_type, soil_moisture,
             air_temperature, air_humidity, cloud_cover, rain_forecast,
             need_water),
        )
        conn.commit()


def get_all_records() -> list[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM sensor_history ORDER BY timestamp"
        ).fetchall()


def insert_plant_telemetry(plant_type: str, soil_moisture_pct: float,
                           air_temperature_c: float,
                           air_humidity_pct: float) -> None:
    """Store one raw sensor snapshot for a single plant.

    Unlike ``insert_record`` (which persists the discretised BN states),
    this keeps the raw percentages/°C so the web/app charts show real
    values over time. Written once per plant per inference cycle.
    """
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO plant_telemetry
               (timestamp, plant_type, soil_moisture_pct,
                air_temperature_c, air_humidity_pct)
               VALUES (?, ?, ?, ?, ?)""",
            (now_local().isoformat(), plant_type,
             soil_moisture_pct, air_temperature_c, air_humidity_pct),
        )
        conn.commit()


def get_plant_telemetry(start_date: str | None = None,
                        end_date: str | None = None,
                        limit: int = 20000) -> list[sqlite3.Row]:
    """Raw sensor snapshots (ascending time) scoped to a date range."""
    query = (
        "SELECT id, timestamp, plant_type, soil_moisture_pct, "
        "air_temperature_c, air_humidity_pct "
        "FROM plant_telemetry WHERE 1=1"
    )
    params: list = []
    if start_date:
        query += " AND substr(timestamp, 1, 10) >= ?"
        params.append(start_date)
    if end_date:
        query += " AND substr(timestamp, 1, 10) <= ?"
        params.append(end_date)
    query += " ORDER BY timestamp ASC LIMIT ?"
    params.append(limit)
    with get_connection() as conn:
        return conn.execute(query, params).fetchall()


def insert_light_record(mode: str, profile: str | None,
                        current_percent: float | None,
                        target_percent: float | None,
                        relay: bool, state: str,
                        temperature_c: float | None,
                        reason: str) -> None:
    """Store one grow-light decision snapshot for the portal charts.

    Written on meaningful transitions only (state/target/profile change,
    rotation, override applied/expired, thermal protection) so the series
    stays readable instead of flooding one row per polling tick.
    ``reason`` is the human-readable decision shown next to the point.
    """
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO light_history
               (timestamp, mode, profile, current_percent, target_percent,
                relay, state, temperature_c, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (now_local().isoformat(), mode, profile, current_percent,
             target_percent, 1 if relay else 0, state, temperature_c, reason),
        )
        conn.commit()


def get_light_history(start_date: str | None = None,
                      end_date: str | None = None,
                      limit: int = 2000) -> list[sqlite3.Row]:
    """Grow-light history (ascending time) scoped to a date range.

    Same date convention as ``get_plant_telemetry``: ``YYYY-MM-DD`` prefix
    comparison on the local ISO timestamp, so DST can never shift a row
    into the wrong day.
    """
    query = (
        "SELECT id, timestamp, mode, profile, current_percent, "
        "target_percent, relay, state, temperature_c, reason "
        "FROM light_history WHERE 1=1"
    )
    params: list = []
    if start_date:
        query += " AND substr(timestamp, 1, 10) >= ?"
        params.append(start_date)
    if end_date:
        query += " AND substr(timestamp, 1, 10) <= ?"
        params.append(end_date)
    query += " ORDER BY timestamp ASC LIMIT ?"
    params.append(limit)
    with get_connection() as conn:
        return conn.execute(query, params).fetchall()


def get_cistern_level(default_ml: float = 30000.0) -> float:
    """Return the persisted cistern level in mL, or *default_ml* if none."""
    raw = get_service_config("cistern_level_ml")
    if raw is None:
        return default_ml
    try:
        return float(raw)
    except (ValueError, TypeError):
        return default_ml


def set_cistern_level(level_ml: float) -> None:
    """Persist the current cistern level (single-row key-value)."""
    set_service_config("cistern_level_ml", f"{level_ml:.1f}")


# ── Watering notifications ───────────────────────────────────────────

# Rotating history: the notification centre keeps the newest rows and drops
# the oldest once the cap is exceeded, so the table can't grow unbounded.
MAX_NOTIFICATIONS = 200


def _notification_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "source": row["source"],
        "doses": json.loads(row["doses"]),
        "title": row["title"],
        "body": row["body"],
        "opened_at": row["opened_at"],
        "read_at": row["read_at"],
        "unread": row["opened_at"] is None and row["read_at"] is None,
    }


def insert_notification(source: str, doses: dict, title: str, body: str) -> int:
    """Store a watering proposal (``{plant_id: dose_ml}``) and return its id."""
    with get_connection() as conn:
        cursor = conn.execute(
            """INSERT INTO notifications (created_at, source, doses, title, body)
               VALUES (?, ?, ?, ?, ?)""",
            (now_local().isoformat(), source, json.dumps(doses), title, body),
        )
        conn.execute(
            "DELETE FROM notifications WHERE id NOT IN "
            "(SELECT id FROM notifications ORDER BY id DESC LIMIT ?)",
            (MAX_NOTIFICATIONS,),
        )
        conn.commit()
        return int(cursor.lastrowid)


def list_notifications(limit: int = 50) -> list[dict]:
    """Newest first. Each entry carries ``unread`` = never opened AND never read."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM notifications ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_notification_to_dict(row) for row in rows]


def notification_exists_with(title: str, body: str) -> bool:
    """True when an identical proposal was already reported **today**.

    The hourly cycle recomputes the same doses while the soil stays dry, so
    without this check the clients would be notified over and over about a
    proposal they have already been shown. The match is scoped to the current
    day: the same proposal on a new day is news again (the user slept on it,
    the tank may have been refilled) and has to be delivered. Dates are
    compared as the local ``YYYY-MM-DD`` prefix of ``created_at`` so daylight
    saving / UTC offsets can never shift a row into the wrong day.
    """
    today = now_local().date().isoformat()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM notifications "
            "WHERE title = ? AND body = ? AND substr(created_at, 1, 10) = ? "
            "LIMIT 1",
            (title, body, today),
        ).fetchone()
    return row is not None


def unread_notifications_count() -> int:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM notifications "
            "WHERE opened_at IS NULL AND read_at IS NULL"
        ).fetchone()
    return int(row["n"])


def _mark_notification(column: str, notification_id: int) -> bool:
    """Set ``opened_at``/``read_at`` on one row. Returns False when unknown."""
    if column not in ("opened_at", "read_at"):
        raise ValueError(f"unsupported column {column!r}")
    with get_connection() as conn:
        cursor = conn.execute(
            f"UPDATE notifications SET {column} = COALESCE({column}, ?) WHERE id = ?",
            (now_local().isoformat(), notification_id),
        )
        conn.commit()
        return cursor.rowcount > 0


def mark_notification_opened(notification_id: int) -> bool:
    return _mark_notification("opened_at", notification_id)


def mark_notification_read(notification_id: int) -> bool:
    return _mark_notification("read_at", notification_id)


def mark_all_notifications_read() -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE notifications SET read_at = ? WHERE read_at IS NULL",
            (now_local().isoformat(),),
        )
        conn.commit()
        return cursor.rowcount
