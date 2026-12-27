from __future__ import annotations

import csv
import hashlib
import hmac
import io
import logging
import math
import os
import re
import secrets
import smtplib
import ssl
import sqlite3
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Generator, Literal

import psycopg
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.id_token import verify_oauth2_token
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DB_PATH", "data/fares.db"))
DATABASE_URL = os.environ.get("DATABASE_URL")
OPERATOR_API_KEY = os.environ.get("OPERATOR_API_KEY", "")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
OPERATOR_NAME = os.environ.get("OPERATOR_NAME", "").strip() or "Bus Operator"
OPERATOR_SUPPORT_CONTACT = os.environ.get("OPERATOR_SUPPORT_CONTACT", "").strip()
APP_MODE = os.environ.get("APP_MODE", "live" if DATABASE_URL else "sandbox").strip().lower()
if APP_MODE not in {"sandbox", "live"}:
    raise RuntimeError("APP_MODE must be 'sandbox' or 'live'")
SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "").strip()
SMTP_USE_SSL = os.environ.get("SMTP_USE_SSL", "false").strip().lower() in {"1", "true", "yes"}
SMTP_STARTTLS = os.environ.get("SMTP_STARTTLS", "true").strip().lower() in {"1", "true", "yes"}
AUTH_LOGGER = logging.getLogger("tapfare.auth")
MAX_CARD_BALANCE_CENTAVOS = 500_000
RIDER_SESSION_DAYS = 7
EMAIL_CODE_MINUTES = 10
EMAIL_CODE_RESEND_SECONDS = 60
EMAIL_CODE_MAX_ATTEMPTS = 5
AUTH_FAILURE_WINDOW_MINUTES = 15
AUTH_FAILURE_LIMIT = 5
TERMS_VERSION = "prelaunch-draft-1"
PRIVACY_VERSION = "prelaunch-draft-1"


def _environment_decimal(name: str, default: str) -> Decimal:
    try:
        value = Decimal(os.environ.get(name, default))
    except InvalidOperation as exc:
        raise RuntimeError(f"{name} must be a valid decimal amount") from exc
    if not value.is_finite():
        raise RuntimeError(f"{name} must be a finite decimal amount")
    return value


BASE_FARE_PHP = _environment_decimal("BASE_FARE_PHP", "15.00")
BASE_DISTANCE_KM = _environment_decimal("BASE_DISTANCE_KM", "5.0")
PER_KM_RATE_PHP = _environment_decimal("PER_KM_RATE_PHP", "2.65")
MAX_ROUTE_FARE_PHP = _environment_decimal("MAX_ROUTE_FARE_PHP", "300.00")
MIN_ALLOWED_BALANCE_PHP = _environment_decimal("MIN_ALLOWED_BALANCE_PHP", "-20.00")
if (
    BASE_FARE_PHP < 0
    or BASE_DISTANCE_KM < 0
    or PER_KM_RATE_PHP < 0
    or MAX_ROUTE_FARE_PHP < BASE_FARE_PHP
    or MIN_ALLOWED_BALANCE_PHP > 0
    or any(
        amount != amount.quantize(Decimal("0.01"))
        for amount in (BASE_FARE_PHP, MAX_ROUTE_FARE_PHP, MIN_ALLOWED_BALANCE_PHP)
    )
):
    raise RuntimeError("TOTO fare environment values are outside their supported range")


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not OPERATOR_API_KEY:
        raise RuntimeError("Set OPERATOR_API_KEY before starting the app")
    if APP_MODE == "live" and len(OPERATOR_API_KEY) < 32:
        raise RuntimeError("Live mode requires an OPERATOR_API_KEY with at least 32 characters")
    if APP_MODE == "live" and (not SMTP_HOST or not SMTP_FROM):
        raise RuntimeError("Live mode requires SMTP_HOST and SMTP_FROM so email verification can be delivered")
    if APP_MODE == "live" and not SMTP_USE_SSL and not SMTP_STARTTLS:
        raise RuntimeError("Live mode requires SMTP over TLS")
    _init_db()
    yield


app = FastAPI(
    title="TAP Fare",
    version="0.2.0",
    lifespan=lifespan,
    docs_url=None if APP_MODE == "live" else "/docs",
    redoc_url=None if APP_MODE == "live" else "/redoc",
    openapi_url=None if APP_MODE == "live" else "/openapi.json",
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(self)")
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    if request.url.scheme == "https" or forwarded_proto == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def _money_to_cents(value: Decimal) -> int:
    try:
        rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise HTTPException(status_code=422, detail="Invalid amount") from exc
    if rounded != value or rounded < 0:
        raise HTTPException(status_code=422, detail="Amount must be non-negative with at most 2 decimals")
    return int(rounded * 100)


def _cents_to_money(value: int) -> str:
    return f"{Decimal(value) / 100:.2f}"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    values = (lat1, lng1, lat2, lng2)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("Coordinates must be finite numbers")
    if not (-90 <= lat1 <= 90 and -90 <= lat2 <= 90):
        raise ValueError("Latitude must be between -90 and 90 degrees")
    if not (-180 <= lng1 <= 180 and -180 <= lng2 <= 180):
        raise ValueError("Longitude must be between -180 and 180 degrees")
    lat1_rad, lat2_rad = math.radians(lat1), math.radians(lat2)
    lat_delta = math.radians(lat2 - lat1)
    lng_delta = math.radians(lng2 - lng1)
    haversine = (
        math.sin(lat_delta / 2) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(lng_delta / 2) ** 2
    )
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1.0, haversine)))


def calculate_toto_fare(distance_km: float | None) -> Decimal:
    if distance_km is None:
        return BASE_FARE_PHP.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not math.isfinite(distance_km) or distance_km < 0:
        raise ValueError("Distance must be a finite non-negative number")
    distance = Decimal(str(distance_km))
    if distance <= BASE_DISTANCE_KM:
        return BASE_FARE_PHP.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    fare = BASE_FARE_PHP + (distance - BASE_DISTANCE_KM) * PER_KM_RATE_PHP
    return min(fare, MAX_ROUTE_FARE_PHP).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# Ordered route checkpoints for the Golden Valley northbound corridor
# (Davao City -> Panabo City -> Carmen -> Tagum City -> Mawab -> Nabunturan ->
# Montevista -> Compostela -> New Bataan). Used to turn internal GPS
# coordinates into the rider-facing City / Barangay / Purok labels. `lat`/`lng`/
# `km` stay internal-only (distance fares) and are never shown to riders.
PLACE_POINTS: list[dict[str, Any]] = [
    {"city": "Davao City", "barangay": "Barangay 76-A Bucana", "purok": "Purok 1", "lat": 7.0562, "lng": 125.6014, "km": Decimal("0.0")},
    {"city": "Panabo City", "barangay": "Barangay Santo Nino", "purok": "Purok 1", "lat": 7.3087, "lng": 125.6841, "km": Decimal("32.0")},
    {"city": "Carmen", "barangay": "Barangay Ising", "purok": "Purok 4", "lat": 7.3596, "lng": 125.7069, "km": Decimal("39.0")},
    {"city": "Tagum City", "barangay": "Barangay Magugpo Poblacion", "purok": "Purok 2", "lat": 7.4475, "lng": 125.8046, "km": Decimal("55.0")},
    {"city": "Mawab", "barangay": "Barangay Poblacion", "purok": "Purok 1", "lat": 7.5090, "lng": 125.9226, "km": Decimal("72.0")},
    {"city": "Nabunturan", "barangay": "Barangay Poblacion", "purok": "Purok 1", "lat": 7.6078, "lng": 125.9664, "km": Decimal("85.0")},
    {"city": "Montevista", "barangay": "Barangay San Jose", "purok": "Purok 3", "lat": 7.7019, "lng": 125.9844, "km": Decimal("97.0")},
    {"city": "Compostela", "barangay": "Barangay Poblacion", "purok": "Purok 2", "lat": 7.6746, "lng": 126.0853, "km": Decimal("112.0")},
    {"city": "New Bataan", "barangay": "Barangay Cabinuangan", "purok": "Purok 1", "lat": 7.5483, "lng": 126.1379, "km": Decimal("128.0")},
]
UNKNOWN_LOCATION_NAME = "Unknown City, Unknown Barangay, Unknown Purok"


def resolve_place(lat: float | None, lng: float | None) -> dict[str, Any]:
    """Map an internal GPS fix to the nearest known route checkpoint.

    Riders and operators only ever see the returned ``City, Barangay, Purok``
    label; the raw coordinates remain internal for distance-based fares.
    """
    if lat is None or lng is None or not PLACE_POINTS:
        return {
            "city": "Unknown City",
            "barangay": "Unknown Barangay",
            "purok": "Unknown Purok",
            "location_name": UNKNOWN_LOCATION_NAME,
            "km": None,
        }
    nearest = min(PLACE_POINTS, key=lambda point: haversine_km(lat, lng, point["lat"], point["lng"]))
    return {
        "city": nearest["city"],
        "barangay": nearest["barangay"],
        "purok": nearest["purok"],
        "location_name": f"{nearest['city']}, {nearest['barangay']}, {nearest['purok']}",
        "km": nearest["km"],
    }


CARD_UID_PATTERN = re.compile(r"^[0-9A-F]{8,20}$")


def _clean_card_uid(raw: str) -> str:
    return re.sub(r"[\s:.\-]", "", raw or "").upper()


def _normalize_card_uid(raw: str) -> str:
    """Normalize and validate a MIFARE DESFire UID typed by a rider or reader."""
    cleaned = _clean_card_uid(raw)
    if not CARD_UID_PATTERN.fullmatch(cleaned):
        raise HTTPException(status_code=422, detail="Card UID must be 8-20 hexadecimal characters")
    return cleaned


def _card_uid_or_none(raw: str | None) -> str | None:
    cleaned = _clean_card_uid(raw or "")
    return cleaned if CARD_UID_PATTERN.fullmatch(cleaned) else None


CARD_NUMBER_PREFIX = "SC"
CARD_NUMBER_PATTERN = re.compile(r"^SC-[0-9A-F]{4}-[0-9A-F]{4}$")


def _clean_card_number(raw: str) -> str:
    compact = re.sub(r"[^0-9A-Za-z]", "", raw or "").upper()
    if re.fullmatch(r"SC[0-9A-F]{8}", compact):
        return f"{compact[:2]}-{compact[2:6]}-{compact[6:]}"
    return compact


def _new_card_number() -> str:
    """Generate a printed card ID in the SC-XXXX-XXXX format shown on the card."""
    body = secrets.token_hex(4).upper()
    return f"{CARD_NUMBER_PREFIX}-{body[:4]}-{body[4:]}"


def _find_card(db: DatabaseConnection, identifier: str, *, lock: bool = False) -> Any:
    """Look up a card by its printed SC-XXXX-XXXX card ID (preferred) or its DESFire UID."""
    number = _clean_card_number(identifier)
    if CARD_NUMBER_PATTERN.fullmatch(number):
        card = db.execute(
            "SELECT * FROM cards WHERE card_number = ?" + (_lock_clause(db) if lock else ""),
            (number,),
        ).fetchone()
        if card is not None:
            return card
    uid = _card_uid_or_none(identifier)
    if uid:
        return db.execute(
            "SELECT * FROM cards WHERE id = ?" + (_lock_clause(db) if lock else ""),
            (uid,),
        ).fetchone()
    return None


def _new_secure_token() -> str:
    return secrets.token_hex(16)


def _hash_secret(raw: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(raw.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def _verify_secret(raw: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, TypeError):
        return False
    actual = hashlib.scrypt(raw.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return hmac.compare_digest(actual, expected)


DUMMY_LOGIN_HASH = _hash_secret(secrets.token_urlsafe(32))


def _hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class DatabaseConnection:
    def __init__(self, connection: Any, postgres: bool = False):
        self.connection = connection
        self.postgres = postgres

    def execute(self, query: str, params: tuple = ()) -> Any:
        if self.postgres:
            query = query.replace("BEGIN IMMEDIATE", "BEGIN").replace("?", "%s")
        return self.connection.execute(query, params)

    def executescript(self, script: str) -> None:
        if not self.postgres:
            self.connection.executescript(script)
            return
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self) -> None:
        self.connection.commit()

    def rollback(self) -> None:
        self.connection.rollback()

    def close(self) -> None:
        self.connection.close()


@contextmanager
def _connect() -> Generator[DatabaseConnection, None, None]:
    if DATABASE_URL:
        connection = psycopg.connect(
            DATABASE_URL,
            connect_timeout=10,
            row_factory=dict_row,
        )
        db = DatabaseConnection(connection, postgres=True)
    else:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(DB_PATH, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        db = DatabaseConnection(connection)
    try:
        yield db
    finally:
        db.close()


def _table_columns(db: DatabaseConnection, table_name: str) -> set[str]:
    if db.postgres:
        rows = db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ?",
            (table_name,),
        ).fetchall()
        return {row["column_name"] for row in rows}
    rows = db.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row["name"] for row in rows}


def _migrate_legacy_trip_table(db: DatabaseConnection) -> None:
    columns = _table_columns(db, "trips")
    if "rider_id" not in columns or "vehicle_id" not in columns:
        return
    if _table_columns(db, "legacy_trips"):
        raise RuntimeError("Both legacy_trips and the old trips table exist; resolve the legacy schema before startup")
    db.execute("ALTER TABLE trips RENAME TO legacy_trips")


def _relax_sqlite_card_balance_check(db: DatabaseConnection) -> None:
    if db.postgres:
        return
    schema = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'cards'"
    ).fetchone()
    if schema is None or not re.search(r"CHECK\s*\(\s*balance_cents\s*>=\s*0\s*\)", schema["sql"], re.IGNORECASE):
        return

    columns = [row["name"] for row in db.execute("PRAGMA table_info(cards)").fetchall()]
    replacement_schema = re.sub(
        r"CREATE TABLE\s+cards\b",
        "CREATE TABLE cards_balance_migration",
        schema["sql"],
        count=1,
        flags=re.IGNORECASE,
    )
    replacement_schema = re.sub(
        r"\s+CHECK\s*\(\s*balance_cents\s*>=\s*0\s*\)",
        "",
        replacement_schema,
        count=1,
        flags=re.IGNORECASE,
    )

    db.execute("PRAGMA foreign_keys = OFF")
    try:
        db.execute("BEGIN")
        db.execute(replacement_schema)
        column_list = ", ".join(f'"{column}"' for column in columns)
        db.execute(
            f"INSERT INTO cards_balance_migration ({column_list}) "
            f"SELECT {column_list} FROM cards"
        )
        db.execute("DROP TABLE cards")
        db.execute("ALTER TABLE cards_balance_migration RENAME TO cards")
        db.execute("CREATE INDEX IF NOT EXISTS cards_user_id_idx ON cards(user_id)")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.execute("PRAGMA foreign_keys = ON")


def _init_db() -> None:
    timestamp_type = "TIMESTAMPTZ" if DATABASE_URL else "TEXT"
    trip_uuid_default = " DEFAULT gen_random_uuid()" if DATABASE_URL else ""
    purchase_uuid_default = " DEFAULT gen_random_uuid()" if DATABASE_URL else ""
    with _connect() as db:
        _migrate_legacy_trip_table(db)
        db.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS riders (
                id TEXT PRIMARY KEY,
                full_name TEXT NOT NULL,
                card_code TEXT NOT NULL UNIQUE,
                balance_cents INTEGER NOT NULL DEFAULT 0 CHECK (balance_cents >= 0),
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS topups (
                id TEXT PRIMARY KEY,
                rider_id TEXT NOT NULL REFERENCES riders(id),
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                payment_method TEXT NOT NULL CHECK (payment_method IN ('CASH', 'GCASH_QR')),
                cashier_name TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vehicles (
                id TEXT PRIMARY KEY,
                plate_number TEXT NOT NULL UNIQUE,
                route_name TEXT NOT NULL,
                flat_fare_cents INTEGER NOT NULL CHECK (flat_fare_cents > 0)
            );
            CREATE TABLE IF NOT EXISTS transit_live_positions (
                bus_id TEXT PRIMARY KEY REFERENCES vehicles(plate_number) ON DELETE CASCADE,
                lat DOUBLE PRECISION NOT NULL,
                lng DOUBLE PRECISION NOT NULL,
                updated_at BIGINT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transit_route_stops (
                id TEXT PRIMARY KEY,
                route_name TEXT NOT NULL,
                name TEXT NOT NULL,
                lat DOUBLE PRECISION NOT NULL,
                lng DOUBLE PRECISION NOT NULL,
                stop_order INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS legacy_trips (
                id TEXT PRIMARY KEY,
                rider_id TEXT NOT NULL REFERENCES riders(id),
                vehicle_id TEXT NOT NULL REFERENCES vehicles(id),
                fare_cents INTEGER NOT NULL CHECK (fare_cents > 0),
                scanned_at TEXT NOT NULL,
                synced_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS legacy_trips_scanned_at_idx ON legacy_trips(scanned_at);
            CREATE INDEX IF NOT EXISTS topups_created_at_idx ON topups(created_at);
            CREATE TABLE IF NOT EXISTS rider_accounts (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                google_sub TEXT,
                password_set INTEGER NOT NULL DEFAULT 1,
                email_verified INTEGER NOT NULL DEFAULT 0,
                email_verified_at {timestamp_type},
                terms_accepted_at {timestamp_type},
                terms_version TEXT,
                privacy_acknowledged_at {timestamp_type},
                privacy_version TEXT,
                age_confirmed_at {timestamp_type},
                created_at {timestamp_type} NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rider_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES rider_accounts(id) ON DELETE CASCADE,
                expires_at {timestamp_type} NOT NULL,
                created_at {timestamp_type} NOT NULL
            );
            CREATE INDEX IF NOT EXISTS rider_sessions_user_id_idx ON rider_sessions(user_id);
            CREATE TABLE IF NOT EXISTS email_challenges (
                user_id TEXT NOT NULL REFERENCES rider_accounts(id) ON DELETE CASCADE,
                purpose TEXT NOT NULL CHECK (purpose IN ('verify_email', 'delete_account')),
                code_hash TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                expires_at {timestamp_type} NOT NULL,
                resend_after {timestamp_type} NOT NULL,
                created_at {timestamp_type} NOT NULL,
                PRIMARY KEY (user_id, purpose)
            );
            CREATE TABLE IF NOT EXISTS auth_attempt_windows (
                key_hash TEXT PRIMARY KEY,
                failures INTEGER NOT NULL DEFAULT 0,
                window_started_at {timestamp_type} NOT NULL,
                blocked_until {timestamp_type}
            );
            CREATE TABLE IF NOT EXISTS cards (
                id TEXT PRIMARY KEY,
                user_id TEXT REFERENCES rider_accounts(id) ON DELETE SET NULL,
                claim_code_hash TEXT,
                claim_attempts INTEGER NOT NULL DEFAULT 0,
                claimed_at {timestamp_type},
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'frozen', 'replaced')),
                secure_token_hash TEXT,
                card_number TEXT,
                balance_cents BIGINT NOT NULL DEFAULT 0,
                replaced_by_card_id TEXT REFERENCES cards(id),
                legacy_owner_name TEXT,
                created_at {timestamp_type} NOT NULL
            );
            CREATE INDEX IF NOT EXISTS cards_user_id_idx ON cards(user_id);
            CREATE TABLE IF NOT EXISTS ledger_entries (
                id TEXT PRIMARY KEY,
                card_id TEXT NOT NULL REFERENCES cards(id),
                amount_cents BIGINT NOT NULL,
                kind TEXT NOT NULL
                    CHECK (kind IN ('load', 'fare', 'refund', 'transfer_out', 'transfer_in')),
                idempotency_key TEXT NOT NULL UNIQUE,
                note TEXT,
                created_at {timestamp_type} NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ledger_card_created_idx ON ledger_entries(card_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS card_trips (
                id TEXT PRIMARY KEY,
                card_id TEXT NOT NULL REFERENCES cards(id),
                vehicle_id TEXT NOT NULL REFERENCES vehicles(id),
                fare_cents BIGINT NOT NULL CHECK (fare_cents > 0),
                scanned_at {timestamp_type} NOT NULL,
                synced_at {timestamp_type} NOT NULL
            );
            CREATE INDEX IF NOT EXISTS card_trips_scanned_at_idx ON card_trips(scanned_at);
            CREATE TABLE IF NOT EXISTS tap_events (
                event_id UUID PRIMARY KEY,
                card_id TEXT NOT NULL REFERENCES cards(id),
                bus_id TEXT NOT NULL,
                trip_id TEXT NOT NULL,
                lat DOUBLE PRECISION,
                lng DOUBLE PRECISION,
                city TEXT NOT NULL DEFAULT '',
                barangay TEXT NOT NULL DEFAULT '',
                purok TEXT NOT NULL DEFAULT '',
                location_name TEXT NOT NULL DEFAULT '',
                scanned_at {timestamp_type} NOT NULL
            );
            CREATE INDEX IF NOT EXISTS tap_events_card_scanned_at_idx
                ON tap_events(card_id, scanned_at);
            CREATE TABLE IF NOT EXISTS trips (
                trip_id UUID PRIMARY KEY{trip_uuid_default},
                card_id TEXT NOT NULL REFERENCES cards(id),
                bus_id TEXT NOT NULL,
                bus_trip_id TEXT NOT NULL,
                tap_on_event_id UUID NOT NULL UNIQUE REFERENCES tap_events(event_id),
                tap_off_event_id UUID UNIQUE REFERENCES tap_events(event_id),
                origin_lat DOUBLE PRECISION,
                origin_lng DOUBLE PRECISION,
                origin_city TEXT,
                origin_barangay TEXT,
                origin_purok TEXT,
                origin_location TEXT,
                dest_lat DOUBLE PRECISION,
                dest_lng DOUBLE PRECISION,
                dest_city TEXT,
                dest_barangay TEXT,
                dest_purok TEXT,
                dest_location TEXT,
                distance_km NUMERIC(8, 2),
                fare_amount NUMERIC(10, 2),
                status TEXT NOT NULL CHECK (status IN ('open', 'closed', 'missed_tap_off')),
                started_at {timestamp_type} NOT NULL,
                ended_at {timestamp_type}
            );
            CREATE UNIQUE INDEX IF NOT EXISTS trips_one_open_card_run_idx
                ON trips(card_id, bus_id, bus_trip_id) WHERE status = 'open';
            CREATE INDEX IF NOT EXISTS trips_open_bus_run_idx
                ON trips(bus_id, bus_trip_id, status);
            CREATE INDEX IF NOT EXISTS trips_ended_at_idx ON trips(ended_at);
            CREATE TABLE IF NOT EXISTS reload_agents (
                agent_id TEXT PRIMARY KEY,
                store_name TEXT NOT NULL,
                location_name TEXT NOT NULL,
                discount_rate NUMERIC(5, 4) NOT NULL DEFAULT 0.0200,
                load_quota_cents BIGINT NOT NULL DEFAULT 0 CHECK (load_quota_cents >= 0),
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                pin_hash TEXT NOT NULL DEFAULT '',
                created_at {timestamp_type} NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_float_purchases (
                purchase_id UUID PRIMARY KEY{purchase_uuid_default},
                reference_id TEXT NOT NULL UNIQUE,
                agent_id TEXT NOT NULL REFERENCES reload_agents(agent_id),
                face_value_cents BIGINT NOT NULL CHECK (face_value_cents > 0),
                amount_paid_cents BIGINT NOT NULL CHECK (amount_paid_cents > 0),
                discount_earned_cents BIGINT NOT NULL CHECK (discount_earned_cents >= 0),
                created_at {timestamp_type} NOT NULL
            );
            CREATE INDEX IF NOT EXISTS agent_float_purchases_agent_idx
                ON agent_float_purchases(agent_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS agent_sessions (
                token_hash TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL REFERENCES reload_agents(agent_id) ON DELETE CASCADE,
                expires_at {timestamp_type} NOT NULL,
                created_at {timestamp_type} NOT NULL
            );
            CREATE INDEX IF NOT EXISTS agent_sessions_agent_id_idx ON agent_sessions(agent_id);
            """
        )
        if "google_sub" not in _table_columns(db, "rider_accounts"):
            db.execute("ALTER TABLE rider_accounts ADD COLUMN google_sub TEXT")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS rider_accounts_google_sub_idx "
            "ON rider_accounts(google_sub)"
        )
        if "password_set" not in _table_columns(db, "rider_accounts"):
            db.execute(
                "ALTER TABLE rider_accounts ADD COLUMN password_set INTEGER NOT NULL DEFAULT 1"
            )
        rider_columns = _table_columns(db, "rider_accounts")
        if "email_verified" not in rider_columns:
            db.execute(
                "ALTER TABLE rider_accounts ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 0"
            )
        for column in (
            "email_verified_at", "terms_accepted_at", "privacy_acknowledged_at", "age_confirmed_at",
        ):
            if column not in rider_columns:
                db.execute(f"ALTER TABLE rider_accounts ADD COLUMN {column} {timestamp_type}")
        for column in ("terms_version", "privacy_version"):
            if column not in rider_columns:
                db.execute(f"ALTER TABLE rider_accounts ADD COLUMN {column} TEXT")
        if "secure_token_hash" not in _table_columns(db, "cards"):
            db.execute("ALTER TABLE cards ADD COLUMN secure_token_hash TEXT")
        if "card_number" not in _table_columns(db, "cards"):
            db.execute("ALTER TABLE cards ADD COLUMN card_number TEXT")
        if "pin_hash" not in _table_columns(db, "reload_agents"):
            db.execute("ALTER TABLE reload_agents ADD COLUMN pin_hash TEXT NOT NULL DEFAULT ''")
        tap_event_columns = _table_columns(db, "tap_events")
        for column in ("city", "barangay", "purok", "location_name"):
            if column not in tap_event_columns:
                db.execute(f"ALTER TABLE tap_events ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        for column in ("stop_id", "stop_index"):
            if column in tap_event_columns:
                db.execute(f"ALTER TABLE tap_events DROP COLUMN {column}")
        trip_columns = _table_columns(db, "trips")
        for column in (
            "origin_city", "origin_barangay", "origin_purok", "origin_location",
            "dest_city", "dest_barangay", "dest_purok", "dest_location",
        ):
            if column not in trip_columns:
                db.execute(f"ALTER TABLE trips ADD COLUMN {column} TEXT")
        for column in ("origin_stop_id", "dest_stop_id"):
            if column in trip_columns:
                db.execute(f"ALTER TABLE trips DROP COLUMN {column}")
        if db.postgres:
            db.execute("ALTER TABLE cards DROP CONSTRAINT IF EXISTS cards_balance_cents_check")
        else:
            _relax_sqlite_card_balance_check(db)
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS cards_card_number_idx ON cards(card_number)"
        )
        # GPS is used to calculate the fare and resolve a route checkpoint. Keep
        # the derived distance and place labels, but redact exact coordinates
        # from completed trips and raw tap events.
        db.execute("UPDATE tap_events SET lat = NULL, lng = NULL WHERE lat IS NOT NULL OR lng IS NOT NULL")
        db.execute(
            "UPDATE trips SET origin_lat = NULL, origin_lng = NULL, dest_lat = NULL, dest_lng = NULL "
            "WHERE status <> 'open'"
        )
        db.commit()
        _migrate_legacy_cards(db)
        _backfill_card_numbers(db)


def _db_timestamp(db: DatabaseConnection, value: str | datetime) -> str | datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    return parsed if db.postgres else parsed.isoformat()


def _migrate_legacy_cards(db: DatabaseConnection) -> None:
    legacy_riders = db.execute("SELECT * FROM riders").fetchall()
    for rider in legacy_riders:
        db.execute(
            "INSERT INTO cards (id, balance_cents, status, legacy_owner_name, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
            (
                rider["card_code"],
                rider["balance_cents"],
                "active" if rider["is_active"] else "frozen",
                rider["full_name"],
                _db_timestamp(db, rider["created_at"]),
            ),
        )

    legacy_topups = db.execute(
        "SELECT t.id, r.card_code, t.amount_cents, t.payment_method, t.cashier_name, t.created_at "
        "FROM topups t JOIN riders r ON r.id = t.rider_id"
    ).fetchall()
    for topup in legacy_topups:
        db.execute(
            "INSERT INTO ledger_entries (id, card_id, amount_cents, kind, idempotency_key, note, created_at) "
            "VALUES (?, ?, ?, 'load', ?, ?, ?) ON CONFLICT (idempotency_key) DO NOTHING",
            (
                str(uuid.uuid5(uuid.NAMESPACE_URL, f"legacy-topup:{topup['id']}")),
                topup["card_code"],
                topup["amount_cents"],
                f"legacy-topup:{topup['id']}",
                f"{topup['payment_method']} top-up by {topup['cashier_name']}",
                _db_timestamp(db, topup["created_at"]),
            ),
        )

    legacy_trips = db.execute(
        "SELECT t.id, r.card_code, t.vehicle_id, t.fare_cents, t.scanned_at, t.synced_at "
        "FROM legacy_trips t JOIN riders r ON r.id = t.rider_id"
    ).fetchall()
    for trip in legacy_trips:
        db.execute(
            "INSERT INTO card_trips (id, card_id, vehicle_id, fare_cents, scanned_at, synced_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
            (
                trip["id"],
                trip["card_code"],
                trip["vehicle_id"],
                trip["fare_cents"],
                _db_timestamp(db, trip["scanned_at"]),
                _db_timestamp(db, trip["synced_at"]),
            ),
        )
        db.execute(
            "INSERT INTO ledger_entries (id, card_id, amount_cents, kind, idempotency_key, note, created_at) "
            "VALUES (?, ?, ?, 'fare', ?, ?, ?) ON CONFLICT (idempotency_key) DO NOTHING",
            (
                str(uuid.uuid5(uuid.NAMESPACE_URL, f"legacy-trip:{trip['id']}")),
                trip["card_code"],
                -trip["fare_cents"],
                f"legacy-trip:{trip['id']}",
                "Migrated fare",
                _db_timestamp(db, trip["synced_at"]),
            ),
        )

    cards = db.execute("SELECT id, balance_cents FROM cards").fetchall()
    for card in cards:
        ledger_total = db.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS total FROM ledger_entries WHERE card_id = ?",
            (card["id"],),
        ).fetchone()["total"]
        difference = card["balance_cents"] - ledger_total
        if difference:
            kind = "load" if difference > 0 else "fare"
            db.execute(
                "INSERT INTO ledger_entries (id, card_id, amount_cents, kind, idempotency_key, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (idempotency_key) DO NOTHING",
                (
                    str(uuid.uuid5(uuid.NAMESPACE_URL, f"legacy-opening:{card['id']}")),
                    card["id"],
                    difference,
                    kind,
                    f"legacy-opening:{card['id']}",
                    "Opening balance migration adjustment",
                    _db_timestamp(db, datetime.now(timezone.utc)),
                ),
            )
    db.commit()


def _backfill_card_numbers(db: DatabaseConnection) -> None:
    """Give every card a printed SC-XXXX-XXXX ID, including migrated legacy cards."""
    changed = 0
    for card in db.execute("SELECT id, card_number FROM cards").fetchall():
        if CARD_NUMBER_PATTERN.fullmatch(card["card_number"] or ""):
            continue
        db.execute(
            "UPDATE cards SET card_number = ? WHERE id = ?",
            (_new_card_number(), card["id"]),
        )
        changed += 1
    if changed:
        db.commit()


def require_operator_key(
    request: Request,
    authorization: str | None = Header(default=None),
    x_operator_key: str | None = Header(default=None, alias="X-Operator-Key"),
) -> None:
    key_hash = _assert_auth_not_limited("operator", request)
    bearer = authorization.removeprefix("Bearer ").strip() if authorization else ""
    operator_header = x_operator_key.strip() if x_operator_key else ""
    if operator_header and bearer and (not operator_header.isascii() or not bearer.isascii() or not hmac.compare_digest(operator_header, bearer)):
        blocked = _record_auth_failure(key_hash)
        raise HTTPException(status_code=429 if blocked else 401, detail="Valid operator key required")
    supplied = operator_header or bearer
    if not supplied.isascii() or not OPERATOR_API_KEY.isascii() or not hmac.compare_digest(supplied, OPERATOR_API_KEY):
        blocked = _record_auth_failure(key_hash)
        raise HTTPException(status_code=429 if blocked else 401, detail="Valid operator key required")
    _clear_auth_failures(key_hash)


Operator = Depends(require_operator_key)

AGENT_SESSION_HOURS = 12


def require_agent(authorization: str | None = Header(default=None)) -> str:
    """Resolve the signed-in sari-sari store agent from its Bearer session token."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Agent login required")
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Agent login required")
    with _connect() as db:
        row = db.execute(
            "SELECT a.agent_id FROM agent_sessions s "
            "JOIN reload_agents a ON a.agent_id = s.agent_id "
            "WHERE s.token_hash = ? AND s.expires_at > ? AND a.is_active = 1",
            (_hash_session_token(token), _db_timestamp(db, datetime.now(timezone.utc))),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="Session expired or agent disabled")
    return row["agent_id"]


Agent = Depends(require_agent)


class RiderRegistration(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    full_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=8, max_length=128)
    terms_accepted: bool
    privacy_acknowledged: bool
    age_confirmed: bool

    @model_validator(mode="after")
    def validate_signup_acknowledgements(self) -> "RiderRegistration":
        if not self.terms_accepted or not self.privacy_acknowledged or not self.age_confirmed:
            raise ValueError("Accept the Terms, acknowledge the Privacy Policy, and confirm age eligibility")
        return self


class RiderLogin(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)


class EmailAddressRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class PasswordChange(BaseModel):
    current_password: str | None = Field(default=None, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class GoogleLoginRequest(BaseModel):
    credential: str = Field(min_length=1, max_length=10000)
    terms_accepted: bool = False
    privacy_acknowledged: bool = False
    age_confirmed: bool = False


class EmailCodeRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    code: str = Field(pattern=r"^\d{6}$")


class AccountDeleteRequest(BaseModel):
    confirmation: Literal["DELETE"]
    current_password: str | None = Field(default=None, max_length=128)
    email_code: str | None = Field(default=None, pattern=r"^\d{6}$")


class CardIssue(BaseModel):
    card_uid: str = Field(min_length=8, max_length=40)


class CardReissue(BaseModel):
    card_uid: str = Field(min_length=8, max_length=40)


class CardClaim(BaseModel):
    card_number: str = Field(min_length=10, max_length=20)
    claim_code: str = Field(pattern=r"^\d{6}$")


class TopupRequest(BaseModel):
    card_id: str = Field(min_length=1, max_length=40)
    amount: Decimal = Field(gt=0)
    payment_method: Literal["CASH", "GCASH_QR"]
    cashier_name: str = Field(default="Cashier", min_length=1, max_length=120)
    idempotency_key: uuid.UUID


class RefundRequest(BaseModel):
    card_id: str = Field(min_length=1, max_length=40)
    amount: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    fee_amount: Decimal = Field(default=Decimal("0.00"), ge=0, max_digits=10, decimal_places=2)
    payment_method: Literal["CASH", "GCASH_QR"]
    cashier_name: str = Field(default="Operator", min_length=1, max_length=120)
    reason: Literal["unused_balance", "account_closure", "verified_duplicate_or_error", "verified_system_error"]
    idempotency_key: uuid.UUID


class CardBatchRequest(BaseModel):
    card_uids: list[str] = Field(min_length=1, max_length=100)


class ReloadAgentCreate(BaseModel):
    agent_id: str = Field(min_length=1, max_length=80)
    store_name: str = Field(min_length=1, max_length=120)
    location_name: str = Field(min_length=1, max_length=200)
    discount_rate: Decimal = Field(default=Decimal("0.0200"), ge=0, le=1)
    pin: str | None = Field(default=None, min_length=4, max_length=64)


class AgentPinReset(BaseModel):
    pin: str = Field(min_length=4, max_length=64)


class AgentLoginRequest(BaseModel):
    agent_id: str = Field(min_length=3, max_length=60)
    pin: str = Field(min_length=4, max_length=64)


class FloatPurchaseRequest(BaseModel):
    reference_id: str = Field(min_length=4, max_length=80)
    agent_id: str = Field(min_length=1, max_length=80)
    face_value: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class ScopedTopUpRequest(BaseModel):
    reference_id: str = Field(min_length=4, max_length=80)
    card_id: str = Field(min_length=1, max_length=40)
    amount: Decimal = Field(gt=0, max_digits=10, decimal_places=2)


class VehicleCreate(BaseModel):
    plate_number: str = Field(min_length=1, max_length=20)
    route_name: str = Field(min_length=1, max_length=120)
    flat_fare: Decimal = Field(gt=0)


class TransitPosition(BaseModel):
    bus_id: str = Field(min_length=1, max_length=40)
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class TransitBus(BaseModel):
    bus_id: str = Field(min_length=1, max_length=40)


class TransitStop(BaseModel):
    route_name: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=120)
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)
    stop_order: int = Field(default=0, ge=0, le=10000)


class OfflineTrip(BaseModel):
    trip_uuid: uuid.UUID
    card_uid: str = Field(min_length=8, max_length=40)
    secure_token: str = Field(min_length=1, max_length=128)
    vehicle_plate: str = Field(min_length=1, max_length=20)
    scanned_at: datetime


class TripBatch(BaseModel):
    trips: list[OfflineTrip] = Field(max_length=500)


class TapEvent(BaseModel):
    event_id: uuid.UUID
    card_uid: str = Field(min_length=8, max_length=40)
    secure_token: str = Field(min_length=1, max_length=128)
    bus_id: str = Field(min_length=1, max_length=40)
    trip_id: str = Field(min_length=1, max_length=64)
    lat: float | None = None
    lng: float | None = None
    city: str | None = Field(default=None, max_length=120)
    barangay: str | None = Field(default=None, max_length=120)
    purok: str | None = Field(default=None, max_length=120)
    scanned_at: datetime

    @model_validator(mode="after")
    def validate_coordinates(self) -> "TapEvent":
        if not self.bus_id.strip() or not self.trip_id.strip():
            raise ValueError("bus_id and trip_id cannot be blank")
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both GPS coordinates must be provided together")
        if self.lat is not None and self.lng is not None:
            haversine_km(self.lat, self.lng, self.lat, self.lng)
        if self.scanned_at.tzinfo is None:
            raise ValueError("scanned_at must include a timezone")
        return self


class TapBatch(BaseModel):
    events: list[TapEvent] = Field(min_length=1, max_length=500)


class CloseTripRequest(BaseModel):
    bus_id: str = Field(min_length=1, max_length=40)
    trip_id: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_trip_ids(self) -> "CloseTripRequest":
        if not self.bus_id.strip() or not self.trip_id.strip():
            raise ValueError("bus_id and trip_id cannot be blank")
        return self


def _verify_card_credentials(card: Any, secure_token: str) -> bool:
    stored = card["secure_token_hash"] if card is not None else None
    return bool(stored) and _verify_secret(secure_token, stored)


def _normalize_email(email: str) -> str:
    normalized = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized):
        raise HTTPException(status_code=422, detail="Enter a valid email address")
    return normalized


def _new_session(db: DatabaseConnection, user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires_at = now.replace(microsecond=0) + timedelta(days=RIDER_SESSION_DAYS)
    db.execute(
        "INSERT INTO rider_sessions (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
        (_hash_session_token(token), user_id, _db_timestamp(db, expires_at), _db_timestamp(db, now)),
    )
    return token


def _timestamp_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _issue_email_challenge(db: DatabaseConnection, user_id: str, purpose: str) -> str:
    now = datetime.now(timezone.utc)
    existing = db.execute(
        "SELECT resend_after FROM email_challenges WHERE user_id = ? AND purpose = ?",
        (user_id, purpose),
    ).fetchone()
    if existing and _timestamp_datetime(existing["resend_after"]) > now:
        raise HTTPException(status_code=429, detail="Please wait before requesting another code")
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.execute(
        "INSERT INTO email_challenges (user_id, purpose, code_hash, attempts, expires_at, resend_after, created_at) "
        "VALUES (?, ?, ?, 0, ?, ?, ?) "
        "ON CONFLICT (user_id, purpose) DO UPDATE SET code_hash = excluded.code_hash, attempts = 0, "
        "expires_at = excluded.expires_at, resend_after = excluded.resend_after, created_at = excluded.created_at",
        (
            user_id,
            purpose,
            _hash_secret(code),
            _db_timestamp(db, now + timedelta(minutes=EMAIL_CODE_MINUTES)),
            _db_timestamp(db, now + timedelta(seconds=EMAIL_CODE_RESEND_SECONDS)),
            _db_timestamp(db, now),
        ),
    )
    return code


def _consume_email_challenge(
    db: DatabaseConnection,
    user_id: str,
    purpose: str,
    code: str,
) -> Literal["ok", "invalid", "locked"]:
    row = db.execute(
        "SELECT code_hash, attempts, expires_at FROM email_challenges WHERE user_id = ? AND purpose = ?"
        + _lock_clause(db),
        (user_id, purpose),
    ).fetchone()
    if row is None:
        return "invalid"
    if _timestamp_datetime(row["expires_at"]) <= datetime.now(timezone.utc):
        db.execute("DELETE FROM email_challenges WHERE user_id = ? AND purpose = ?", (user_id, purpose))
        return "invalid"
    attempts = int(row["attempts"])
    if attempts >= EMAIL_CODE_MAX_ATTEMPTS:
        return "locked"
    if _verify_secret(code, row["code_hash"]):
        db.execute(
            "DELETE FROM email_challenges WHERE user_id = ? AND purpose = ?",
            (user_id, purpose),
        )
        return "ok"
    db.execute(
        "UPDATE email_challenges SET attempts = attempts + 1 WHERE user_id = ? AND purpose = ?",
        (user_id, purpose),
    )
    return "locked" if attempts + 1 >= EMAIL_CODE_MAX_ATTEMPTS else "invalid"


def _send_email_code(email: str, code: str, purpose: Literal["verify_email", "delete_account"]) -> None:
    action = "verify your TAP Fare email address" if purpose == "verify_email" else "confirm your TAP Fare account deletion"
    subject = "Your TAP Fare verification code" if purpose == "verify_email" else "Your TAP Fare account deletion code"
    body = (
        f"Use this one-time code to {action}: {code}\n\n"
        f"The code expires in {EMAIL_CODE_MINUTES} minutes and can only be used once. "
        "If you did not request this, ignore this message."
    )
    if not SMTP_HOST:
        if APP_MODE == "sandbox":
            AUTH_LOGGER.warning("Sandbox-only %s for %s: %s", purpose, email, code)
            return
        raise RuntimeError("Email delivery is not configured")
    if not SMTP_FROM:
        raise RuntimeError("SMTP_FROM is required when SMTP_HOST is configured")
    if bool(SMTP_USERNAME) != bool(SMTP_PASSWORD):
        raise RuntimeError("Configure both SMTP_USERNAME and SMTP_PASSWORD, or neither")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = SMTP_FROM
    message["To"] = email
    message.set_content(body)
    smtp_class = smtplib.SMTP_SSL if SMTP_USE_SSL else smtplib.SMTP
    smtp_kwargs = {"context": ssl.create_default_context()} if SMTP_USE_SSL else {}
    with smtp_class(SMTP_HOST, SMTP_PORT, timeout=10, **smtp_kwargs) as smtp:
        if not SMTP_USE_SSL and SMTP_STARTTLS:
            smtp.starttls(context=ssl.create_default_context())
        if SMTP_USERNAME:
            smtp.login(SMTP_USERNAME, SMTP_PASSWORD)
        smtp.send_message(message)


def _auth_rate_key(scope: str, request: Request, identity: str = "") -> str:
    client_ip = request.client.host if request.client else "unknown"
    secret = OPERATOR_API_KEY.encode("utf-8") or b"tapfare-local-rate-limit"
    raw = f"{scope}\0{client_ip}\0{identity.casefold()}".encode("utf-8")
    return hmac.new(secret, raw, hashlib.sha256).hexdigest()


def _assert_auth_not_limited(scope: str, request: Request, identity: str = "") -> str:
    key_hash = _auth_rate_key(scope, request, identity)
    with _connect() as db:
        cutoff = _db_timestamp(db, datetime.now(timezone.utc) - timedelta(minutes=AUTH_FAILURE_WINDOW_MINUTES))
        db.execute(
            "DELETE FROM auth_attempt_windows WHERE window_started_at <= ? AND "
            "(blocked_until IS NULL OR blocked_until <= ?)",
            (cutoff, _db_timestamp(db, datetime.now(timezone.utc))),
        )
        db.commit()
        row = db.execute(
            "SELECT blocked_until FROM auth_attempt_windows WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    if row and row["blocked_until"] and _timestamp_datetime(row["blocked_until"]) > datetime.now(timezone.utc):
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again later.")
    return key_hash


def _record_auth_failure(key_hash: str) -> bool:
    now = datetime.now(timezone.utc)
    with _connect() as db:
        db.execute("BEGIN" if db.postgres else "BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT failures, window_started_at FROM auth_attempt_windows WHERE key_hash = ?"
            + _lock_clause(db),
            (key_hash,),
        ).fetchone()
        if row is None or _timestamp_datetime(row["window_started_at"]) <= now - timedelta(minutes=AUTH_FAILURE_WINDOW_MINUTES):
            failures = 1
            window_started_at = now
        else:
            failures = int(row["failures"]) + 1
            window_started_at = _timestamp_datetime(row["window_started_at"])
        blocked_until = now + timedelta(minutes=AUTH_FAILURE_WINDOW_MINUTES) if failures >= AUTH_FAILURE_LIMIT else None
        db.execute(
            "INSERT INTO auth_attempt_windows (key_hash, failures, window_started_at, blocked_until) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (key_hash) DO UPDATE SET failures = excluded.failures, "
            "window_started_at = excluded.window_started_at, blocked_until = excluded.blocked_until",
            (
                key_hash,
                failures,
                _db_timestamp(db, window_started_at),
                _db_timestamp(db, blocked_until) if blocked_until else None,
            ),
        )
        db.commit()
    return failures >= AUTH_FAILURE_LIMIT


def _clear_auth_failures(key_hash: str) -> None:
    with _connect() as db:
        db.execute("DELETE FROM auth_attempt_windows WHERE key_hash = ?", (key_hash,))
        db.commit()


def _set_rider_cookie(response: Response, request: Request, token: str) -> None:
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    response.set_cookie(
        "rider_session",
        token,
        httponly=True,
        secure=request.url.scheme == "https" or forwarded_proto == "https",
        samesite="lax",
        max_age=RIDER_SESSION_DAYS * 24 * 60 * 60,
        path="/",
    )


def _rider_from_request(request: Request) -> dict[str, object] | None:
    token = request.cookies.get("rider_session", "")
    if not token:
        return None
    with _connect() as db:
        account = db.execute(
            "SELECT a.id, a.email, a.full_name, a.password_set FROM rider_sessions s "
            "JOIN rider_accounts a ON a.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ? AND s.created_at > ?",
            (
                _hash_session_token(token),
                _db_timestamp(db, datetime.now(timezone.utc)),
                _db_timestamp(db, datetime.now(timezone.utc) - timedelta(days=RIDER_SESSION_DAYS)),
            ),
        ).fetchone()
    if account is None:
        return None
    return {
        "id": account["id"],
        "email": account["email"],
        "full_name": account["full_name"],
        "has_password": bool(account["password_set"]),
    }


def require_rider(request: Request) -> dict[str, object]:
    user = _rider_from_request(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in to your rider account")
    return user


Rider = Depends(require_rider)


def _card_payload(card: Any, owner_name: str | None = None) -> dict[str, object]:
    return {
        "card_id": card["id"],
        "card_uid": card["id"],
        "card_number": card["card_number"],
        "owner_name": owner_name,
        "status": card["status"],
        "balance": _cents_to_money(card["balance_cents"]),
    }


def _create_card(
    db: DatabaseConnection,
    card_uid: str,
    secure_token_hash: str,
    claim_code_hash: str | None = None,
    user_id: str | None = None,
    card_number: str | None = None,
) -> str:
    card_number = card_number or _new_card_number()
    now = datetime.now(timezone.utc)
    db.execute(
        "INSERT INTO cards "
        "(id, card_number, user_id, claim_code_hash, secure_token_hash, status, balance_cents, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'active', 0, ?)",
        (card_uid, card_number, user_id, claim_code_hash, secure_token_hash, _db_timestamp(db, now)),
    )
    return card_number


def _insert_ledger_entry(
    db: DatabaseConnection,
    card_id: str,
    amount_cents: int,
    kind: str,
    idempotency_key: str,
    note: str,
    created_at: datetime | None = None,
) -> int:
    cursor = db.execute(
        "INSERT INTO ledger_entries (id, card_id, amount_cents, kind, idempotency_key, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (idempotency_key) DO NOTHING",
        (
            str(uuid.uuid4()),
            card_id,
            amount_cents,
            kind,
            idempotency_key,
            note,
            _db_timestamp(db, created_at or datetime.now(timezone.utc)),
        ),
    )
    return cursor.rowcount


def _lock_clause(db: DatabaseConnection) -> str:
    return " FOR UPDATE" if db.postgres else ""


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(ROOT / "static" / "favicon.ico", media_type="image/x-icon")


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/staff", include_in_schema=False)
def staff_portal() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/agent", include_in_schema=False)
def agent_portal() -> FileResponse:
    return FileResponse(ROOT / "static" / "agent.html")


@app.get("/privacy", include_in_schema=False)
def privacy_page() -> FileResponse:
    return FileResponse(ROOT / "static" / "privacy.html")


@app.get("/terms", include_in_schema=False)
def terms_page() -> FileResponse:
    return FileResponse(ROOT / "static" / "terms.html")


@app.get("/refunds", include_in_schema=False)
def refunds_page() -> FileResponse:
    return FileResponse(ROOT / "static" / "refunds.html")


@app.get("/cookies", include_in_schema=False)
def cookies_page() -> FileResponse:
    return FileResponse(ROOT / "static" / "cookies.html")


@app.get("/contact", include_in_schema=False)
def contact_page() -> FileResponse:
    return FileResponse(ROOT / "static" / "contact.html")


@app.get("/delete-account", include_in_schema=False)
def delete_account_page() -> FileResponse:
    return FileResponse(ROOT / "static" / "delete-account.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/auth/register", status_code=202)
def register_account(
    payload: RiderRegistration,
    request: Request,
    response: Response,
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    email = _normalize_email(payload.email)
    full_name = payload.full_name.strip()
    if not full_name:
        raise HTTPException(status_code=422, detail="Name cannot be blank")
    password_hash = _hash_secret(payload.password)
    now = datetime.now(timezone.utc)
    user_id = str(uuid.uuid4())
    code = ""
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(
                "INSERT INTO rider_accounts (id, email, full_name, password_hash, email_verified, "
                "terms_accepted_at, terms_version, privacy_acknowledged_at, privacy_version, age_confirmed_at, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    email,
                    full_name,
                    password_hash,
                    _db_timestamp(db, now),
                    TERMS_VERSION,
                    _db_timestamp(db, now),
                    PRIVACY_VERSION,
                    _db_timestamp(db, now),
                    _db_timestamp(db, now),
                ),
            )
        except (sqlite3.IntegrityError, psycopg.IntegrityError) as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="An account with this email already exists") from exc
        code = _issue_email_challenge(db, user_id, "verify_email")
        db.commit()
    try:
        _send_email_code(email, code, "verify_email")
    except (OSError, smtplib.SMTPException, RuntimeError) as exc:
        AUTH_LOGGER.exception("Could not send the account verification email")
        raise HTTPException(status_code=503, detail="Email verification is temporarily unavailable. Try again shortly.") from exc
    return {"verification_required": True, "email": email}


@app.post("/api/auth/resend-verification")
def resend_verification(payload: EmailAddressRequest, response: Response) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    email = _normalize_email(payload.email)
    code = None
    with _connect() as db:
        account = db.execute(
            "SELECT id, email_verified FROM rider_accounts WHERE email = ?",
            (email,),
        ).fetchone()
        if account and not account["email_verified"]:
            code = _issue_email_challenge(db, account["id"], "verify_email")
            db.commit()
    if code:
        try:
            _send_email_code(email, code, "verify_email")
        except (OSError, smtplib.SMTPException, RuntimeError) as exc:
            AUTH_LOGGER.exception("Could not resend the account verification email")
            raise HTTPException(status_code=503, detail="Email verification is temporarily unavailable. Try again shortly.") from exc
    return {"message": "If this account needs verification, a new code will be sent to its email address."}


@app.post("/api/auth/verify-email")
def verify_email(payload: EmailCodeRequest, request: Request, response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    email = _normalize_email(payload.email)
    failure = ""
    with _connect() as db:
        db.execute("BEGIN" if db.postgres else "BEGIN IMMEDIATE")
        account = db.execute(
            "SELECT id, email, full_name, email_verified FROM rider_accounts WHERE email = ?" + _lock_clause(db),
            (email,),
        ).fetchone()
        if account is None:
            failure = "invalid"
        elif account["email_verified"]:
            failure = "already"
        else:
            result = _consume_email_challenge(db, account["id"], "verify_email", payload.code)
            if result != "ok":
                failure = result
            else:
                now = datetime.now(timezone.utc)
                db.execute(
                    "UPDATE rider_accounts SET email_verified = 1, email_verified_at = ? WHERE id = ?",
                    (_db_timestamp(db, now), account["id"]),
                )
                token = _new_session(db, account["id"])
        db.commit()
    if failure:
        if failure == "locked":
            raise HTTPException(status_code=429, detail="Too many incorrect codes. Request a new code and try again.")
        raise HTTPException(status_code=400, detail="The verification code is invalid or expired. Request another code.")
    _set_rider_cookie(response, request, token)
    return {"user": {"id": account["id"], "email": account["email"], "full_name": account["full_name"]}}


@app.post("/api/auth/login")
def login_account(payload: RiderLogin, request: Request, response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    email = _normalize_email(payload.email)
    key_hash = _assert_auth_not_limited("rider", request, email)
    with _connect() as db:
        account = db.execute(
            "SELECT id, email, full_name, password_hash, email_verified FROM rider_accounts WHERE email = ?",
            (email,),
        ).fetchone()
        if account is None:
            _hash_secret(payload.password)
            account_valid = False
        else:
            account_valid = _verify_secret(payload.password, account["password_hash"])
        if not account_valid:
            failure = True
        elif not account["email_verified"]:
            pass
        else:
            token = _new_session(db, account["id"])
            db.commit()
    if not account_valid:
        blocked = _record_auth_failure(key_hash)
        raise HTTPException(status_code=429 if blocked else 401, detail="Invalid email or password")
    if not account["email_verified"]:
        raise HTTPException(status_code=403, detail="Verify your email address before signing in.")
    _clear_auth_failures(key_hash)
    _set_rider_cookie(response, request, token)
    return {
        "user": {
            "id": account["id"],
            "email": account["email"],
            "full_name": account["full_name"],
        }
    }


@app.get("/api/auth/google/config")
def google_auth_config(response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    return {"enabled": bool(GOOGLE_CLIENT_ID), "client_id": GOOGLE_CLIENT_ID}


@app.get("/api/auth/google/nonce")
def google_auth_nonce(request: Request, response: Response) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google sign-in is not configured")
    nonce = secrets.token_urlsafe(32)
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    response.set_cookie(
        "google_oauth_nonce",
        nonce,
        httponly=True,
        secure=request.url.scheme == "https" or forwarded_proto == "https",
        samesite="lax",
        max_age=600,
        path="/api/auth/google",
    )
    return {"nonce": nonce}


@app.post("/api/auth/google")
def login_with_google(
    payload: GoogleLoginRequest,
    request: Request,
    response: Response,
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google sign-in is not configured")
    nonce = request.cookies.get("google_oauth_nonce", "")
    if not nonce:
        raise HTTPException(status_code=401, detail="Start Google sign-in again")
    try:
        claims = verify_oauth2_token(
            payload.credential,
            GoogleAuthRequest(),
            audience=GOOGLE_CLIENT_ID,
        )
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Google credential is invalid or expired") from exc
    except GoogleAuthError as exc:
        raise HTTPException(status_code=503, detail="Could not verify the Google credential") from exc

    token_nonce = claims.get("nonce")
    if (
        not isinstance(token_nonce, str)
        or not nonce.isascii()
        or not token_nonce.isascii()
        or not hmac.compare_digest(token_nonce, nonce)
    ):
        raise HTTPException(status_code=401, detail="Google sign-in expired; try again")
    google_sub = claims.get("sub")
    email_claim = claims.get("email")
    if (
        not isinstance(google_sub, str)
        or not google_sub
        or not isinstance(email_claim, str)
        or claims.get("email_verified") is not True
    ):
        raise HTTPException(status_code=401, detail="Google must provide a verified email address")
    email = _normalize_email(email_claim)
    google_name = claims.get("name")
    full_name = str(google_name or email.split("@", 1)[0]).strip()[:120]
    if not full_name:
        full_name = email

    now = datetime.now(timezone.utc)
    try:
        with _connect() as db:
            db.execute("BEGIN IMMEDIATE")
            account = db.execute(
                "SELECT id, email, full_name, google_sub, terms_accepted_at FROM rider_accounts WHERE google_sub = ?"
                + _lock_clause(db),
                (google_sub,),
            ).fetchone()
            if account is None:
                account = db.execute(
                    "SELECT id, email, full_name, google_sub, terms_accepted_at FROM rider_accounts WHERE email = ?"
                    + _lock_clause(db),
                    (email,),
                ).fetchone()
                if account is not None:
                    if account["google_sub"] and account["google_sub"] != google_sub:
                        raise HTTPException(status_code=409, detail="This email is linked to a different Google account")
                else:
                    if not (payload.terms_accepted and payload.privacy_acknowledged and payload.age_confirmed):
                        raise HTTPException(status_code=400, detail="Accept the Terms, acknowledge the Privacy Policy, and confirm age eligibility to create an account.")
                    user_id = str(uuid.uuid4())
                    password_hash = _hash_secret(secrets.token_urlsafe(48))
                    db.execute(
                        "INSERT INTO rider_accounts "
                        "(id, email, full_name, password_hash, google_sub, password_set, email_verified, "
                        "email_verified_at, terms_accepted_at, terms_version, privacy_acknowledged_at, privacy_version, age_confirmed_at, created_at) "
                        "VALUES (?, ?, ?, ?, ?, 0, 1, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            user_id,
                            email,
                            full_name,
                            password_hash,
                            google_sub,
                            _db_timestamp(db, now),
                            _db_timestamp(db, now),
                            TERMS_VERSION,
                            _db_timestamp(db, now),
                            PRIVACY_VERSION,
                            _db_timestamp(db, now),
                            _db_timestamp(db, now),
                        ),
                    )
                    account = {
                        "id": user_id,
                        "email": email,
                        "full_name": full_name,
                        "google_sub": google_sub,
                        "terms_accepted_at": now,
                    }
            if account["terms_accepted_at"] is None and not (
                payload.terms_accepted and payload.privacy_acknowledged and payload.age_confirmed
            ):
                raise HTTPException(status_code=400, detail="Accept the Terms, acknowledge the Privacy Policy, and confirm age eligibility to continue.")
            db.execute(
                "UPDATE rider_accounts SET google_sub = ?, email_verified = 1, "
                "email_verified_at = COALESCE(email_verified_at, ?), "
                "terms_accepted_at = COALESCE(terms_accepted_at, ?), "
                "terms_version = COALESCE(terms_version, ?), "
                "privacy_acknowledged_at = COALESCE(privacy_acknowledged_at, ?), "
                "privacy_version = COALESCE(privacy_version, ?), age_confirmed_at = COALESCE(age_confirmed_at, ?) "
                "WHERE id = ?",
                (
                    google_sub,
                    _db_timestamp(db, now),
                    _db_timestamp(db, now),
                    TERMS_VERSION,
                    _db_timestamp(db, now),
                    PRIVACY_VERSION,
                    _db_timestamp(db, now),
                    account["id"],
                ),
            )
            token = _new_session(db, account["id"])
            db.commit()
    except (sqlite3.IntegrityError, psycopg.IntegrityError) as exc:
        raise HTTPException(status_code=409, detail="Could not link this Google account") from exc

    response.delete_cookie(
        "google_oauth_nonce",
        path="/api/auth/google",
        httponly=True,
        secure=request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https",
        samesite="lax",
    )
    _set_rider_cookie(response, request, token)
    return {
        "user": {
            "id": account["id"],
            "email": account["email"],
            "full_name": account["full_name"],
        }
    }


@app.post("/api/auth/logout")
def logout_account(request: Request, response: Response) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    token = request.cookies.get("rider_session")
    if token:
        with _connect() as db:
            db.execute("DELETE FROM rider_sessions WHERE token_hash = ?", (_hash_session_token(token),))
            db.commit()
    response.delete_cookie(
        "rider_session",
        path="/",
        httponly=True,
        secure=request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https",
        samesite="lax",
    )
    return {"status": "signed out"}


@app.get("/api/auth/session")
def rider_session_status(request: Request, response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    user = _rider_from_request(request)
    return {"authenticated": user is not None, "user": user}


@app.post("/api/auth/password")
def change_password(payload: PasswordChange, user: dict[str, object] = Rider) -> dict[str, str]:
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        account = db.execute(
            "SELECT id, password_hash, password_set FROM rider_accounts WHERE id = ?"
            + _lock_clause(db),
            (user["id"],),
        ).fetchone()
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        if account["password_set"] and not (
            payload.current_password
            and _verify_secret(payload.current_password, account["password_hash"])
        ):
            raise HTTPException(status_code=401, detail="Current password is incorrect")
        db.execute(
            "UPDATE rider_accounts SET password_hash = ?, password_set = 1 WHERE id = ?",
            (_hash_secret(payload.new_password), user["id"]),
        )
        db.commit()
    return {"status": "password updated"}


@app.post("/api/account/deletion-code")
def send_account_deletion_code(response: Response, user: dict[str, object] = Rider) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    with _connect() as db:
        account = db.execute(
            "SELECT email, password_set FROM rider_accounts WHERE id = ?",
            (user["id"],),
        ).fetchone()
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        if account["password_set"]:
            raise HTTPException(status_code=409, detail="Use your current password to confirm account deletion")
        code = _issue_email_challenge(db, user["id"], "delete_account")
        db.commit()
    try:
        _send_email_code(account["email"], code, "delete_account")
    except (OSError, smtplib.SMTPException, RuntimeError) as exc:
        AUTH_LOGGER.exception("Could not send the account deletion verification email")
        raise HTTPException(status_code=503, detail="Email verification is temporarily unavailable. Try again shortly.") from exc
    return {"message": "A deletion confirmation code was sent to your verified email address."}


@app.delete("/api/account")
def delete_rider_account(
    payload: AccountDeleteRequest,
    request: Request,
    response: Response,
    user: dict[str, object] = Rider,
) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    failure = ""
    token = request.cookies.get("rider_session", "")
    with _connect() as db:
        db.execute("BEGIN" if db.postgres else "BEGIN IMMEDIATE")
        account = db.execute(
            "SELECT id, password_hash, password_set FROM rider_accounts WHERE id = ?" + _lock_clause(db),
            (user["id"],),
        ).fetchone()
        if account is None:
            failure = "missing"
        elif db.execute(
            "SELECT 1 FROM cards WHERE user_id = ? AND balance_cents > 0 LIMIT 1",
            (account["id"],),
        ).fetchone():
            failure = "balance"
        elif account["password_set"]:
            if not payload.current_password or not _verify_secret(payload.current_password, account["password_hash"]):
                failure = "password"
        else:
            challenge_result = _consume_email_challenge(
                db,
                account["id"],
                "delete_account",
                payload.email_code or "",
            )
            if challenge_result != "ok":
                failure = "code_locked" if challenge_result == "locked" else "code"
        if not failure:
            linked_cards = db.execute("SELECT id FROM cards WHERE user_id = ?", (account["id"],)).fetchall()
            for linked_card in linked_cards:
                card_id = linked_card["id"]
                db.execute("DELETE FROM trips WHERE card_id = ?", (card_id,))
                db.execute("DELETE FROM tap_events WHERE card_id = ?", (card_id,))
                db.execute("DELETE FROM card_trips WHERE card_id = ?", (card_id,))
                db.execute("DELETE FROM ledger_entries WHERE card_id = ?", (card_id,))
                db.execute("UPDATE cards SET replaced_by_card_id = NULL WHERE replaced_by_card_id = ?", (card_id,))
                db.execute("DELETE FROM cards WHERE id = ?", (card_id,))
            db.execute("DELETE FROM rider_sessions WHERE user_id = ?", (account["id"],))
            db.execute("DELETE FROM rider_accounts WHERE id = ?", (account["id"],))
        db.commit()
    if failure == "missing":
        raise HTTPException(status_code=404, detail="Account not found")
    if failure == "password":
        raise HTTPException(status_code=401, detail="Current password is incorrect")
    if failure == "balance":
        raise HTTPException(
            status_code=409,
            detail=(
                "Account deletion is blocked while a linked fare card has a balance above ₱0. "
                "Use the remaining balance or contact jimrudrojas060060@gmail.com to request a refund or cash-out before deleting your account."
            ),
        )
    if failure == "code_locked":
        raise HTTPException(status_code=429, detail="Too many incorrect codes. Request a new code and try again.")
    if failure == "code":
        raise HTTPException(status_code=400, detail="The deletion code is invalid or expired. Request another code.")
    response.delete_cookie(
        "rider_session",
        path="/",
        httponly=True,
        secure=request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https",
        samesite="lax",
    )
    return {"status": "account and linked data deleted"}


@app.get("/api/operator/cards", dependencies=[Operator])
def list_card_inventory(
    response: Response,
    status: Literal["unclaimed", "claimed", "frozen", "replaced", "all"] = "unclaimed",
    search: str = Query(default="", max_length=80),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    filters: list[str] = []
    params: list[object] = []
    if status == "unclaimed":
        filters.append("c.status = 'active' AND c.user_id IS NULL AND c.legacy_owner_name IS NULL")
    elif status == "claimed":
        filters.append(
            "c.status = 'active' AND (c.user_id IS NOT NULL OR c.legacy_owner_name IS NOT NULL)"
        )
    elif status in {"frozen", "replaced"}:
        filters.append("c.status = ?")
        params.append(status)
    if search.strip():
        raw = search.strip().lower()
        term = f"%{raw}%"
        filters.append("(LOWER(c.id) LIKE ? OR c.card_number LIKE ? OR c.card_number LIKE ?)")
        params.extend([term, term, f"%{_clean_card_number(raw)}%"])
    where_clause = f" WHERE {' AND '.join(filters)}" if filters else ""
    with _connect() as db:
        total = db.execute(
            "SELECT COUNT(*) AS total FROM cards c" + where_clause,
            tuple(params),
        ).fetchone()["total"]
        rows = db.execute(
            "SELECT c.id, c.card_number, c.status, c.balance_cents, c.created_at, c.claimed_at, "
            "c.replaced_by_card_id, c.claim_code_hash, "
            "COALESCE(a.full_name, c.legacy_owner_name) AS owner_name "
            "FROM cards c LEFT JOIN rider_accounts a ON a.id = c.user_id"
            + where_clause
            + " ORDER BY c.created_at DESC, c.id DESC LIMIT ? OFFSET ?",
            tuple(params + [limit, offset]),
        ).fetchall()
    return {
        "cards": [
            {
                "card_id": row["id"],
                "card_number": row["card_number"],
                "status": row["status"],
                "owner_name": row["owner_name"],
                "balance": _cents_to_money(row["balance_cents"]),
                "created_at": row["created_at"],
                "claimed_at": row["claimed_at"],
                "replaced_by_card_id": row["replaced_by_card_id"],
                "claim_code_ready": row["claim_code_hash"] is not None,
            }
            for row in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@app.post("/api/operator/cards", dependencies=[Operator], status_code=201)
def issue_card(payload: CardIssue) -> dict[str, object]:
    card_uid = _normalize_card_uid(payload.card_uid)
    secure_token = _new_secure_token()
    claim_code = f"{secrets.randbelow(900_000) + 100_000:06d}"
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM cards WHERE id = ?", (card_uid,)).fetchone():
            raise HTTPException(status_code=409, detail="This card UID is already registered")
        card_number = _create_card(
            db,
            card_uid,
            _hash_secret(secure_token),
            claim_code_hash=_hash_secret(claim_code),
        )
        db.commit()
    return {
        "card_id": card_uid,
        "card_uid": card_uid,
        "card_number": card_number,
        "secure_token": secure_token,
        "claim_code": claim_code,
        "status": "active",
        "balance": "0.00",
    }


@app.post("/api/operator/cards/batch", dependencies=[Operator], status_code=201)
def issue_card_batch(payload: CardBatchRequest) -> dict[str, object]:
    card_uids = [_normalize_card_uid(value) for value in payload.card_uids]
    if len(set(card_uids)) != len(card_uids):
        raise HTTPException(status_code=422, detail="Card UIDs must be unique within a batch")
    prepared = [
        (card_uid, _new_secure_token(), f"{secrets.randbelow(900_000) + 100_000:06d}")
        for card_uid in card_uids
    ]
    cards: list[dict[str, object]] = []
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for card_uid, secure_token, claim_code in prepared:
            if db.execute("SELECT 1 FROM cards WHERE id = ?", (card_uid,)).fetchone():
                raise HTTPException(status_code=409, detail=f"Card {card_uid} is already registered")
            card_number = _create_card(
                db,
                card_uid,
                _hash_secret(secure_token),
                claim_code_hash=_hash_secret(claim_code),
            )
            cards.append(
                {
                    "card_id": card_uid,
                    "card_uid": card_uid,
                    "card_number": card_number,
                    "secure_token": secure_token,
                    "claim_code": claim_code,
                    "status": "active",
                    "balance": "0.00",
                }
            )
        db.commit()
    return {"count": len(cards), "cards": cards}


@app.post("/api/operator/cards/{card_id}/claim-code", dependencies=[Operator])
def reset_card_claim_code(card_id: str) -> dict[str, str]:
    claim_code = f"{secrets.randbelow(900_000) + 100_000:06d}"
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        card = _find_card(db, card_id, lock=True)
        if card is None:
            raise HTTPException(status_code=404, detail="Card not found")
        if card["user_id"] is not None or card["status"] != "active":
            raise HTTPException(status_code=409, detail="Only active, unclaimed cards can receive a new claim code")
        db.execute(
            "UPDATE cards SET claim_code_hash = ?, claim_attempts = 0 WHERE id = ?",
            (_hash_secret(claim_code), card["id"]),
        )
        db.commit()
    return {
        "card_id": card["id"],
        "card_uid": card["id"],
        "card_number": card["card_number"],
        "claim_code": claim_code,
        "status": card["status"],
        "balance": _cents_to_money(card["balance_cents"]),
    }


@app.post("/api/cards/claim")
def claim_card(payload: CardClaim, user: dict[str, str] = Rider) -> dict[str, object]:
    card_number = _clean_card_number(payload.card_number)
    if not CARD_NUMBER_PATTERN.fullmatch(card_number):
        raise HTTPException(status_code=422, detail="Enter the card ID printed on the card, like SC-2C5B-GDC4")
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        card = db.execute(
            "SELECT * FROM cards WHERE card_number = ?" + _lock_clause(db),
            (card_number,),
        ).fetchone()
        if card is None:
            raise HTTPException(status_code=404, detail="Card not found")
        card_id = card["id"]
        if card["status"] != "active":
            raise HTTPException(status_code=409, detail="This card is not active")
        if card["user_id"] is not None:
            raise HTTPException(status_code=409, detail="This card is already linked to an account")
        if card["claim_code_hash"] is None:
            raise HTTPException(status_code=409, detail="Ask the operator to issue a claim code for this card")
        if card["claim_attempts"] >= 5:
            raise HTTPException(status_code=429, detail="Too many incorrect claim codes; ask the operator for a new code")
        if not _verify_secret(payload.claim_code, card["claim_code_hash"]):
            attempts = card["claim_attempts"] + 1
            db.execute("UPDATE cards SET claim_attempts = ? WHERE id = ?", (attempts, card_id))
            db.commit()
            if attempts >= 5:
                raise HTTPException(status_code=429, detail="Card locked after five incorrect claim codes")
            raise HTTPException(status_code=401, detail="Incorrect claim code")
        now = _db_timestamp(db, datetime.now(timezone.utc))
        db.execute(
            "UPDATE cards SET user_id = ?, claim_code_hash = NULL, claim_attempts = 0, claimed_at = ? "
            "WHERE id = ?",
            (user["id"], now, card_id),
        )
        db.commit()
        claimed = db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    return {"card": _card_payload(claimed, user["full_name"])}


@app.get("/api/cards/mine")
def list_my_cards(response: Response, user: dict[str, str] = Rider) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    with _connect() as db:
        cards = db.execute(
            "SELECT * FROM cards WHERE user_id = ? ORDER BY created_at DESC",
            (user["id"],),
        ).fetchall()
        result_cards: list[dict[str, object]] = []
        for card in cards:
            payload = _card_payload(card, user["full_name"])
            entries = db.execute(
                "SELECT amount_cents, kind, note, created_at FROM ledger_entries "
                "WHERE card_id = ? ORDER BY created_at DESC LIMIT 10",
                (card["id"],),
            ).fetchall()
            payload["recent_activity"] = [
                {
                    "amount": _cents_to_money(entry["amount_cents"]),
                    "kind": entry["kind"],
                    "note": entry["note"],
                    "created_at": entry["created_at"],
                }
                for entry in entries
            ]
            result_cards.append(payload)
    return {"user": user, "cards": result_cards}


@app.get("/api/cards/activity")
def list_my_activity(
    response: Response,
    user: dict[str, object] = Rider,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    with _connect() as db:
        total = db.execute(
            "SELECT COUNT(*) AS total FROM ledger_entries l "
            "JOIN cards c ON c.id = l.card_id WHERE c.user_id = ?",
            (user["id"],),
        ).fetchone()["total"]
        rows = db.execute(
            "SELECT COALESCE(c.card_number, l.card_id) AS card_id, "
            "l.amount_cents, l.kind, l.note, l.idempotency_key AS reference_id, l.created_at "
            "FROM ledger_entries l JOIN cards c ON c.id = l.card_id "
            "WHERE c.user_id = ? ORDER BY l.created_at DESC, l.id DESC LIMIT ? OFFSET ?",
            (user["id"], limit, offset),
        ).fetchall()
    return {
        "entries": [
            {
                "card_id": row["card_id"],
                "amount": _cents_to_money(row["amount_cents"]),
                "kind": row["kind"],
                "note": row["note"],
                "reference_id": row["reference_id"],
                "created_at": row["created_at"],
            }
            for row in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@app.post("/api/cards/{card_id}/freeze")
def toggle_card_freeze(card_id: str, user: dict[str, str] = Rider) -> dict[str, object]:
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        card = db.execute(
            "SELECT * FROM cards WHERE id = ? AND user_id = ?" + _lock_clause(db),
            (card_id, user["id"]),
        ).fetchone()
        if card is None:
            raise HTTPException(status_code=404, detail="Card not found")
        if card["status"] == "replaced":
            raise HTTPException(status_code=409, detail="Replaced cards cannot be changed")
        status = "frozen" if card["status"] == "active" else "active"
        db.execute("UPDATE cards SET status = ? WHERE id = ?", (status, card_id))
        db.commit()
        updated = db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    return _card_payload(updated, user["full_name"])


@app.post("/api/cards/{card_id}/reissue")
def reissue_card(card_id: str, payload: CardReissue, user: dict[str, str] = Rider) -> dict[str, object]:
    new_card_id = _normalize_card_uid(payload.card_uid)
    secure_token = _new_secure_token()
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old_card = db.execute(
            "SELECT * FROM cards WHERE id = ? AND user_id = ?" + _lock_clause(db),
            (card_id, user["id"]),
        ).fetchone()
        if old_card is None:
            raise HTTPException(status_code=404, detail="Card not found")
        if old_card["status"] == "replaced":
            raise HTTPException(status_code=409, detail="This card has already been replaced")
        if new_card_id == card_id:
            raise HTTPException(status_code=422, detail="The replacement card must be a different card")
        if db.execute("SELECT 1 FROM cards WHERE id = ?", (new_card_id,)).fetchone():
            raise HTTPException(status_code=409, detail="This card UID is already registered")
        _create_card(db, new_card_id, _hash_secret(secure_token), user_id=user["id"])
        balance = old_card["balance_cents"]
        db.execute("UPDATE cards SET balance_cents = ? WHERE id = ?", (balance, new_card_id))
        reissue_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        _insert_ledger_entry(
            db,
            card_id,
            -balance,
            "transfer_out",
            f"reissue:{reissue_id}:out",
            f"Balance moved to {new_card_id}",
            now,
        )
        _insert_ledger_entry(
            db,
            new_card_id,
            balance,
            "transfer_in",
            f"reissue:{reissue_id}:in",
            f"Balance moved from {card_id}",
            now,
        )
        db.execute(
            "UPDATE cards SET balance_cents = 0, status = 'replaced', "
            "replaced_by_card_id = ? WHERE id = ?",
            (new_card_id, card_id),
        )
        db.commit()
        new_card = db.execute("SELECT * FROM cards WHERE id = ?", (new_card_id,)).fetchone()
    result = _card_payload(new_card, user["full_name"])
    result["secure_token"] = secure_token
    result["replaced_card_id"] = card_id
    return result


@app.post("/api/cashier/topup", dependencies=[Operator])
def topup_card(payload: TopupRequest) -> dict[str, object]:
    amount = _money_to_cents(payload.amount)
    if amount <= 0:
        raise HTTPException(status_code=422, detail="Top-up amount must be greater than zero")
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        card = _find_card(db, payload.card_id, lock=True)
        if card is None:
            raise HTTPException(status_code=404, detail="Active card not found")
        existing = db.execute(
            "SELECT card_id, amount_cents, kind, note FROM ledger_entries WHERE idempotency_key = ?",
            (str(payload.idempotency_key),),
        ).fetchone()
        note = f"{payload.payment_method} top-up by {payload.cashier_name.strip()}"
        if existing is not None:
            if (
                existing["card_id"] != card["id"]
                or existing["amount_cents"] != amount
                or existing["kind"] != "load"
                or existing["note"] != note
            ):
                raise HTTPException(status_code=409, detail="Idempotency key was already used for a different load")
            db.commit()
            return {
                "card_id": card["id"],
                "card_number": card["card_number"],
                "balance": _cents_to_money(card["balance_cents"]),
                "duplicate": True,
            }
        if card["status"] != "active":
            raise HTTPException(status_code=404, detail="Active card not found")
        if card["balance_cents"] + amount > MAX_CARD_BALANCE_CENTAVOS:
            raise HTTPException(status_code=422, detail="Card balance cannot exceed ₱5,000.00")
        inserted = _insert_ledger_entry(
            db,
            card["id"],
            amount,
            "load",
            str(payload.idempotency_key),
            note,
        )
        if not inserted:
            raise HTTPException(status_code=409, detail="Idempotency key was used by another request")
        db.execute("UPDATE cards SET balance_cents = balance_cents + ? WHERE id = ?", (amount, card["id"]))
        db.commit()
        updated = db.execute("SELECT * FROM cards WHERE id = ?", (card["id"],)).fetchone()
    return {
        "card_id": card["id"],
        "card_number": card["card_number"],
        "balance": _cents_to_money(updated["balance_cents"]),
        "topup_amount": _cents_to_money(amount),
    }


@app.post("/api/cashier/refund", dependencies=[Operator])
def refund_card_balance(payload: RefundRequest) -> dict[str, object]:
    amount_cents = _money_to_cents(payload.amount)
    fee_cents = _money_to_cents(payload.fee_amount)
    if amount_cents <= 0:
        raise HTTPException(status_code=422, detail="Refund amount must be greater than zero")
    if fee_cents > amount_cents:
        raise HTTPException(status_code=422, detail="Refund fees cannot exceed the balance being returned")
    reason_labels = {
        "unused_balance": "Unused balance within the refund window",
        "account_closure": "Account closure",
        "verified_duplicate_or_error": "Verified duplicate or erroneous charge/tap",
        "verified_system_error": "Verified system error",
    }
    reason_text = reason_labels[payload.reason]
    payout_cents = amount_cents - fee_cents
    note = (
        f"Verified manual refund/cash-out via {payload.payment_method}; "
        f"payout={_cents_to_money(payout_cents)}; fee={_cents_to_money(fee_cents)}; "
        f"reason={reason_text}; operator={payload.cashier_name.strip()}"
    )
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        card = _find_card(db, payload.card_id, lock=True)
        if card is None:
            raise HTTPException(status_code=404, detail="Card not found")
        existing = db.execute(
            "SELECT card_id, amount_cents, kind, note FROM ledger_entries WHERE idempotency_key = ?",
            (str(payload.idempotency_key),),
        ).fetchone()
        if existing is not None:
            if (
                existing["card_id"] != card["id"]
                or existing["amount_cents"] != -amount_cents
                or existing["kind"] != "refund"
                or existing["note"] != note
            ):
                raise HTTPException(status_code=409, detail="Idempotency key was already used for a different refund")
            current = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["id"],)).fetchone()
            db.commit()
            return {
                "status": "already_recorded",
                "card_id": card["id"],
                "card_number": card["card_number"],
                "balance_debited": _cents_to_money(amount_cents),
                "fee_amount": _cents_to_money(fee_cents),
                "payout_amount": _cents_to_money(payout_cents),
                "balance": _cents_to_money(current["balance_cents"]),
            }
        if card["balance_cents"] < amount_cents:
            raise HTTPException(status_code=409, detail="Refund amount exceeds the card's remaining balance")
        inserted = _insert_ledger_entry(
            db,
            card["id"],
            -amount_cents,
            "refund",
            str(payload.idempotency_key),
            note,
        )
        if not inserted:
            raise HTTPException(status_code=409, detail="Idempotency key was used by another request")
        updated_count = db.execute(
            "UPDATE cards SET balance_cents = balance_cents - ? WHERE id = ? AND balance_cents >= ?",
            (amount_cents, card["id"], amount_cents),
        ).rowcount
        if not updated_count:
            raise HTTPException(status_code=409, detail="Card balance changed. Review the balance and retry.")
        updated = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["id"],)).fetchone()
        db.commit()
    return {
        "status": "refund_recorded",
        "card_id": card["id"],
        "card_number": card["card_number"],
        "balance_debited": _cents_to_money(amount_cents),
        "fee_amount": _cents_to_money(fee_cents),
        "payout_amount": _cents_to_money(payout_cents),
        "balance": _cents_to_money(updated["balance_cents"]),
    }


def _agent_row(db: DatabaseConnection, agent_id: str) -> Any:
    return db.execute("SELECT * FROM reload_agents WHERE agent_id = ?", (agent_id,)).fetchone()


def _agent_payload(row: Any) -> dict[str, object]:
    return {
        "agent_id": row["agent_id"],
        "store_name": row["store_name"],
        "location_name": row["location_name"],
        "discount_rate": f"{Decimal(str(row['discount_rate'])):.4f}",
        "load_quota": _cents_to_money(row["load_quota_cents"]),
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"],
    }


@app.post("/agents", dependencies=[Operator], status_code=201)
def create_reload_agent(payload: ReloadAgentCreate) -> dict[str, object]:
    agent_id = payload.agent_id.strip()
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if _agent_row(db, agent_id) is not None:
            raise HTTPException(status_code=409, detail="Reload agent already exists")
        db.execute(
            "INSERT INTO reload_agents "
            "(agent_id, store_name, location_name, discount_rate, load_quota_cents, is_active, pin_hash, created_at) "
            "VALUES (?, ?, ?, ?, 0, 1, ?, ?)",
            (
                agent_id,
                payload.store_name.strip(),
                payload.location_name.strip(),
                payload.discount_rate if db.postgres else str(payload.discount_rate),
                _hash_secret(payload.pin) if payload.pin else "",
                _db_timestamp(db, datetime.now(timezone.utc)),
            ),
        )
        db.commit()
        row = _agent_row(db, agent_id)
    return {"status": "created", **_agent_payload(row)}


@app.post("/agents/{agent_id}/pin", dependencies=[Operator])
def reset_agent_pin(agent_id: str, payload: AgentPinReset) -> dict[str, str]:
    agent_id = agent_id.strip()
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if _agent_row(db, agent_id) is None:
            raise HTTPException(status_code=404, detail="Reload agent not found")
        db.execute(
            "UPDATE reload_agents SET pin_hash = ? WHERE agent_id = ?",
            (_hash_secret(payload.pin), agent_id),
        )
        db.commit()
    return {"status": "pin_updated", "agent_id": agent_id}


@app.post("/agents/login")
def agent_login(payload: AgentLoginRequest, request: Request) -> dict[str, object]:
    agent_id = payload.agent_id.strip()
    key_hash = _assert_auth_not_limited("agent", request, agent_id)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=AGENT_SESSION_HOURS)
    with _connect() as db:
        agent = _agent_row(db, agent_id)
        pin_valid = _verify_secret(payload.pin, agent["pin_hash"] if agent and agent["pin_hash"] else DUMMY_LOGIN_HASH)
        if agent is None or not agent["is_active"] or not agent["pin_hash"] or not pin_valid:
            valid_agent = False
        else:
            valid_agent = True
        if valid_agent:
            token = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO agent_sessions (token_hash, agent_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
                (_hash_session_token(token), agent_id, _db_timestamp(db, expires_at), _db_timestamp(db, now)),
            )
            db.commit()
    if not valid_agent:
        blocked = _record_auth_failure(key_hash)
        raise HTTPException(status_code=429 if blocked else 401, detail="Invalid agent ID or PIN")
    _clear_auth_failures(key_hash)
    return {
        "access_token": token,
        "agent_id": agent["agent_id"],
        "store_name": agent["store_name"],
        "location_name": agent["location_name"],
        "load_quota": _cents_to_money(agent["load_quota_cents"]),
        "expires_at": expires_at.replace(microsecond=0).isoformat(),
    }


@app.post("/agents/logout")
def agent_logout(authorization: str | None = Header(default=None)) -> dict[str, str]:
    if authorization and authorization.startswith("Bearer "):
        token = authorization.removeprefix("Bearer ").strip()
        if token:
            with _connect() as db:
                db.execute("DELETE FROM agent_sessions WHERE token_hash = ?", (_hash_session_token(token),))
                db.commit()
    return {"status": "logged_out"}


@app.get("/agents/me")
def agent_me(agent_id: str = Agent) -> dict[str, object]:
    with _connect() as db:
        agent = _agent_row(db, agent_id)
    if agent is None:
        raise HTTPException(status_code=401, detail="Session expired or agent disabled")
    return {
        "agent_id": agent["agent_id"],
        "store_name": agent["store_name"],
        "location_name": agent["location_name"],
        "load_quota": _cents_to_money(agent["load_quota_cents"]),
        "is_active": bool(agent["is_active"]),
    }


@app.get("/agents/me/activity")
def agent_activity(
    limit: int = Query(default=30, ge=1, le=100),
    agent_id: str = Agent,
) -> list[dict[str, object]]:
    note = f"Agent top-up by {agent_id}"
    with _connect() as db:
        rows = db.execute(
            "SELECT c.card_number, l.amount_cents, l.idempotency_key, l.created_at "
            "FROM ledger_entries l JOIN cards c ON c.id = l.card_id "
            "WHERE l.kind = 'load' AND l.note = ? "
            "ORDER BY l.created_at DESC LIMIT ?",
            (note, limit),
        ).fetchall()
    return [
        {
            "card_number": row["card_number"] or "",
            "amount": _cents_to_money(row["amount_cents"]),
            "reference_id": row["idempotency_key"],
            "created_at": (
                row["created_at"].isoformat()
                if isinstance(row["created_at"], datetime)
                else row["created_at"]
            ),
        }
        for row in rows
    ]


@app.get("/agents", dependencies=[Operator])
def list_reload_agents() -> list[dict[str, object]]:
    with _connect() as db:
        rows = db.execute("SELECT * FROM reload_agents ORDER BY store_name, agent_id").fetchall()
    return [_agent_payload(row) for row in rows]


@app.post("/agents/float", dependencies=[Operator])
def add_agent_float(payload: FloatPurchaseRequest) -> dict[str, object]:
    face_value_cents = _money_to_cents(payload.face_value)
    if face_value_cents <= 0:
        raise HTTPException(status_code=422, detail="Float face value must be greater than zero")
    reference_id = payload.reference_id.strip()
    agent_id = payload.agent_id.strip()
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        agent = _agent_row(db, agent_id)
        if agent is None or not agent["is_active"]:
            raise HTTPException(status_code=404, detail="Reload agent not found or inactive")
        discount_rate = Decimal(str(agent["discount_rate"]))
        discount_cents = int(
            (Decimal(face_value_cents) * discount_rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        amount_paid_cents = face_value_cents - discount_cents
        inserted = db.execute(
            "INSERT INTO agent_float_purchases "
            "(purchase_id, reference_id, agent_id, face_value_cents, amount_paid_cents, discount_earned_cents, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (reference_id) DO NOTHING",
            (
                str(uuid.uuid4()),
                reference_id,
                agent_id,
                face_value_cents,
                amount_paid_cents,
                discount_cents,
                _db_timestamp(db, datetime.now(timezone.utc)),
            ),
        ).rowcount
        if not inserted:
            current = _agent_row(db, agent_id)
            db.commit()
            return {
                "status": "already_recorded",
                "reference_id": reference_id,
                "agent_id": agent_id,
                "load_quota": _cents_to_money(current["load_quota_cents"]),
            }
        db.execute(
            "UPDATE reload_agents SET load_quota_cents = load_quota_cents + ? WHERE agent_id = ?",
            (face_value_cents, agent_id),
        )
        new_quota = _agent_row(db, agent_id)["load_quota_cents"]
        db.commit()
    return {
        "status": "float_added",
        "reference_id": reference_id,
        "agent_id": agent_id,
        "face_value": _cents_to_money(face_value_cents),
        "amount_paid": _cents_to_money(amount_paid_cents),
        "store_profit": _cents_to_money(discount_cents),
        "load_quota": _cents_to_money(new_quota),
    }


@app.post("/cards/topup")
def agent_topup_card(payload: ScopedTopUpRequest, agent_id: str = Agent) -> dict[str, object]:
    amount = _money_to_cents(payload.amount)
    if amount <= 0:
        raise HTTPException(status_code=422, detail="Load amount must be greater than zero")
    reference_id = payload.reference_id.strip()
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        card = _find_card(db, payload.card_id, lock=True)
        if card is None:
            raise HTTPException(status_code=404, detail="Card not found")
        note = f"Agent top-up by {agent_id}"
        existing = db.execute(
            "SELECT card_id, amount_cents, kind, note FROM ledger_entries WHERE idempotency_key = ?",
            (reference_id,),
        ).fetchone()
        if existing is not None:
            if (
                existing["card_id"] != card["id"]
                or existing["amount_cents"] != amount
                or existing["kind"] != "load"
                or existing["note"] != note
            ):
                raise HTTPException(status_code=409, detail="Reference ID was already used for a different load")
            current_agent = _agent_row(db, agent_id)
            db.commit()
            return {
                "status": "already_credited",
                "reference_id": reference_id,
                "agent_id": agent_id,
                "card_id": card["id"],
                "card_number": card["card_number"],
                "amount": _cents_to_money(amount),
                "balance": _cents_to_money(card["balance_cents"]),
                "remaining_quota": _cents_to_money(current_agent["load_quota_cents"]),
            }
        if card["status"] != "active":
            raise HTTPException(status_code=404, detail="Card not found")
        if card["balance_cents"] + amount > MAX_CARD_BALANCE_CENTAVOS:
            raise HTTPException(status_code=422, detail="Card balance cannot exceed ₱5,000.00")
        agent = _agent_row(db, agent_id)
        if agent is None or not agent["is_active"]:
            raise HTTPException(status_code=404, detail="Reload agent not found or inactive")
        deducted = db.execute(
            "UPDATE reload_agents SET load_quota_cents = load_quota_cents - ? "
            "WHERE agent_id = ? AND is_active = 1 AND load_quota_cents >= ?",
            (amount, agent_id, amount),
        ).rowcount
        if not deducted:
            raise HTTPException(status_code=409, detail="Insufficient store load quota")
        new_quota = _agent_row(db, agent_id)["load_quota_cents"]
        inserted = _insert_ledger_entry(db, card["id"], amount, "load", reference_id, note)
        if not inserted:
            raise HTTPException(status_code=409, detail="Reference ID was used by another request")
        db.execute("UPDATE cards SET balance_cents = balance_cents + ? WHERE id = ?", (amount, card["id"]))
        db.commit()
        updated = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["id"],)).fetchone()
    return {
        "status": "credited",
        "reference_id": reference_id,
        "agent_id": agent_id,
        "card_id": card["id"],
        "card_number": card["card_number"],
        "amount": _cents_to_money(amount),
        "balance": _cents_to_money(updated["balance_cents"]),
        "remaining_quota": _cents_to_money(new_quota),
    }


TRANSIT_LIVE_TTL_SECONDS = 90


@app.post("/api/transit/location", dependencies=[Operator])
def publish_transit_location(payload: TransitPosition) -> dict[str, object]:
    bus_id = payload.bus_id.strip().upper()
    now = int(datetime.now(timezone.utc).timestamp())
    with _connect() as db:
        vehicle = db.execute("SELECT plate_number FROM vehicles WHERE plate_number = ?", (bus_id,)).fetchone()
        if vehicle is None:
            raise HTTPException(status_code=404, detail="Select a registered bus first")
        db.execute("DELETE FROM transit_live_positions WHERE updated_at < ?", (now - TRANSIT_LIVE_TTL_SECONDS,))
        db.execute(
            "INSERT INTO transit_live_positions (bus_id, lat, lng, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(bus_id) DO UPDATE SET lat = excluded.lat, lng = excluded.lng, updated_at = excluded.updated_at",
            (bus_id, payload.lat, payload.lng, now),
        )
        db.commit()
    return {"updated_at": now}


@app.post("/api/transit/location/stop", dependencies=[Operator])
def stop_transit_location(payload: TransitBus) -> dict[str, bool]:
    with _connect() as db:
        db.execute("DELETE FROM transit_live_positions WHERE bus_id = ?", (payload.bus_id.strip().upper(),))
        db.commit()
    return {"stopped": True}


@app.get("/api/transit/map")
def transit_map() -> dict[str, object]:
    cutoff = int(datetime.now(timezone.utc).timestamp()) - TRANSIT_LIVE_TTL_SECONDS
    with _connect() as db:
        if db.execute("SELECT 1 FROM transit_live_positions WHERE updated_at < ? LIMIT 1", (cutoff,)).fetchone():
            db.execute("DELETE FROM transit_live_positions WHERE updated_at < ?", (cutoff,))
        buses = db.execute(
            "SELECT p.bus_id, p.lat, p.lng, p.updated_at, v.route_name FROM transit_live_positions p "
            "JOIN vehicles v ON v.plate_number = p.bus_id WHERE p.updated_at >= ? ORDER BY v.route_name, p.bus_id",
            (cutoff,),
        ).fetchall()
        stops = db.execute(
            "SELECT id, route_name, name, lat, lng, stop_order FROM transit_route_stops "
            "ORDER BY route_name, stop_order, name"
        ).fetchall()
        routes = db.execute("SELECT DISTINCT route_name FROM vehicles ORDER BY route_name").fetchall()
        db.commit()
    return {
        "buses": [dict(row) for row in buses],
        "stops": [dict(row) for row in stops],
        "routes": [row["route_name"] for row in routes],
        "live_ttl_seconds": TRANSIT_LIVE_TTL_SECONDS,
    }


@app.post("/api/admin/transit/stops", dependencies=[Operator], status_code=201)
def add_transit_stop(payload: TransitStop) -> dict[str, object]:
    route, name = payload.route_name.strip(), payload.name.strip()
    if not route or not name:
        raise HTTPException(status_code=422, detail="Route and stop name are required")
    stop_id = str(uuid.uuid4())
    with _connect() as db:
        if not db.execute("SELECT 1 FROM vehicles WHERE route_name = ?", (route,)).fetchone():
            raise HTTPException(status_code=404, detail="Route not found on a registered vehicle")
        db.execute(
            "INSERT INTO transit_route_stops (id, route_name, name, lat, lng, stop_order) VALUES (?, ?, ?, ?, ?, ?)",
            (stop_id, route, name, payload.lat, payload.lng, payload.stop_order),
        )
        db.commit()
    return {"id": stop_id}


@app.delete("/api/admin/transit/stops/{stop_id}", dependencies=[Operator])
def delete_transit_stop(stop_id: str) -> dict[str, bool]:
    with _connect() as db:
        db.execute("DELETE FROM transit_route_stops WHERE id = ?", (stop_id,))
        db.commit()
    return {"deleted": True}


@app.get("/api/vehicles", dependencies=[Operator])
def list_vehicles() -> list[dict[str, object]]:
    with _connect() as db:
        rows = db.execute("SELECT * FROM vehicles ORDER BY plate_number").fetchall()
    return [
        {
            "plate_number": row["plate_number"],
            "route_name": row["route_name"],
            "flat_fare": _cents_to_money(row["flat_fare_cents"]),
        }
        for row in rows
    ]


@app.post("/api/admin/vehicles", dependencies=[Operator], status_code=201)
def create_vehicle(payload: VehicleCreate) -> dict[str, object]:
    fare = _money_to_cents(payload.flat_fare)
    if fare <= 0:
        raise HTTPException(status_code=422, detail="Fare must be greater than zero")
    plate, route = payload.plate_number.strip().upper(), payload.route_name.strip()
    if not plate or not route:
        raise HTTPException(status_code=422, detail="Plate and route are required")
    with _connect() as db:
        try:
            db.execute(
                "INSERT INTO vehicles (id, plate_number, route_name, flat_fare_cents) VALUES (?, ?, ?, ?)",
                (str(uuid.uuid4()), plate, route, fare),
            )
            db.commit()
        except (sqlite3.IntegrityError, psycopg.IntegrityError) as exc:
            raise HTTPException(status_code=409, detail="Vehicle plate already exists") from exc
    return {"plate_number": plate, "route_name": route, "flat_fare": _cents_to_money(fare)}


@app.get("/api/offline-sync/riders", dependencies=[Operator])
def offline_rider_roster(response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    with _connect() as db:
        rows = db.execute(
            "SELECT id FROM cards WHERE status = 'active' ORDER BY id"
        ).fetchall()
    return {
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
        "base_fare": f"{BASE_FARE_PHP:.2f}",
        "riders": [{"card_uid": row["id"]} for row in rows],
    }


@app.post("/api/offline-sync/trips", dependencies=[Operator])
def sync_trips(batch: TripBatch) -> dict[str, object]:
    results: list[dict[str, str]] = []
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for trip in batch.trips:
            trip_id = str(trip.trip_uuid)
            if db.execute("SELECT 1 FROM card_trips WHERE id = ?", (trip_id,)).fetchone():
                results.append({"trip_uuid": trip_id, "status": "duplicate"})
                continue
            card_id = _card_uid_or_none(trip.card_uid)
            card = (
                db.execute(
                    "SELECT * FROM cards WHERE id = ?" + _lock_clause(db),
                    (card_id,),
                ).fetchone()
                if card_id
                else None
            )
            if card is None or not _verify_card_credentials(card, trip.secure_token):
                results.append({"trip_uuid": trip_id, "status": "invalid_pass"})
                continue
            if card["status"] != "active":
                results.append({"trip_uuid": trip_id, "status": "inactive_card"})
                continue
            vehicle = db.execute(
                "SELECT * FROM vehicles WHERE plate_number = ?", (trip.vehicle_plate.strip().upper(),)
            ).fetchone()
            if vehicle is None:
                results.append({"trip_uuid": trip_id, "status": "unknown_vehicle"})
                continue
            scanned_at = trip.scanned_at
            if scanned_at.tzinfo is None:
                results.append({"trip_uuid": trip_id, "status": "invalid_timestamp"})
                continue
            fare = vehicle["flat_fare_cents"]
            if card["balance_cents"] < fare:
                results.append({"trip_uuid": trip_id, "status": "insufficient_balance"})
                continue
            idempotency_key = f"trip:{trip_id}"
            inserted = _insert_ledger_entry(
                db,
                card_id,
                -fare,
                "fare",
                idempotency_key,
                f"Fare on {vehicle['plate_number']}",
                scanned_at,
            )
            if not inserted:
                existing = db.execute(
                    "SELECT card_id, amount_cents, kind, note FROM ledger_entries WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if (
                    existing
                    and existing["card_id"] == card_id
                    and existing["amount_cents"] == -fare
                    and existing["kind"] == "fare"
                    and existing["note"] == f"Fare on {vehicle['plate_number']}"
                ):
                    results.append({"trip_uuid": trip_id, "status": "duplicate"})
                else:
                    results.append({"trip_uuid": trip_id, "status": "idempotency_conflict"})
                continue
            changed = db.execute(
                "UPDATE cards SET balance_cents = balance_cents - ? "
                "WHERE id = ? AND status = 'active' AND balance_cents >= ?",
                (fare, card_id, fare),
            ).rowcount
            if not changed:
                db.execute("DELETE FROM ledger_entries WHERE idempotency_key = ?", (idempotency_key,))
                results.append({"trip_uuid": trip_id, "status": "insufficient_balance"})
                continue
            trip_inserted = db.execute(
                "INSERT INTO card_trips (id, card_id, vehicle_id, fare_cents, scanned_at, synced_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
                (
                    trip_id,
                    card_id,
                    vehicle["id"],
                    fare,
                    _db_timestamp(db, scanned_at),
                    _db_timestamp(db, datetime.now(timezone.utc)),
                ),
            ).rowcount
            if not trip_inserted:
                db.execute("UPDATE cards SET balance_cents = balance_cents + ? WHERE id = ?", (fare, card_id))
                db.execute("DELETE FROM ledger_entries WHERE idempotency_key = ?", (idempotency_key,))
                results.append({"trip_uuid": trip_id, "status": "duplicate"})
                continue
            results.append({"trip_uuid": trip_id, "status": "accepted"})
        db.commit()
    return {"results": results}


@app.post("/taps/sync", dependencies=[Operator])
def sync_tap_events(batch: TapBatch | list[TapEvent]) -> dict[str, object]:
    events = batch.events if isinstance(batch, TapBatch) else batch
    if not 1 <= len(events) <= 500:
        raise HTTPException(status_code=422, detail="A sync batch must contain between 1 and 500 events")
    ordered_events = sorted(events, key=lambda event: event.scanned_at.astimezone(timezone.utc))
    results: list[dict[str, object]] = []
    minimum_balance_cents = int(
        (MIN_ALLOWED_BALANCE_PHP * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for event in ordered_events:
            event_id = str(event.event_id)
            card_id = _card_uid_or_none(event.card_uid)
            card = (
                db.execute(
                    "SELECT * FROM cards WHERE id = ?" + _lock_clause(db),
                    (card_id,),
                ).fetchone()
                if card_id
                else None
            )
            if card is None or not _verify_card_credentials(card, event.secure_token):
                results.append({"event_id": event_id, "status": "invalid_pass"})
                continue

            bus_id = event.bus_id.strip()
            bus_trip_id = event.trip_id.strip()
            location = resolve_place(event.lat, event.lng)
            if event.city or event.barangay or event.purok:
                city = (event.city or location["city"]).strip() or location["city"]
                barangay = (event.barangay or location["barangay"]).strip() or location["barangay"]
                purok = (event.purok or location["purok"]).strip() or location["purok"]
                location = {
                    "city": city,
                    "barangay": barangay,
                    "purok": purok,
                    "location_name": f"{city}, {barangay}, {purok}",
                    "km": location["km"],
                }
            existing_event = db.execute(
                "SELECT card_id, bus_id, trip_id FROM tap_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if existing_event is not None:
                same_event = (
                    existing_event["card_id"] == card_id
                    and existing_event["bus_id"] == bus_id
                    and existing_event["trip_id"] == bus_trip_id
                )
                results.append({
                    "event_id": event_id,
                    "status": "duplicate" if same_event else "event_id_conflict",
                })
                continue

            open_trip = db.execute(
                "SELECT * FROM trips WHERE card_id = ? AND bus_id = ? "
                "AND bus_trip_id = ? AND status = 'open' ORDER BY started_at LIMIT 1"
                + _lock_clause(db),
                (card_id, bus_id, bus_trip_id),
            ).fetchone()
            if card["status"] != "active" and open_trip is None:
                results.append({"event_id": event_id, "status": "inactive_card"})
                continue

            inserted_event = db.execute(
                "INSERT INTO tap_events "
                "(event_id, card_id, bus_id, trip_id, lat, lng, city, barangay, purok, "
                "location_name, scanned_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (event_id) DO NOTHING",
                (
                    event_id,
                    card_id,
                    bus_id,
                    bus_trip_id,
                    None,
                    None,
                    location["city"],
                    location["barangay"],
                    location["purok"],
                    location["location_name"],
                    _db_timestamp(db, event.scanned_at),
                ),
            ).rowcount
            if not inserted_event:
                existing_event = db.execute(
                    "SELECT card_id, bus_id, trip_id FROM tap_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                same_event = (
                    existing_event is not None
                    and existing_event["card_id"] == card_id
                    and existing_event["bus_id"] == bus_id
                    and existing_event["trip_id"] == bus_trip_id
                )
                results.append({
                    "event_id": event_id,
                    "status": "duplicate" if same_event else "event_id_conflict",
                })
                continue

            if open_trip is None:
                trip_uuid = str(uuid.uuid4())
                inserted_trip = db.execute(
                    "INSERT INTO trips "
                    "(trip_id, card_id, bus_id, bus_trip_id, tap_on_event_id, "
                    "origin_lat, origin_lng, origin_city, origin_barangay, origin_purok, "
                    "origin_location, status, started_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)",
                    (
                        trip_uuid,
                        card_id,
                        bus_id,
                        bus_trip_id,
                        event_id,
                        event.lat,
                        event.lng,
                        location["city"],
                        location["barangay"],
                        location["purok"],
                        location["location_name"],
                        _db_timestamp(db, event.scanned_at),
                    ),
                ).rowcount
                if not inserted_trip:
                    raise HTTPException(status_code=409, detail="Could not open passenger trip")
                results.append({
                    "event_id": event_id,
                    "status": "accepted",
                    "action": "tap_on",
                    "location_name": location["location_name"],
                    "balance": _cents_to_money(card["balance_cents"]),
                    "low_balance": card["balance_cents"] < minimum_balance_cents,
                })
                continue

            distance_km = None
            if (
                open_trip["origin_lat"] is not None
                and open_trip["origin_lng"] is not None
                and event.lat is not None
                and event.lng is not None
            ):
                distance_km = haversine_km(
                    open_trip["origin_lat"],
                    open_trip["origin_lng"],
                    event.lat,
                    event.lng,
                )
            fare_amount = calculate_toto_fare(distance_km)
            fare_cents = _money_to_cents(fare_amount)
            new_balance = card["balance_cents"] - fare_cents
            origin_location = open_trip["origin_location"] or UNKNOWN_LOCATION_NAME
            trip_updated = db.execute(
                "UPDATE trips SET tap_off_event_id = ?, origin_lat = NULL, origin_lng = NULL, "
                "dest_lat = NULL, dest_lng = NULL, "
                "dest_city = ?, dest_barangay = ?, dest_purok = ?, dest_location = ?, "
                "distance_km = ?, fare_amount = ?, status = 'closed', ended_at = ? "
                "WHERE trip_id = ? AND status = 'open'",
                (
                    event_id,
                    location["city"],
                    location["barangay"],
                    location["purok"],
                    location["location_name"],
                    round(distance_km, 2) if distance_km is not None else None,
                    fare_amount if db.postgres else str(fare_amount),
                    _db_timestamp(db, event.scanned_at),
                    open_trip["trip_id"],
                ),
            ).rowcount
            if not trip_updated:
                raise HTTPException(status_code=409, detail="Passenger trip was closed concurrently")
            idempotency_key = f"toto-trip:{open_trip['trip_id']}"
            inserted_ledger = _insert_ledger_entry(
                db,
                card_id,
                -fare_cents,
                "fare",
                idempotency_key,
                f"{origin_location} -> {location['location_name']}",
                event.scanned_at,
            )
            if not inserted_ledger:
                raise HTTPException(status_code=409, detail="Fare for this passenger trip was already recorded")
            db.execute(
                "UPDATE cards SET balance_cents = balance_cents - ? WHERE id = ?",
                (fare_cents, card_id),
            )
            results.append({
                "event_id": event_id,
                "status": "accepted",
                "action": "tap_off",
                "location_name": location["location_name"],
                "origin_location": origin_location,
                "dest_location": location["location_name"],
                "distance_km": round(distance_km, 2) if distance_km is not None else None,
                "fare_amount": _cents_to_money(fare_cents),
                "balance": _cents_to_money(new_balance),
                "low_balance": new_balance < minimum_balance_cents or card["status"] != "active",
            })
        db.commit()
    return {"results": results}


@app.post("/trips/close", dependencies=[Operator])
def close_bus_trip(payload: CloseTripRequest) -> dict[str, object]:
    max_fare_cents = _money_to_cents(MAX_ROUTE_FARE_PHP)
    now = datetime.now(timezone.utc)
    closed_count = 0
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        open_trips = db.execute(
            "SELECT * FROM trips WHERE bus_id = ? AND bus_trip_id = ? AND status = 'open'",
            (payload.bus_id.strip(), payload.trip_id.strip()),
        ).fetchall()
        for trip in open_trips:
            card = db.execute(
                "SELECT * FROM cards WHERE id = ?" + _lock_clause(db),
                (trip["card_id"],),
            ).fetchone()
            if card is None:
                raise HTTPException(status_code=409, detail="Passenger card for open trip no longer exists")
            changed = db.execute(
                "UPDATE trips SET status = 'missed_tap_off', fare_amount = ?, ended_at = ?, "
                "origin_lat = NULL, origin_lng = NULL, dest_lat = NULL, dest_lng = NULL "
                "WHERE trip_id = ? AND status = 'open'",
                (
                    MAX_ROUTE_FARE_PHP if db.postgres else str(MAX_ROUTE_FARE_PHP),
                    _db_timestamp(db, now),
                    trip["trip_id"],
                ),
            ).rowcount
            if not changed:
                continue
            idempotency_key = f"toto-missed:{trip['trip_id']}"
            inserted = _insert_ledger_entry(
                db,
                trip["card_id"],
                -max_fare_cents,
                "fare",
                idempotency_key,
                f"Maximum fare for missed tap-off on bus {payload.bus_id.strip()}",
                now,
            )
            if not inserted:
                raise HTTPException(status_code=409, detail="Missed tap-off fare was already recorded")
            db.execute(
                "UPDATE cards SET balance_cents = balance_cents - ? WHERE id = ?",
                (max_fare_cents, trip["card_id"]),
            )
            closed_count += 1
        db.commit()
    return {
        "bus_id": payload.bus_id.strip(),
        "trip_id": payload.trip_id.strip(),
        "missed_tap_off_count": closed_count,
        "fare_amount": _cents_to_money(max_fare_cents),
    }


@app.get("/api/admin/summary", dependencies=[Operator])
def admin_summary() -> dict[str, object]:
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = today_start + timedelta(days=1)
    with _connect() as db:
        topups = db.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS total FROM ledger_entries "
            "WHERE kind = 'load' AND created_at >= ? AND created_at < ?",
            (_db_timestamp(db, today_start), _db_timestamp(db, tomorrow)),
        ).fetchone()["total"]
        totals = db.execute(
            "SELECT COUNT(*) AS trip_count, COALESCE(SUM(fare_cents), 0) AS fares "
            "FROM card_trips WHERE synced_at >= ? AND synced_at < ?",
            (_db_timestamp(db, today_start), _db_timestamp(db, tomorrow)),
        ).fetchone()
        trip_count, fares = totals["trip_count"], totals["fares"]
        fare_cents_expression = (
            "CAST(ROUND(fare_amount * 100) AS BIGINT)"
            if db.postgres
            else "CAST(ROUND(fare_amount * 100) AS INTEGER)"
        )
        toto_totals = db.execute(
            "SELECT COUNT(*) AS trip_count, COALESCE(SUM("
            + fare_cents_expression
            + "), 0) AS fares FROM trips "
            "WHERE status IN ('closed', 'missed_tap_off') AND ended_at >= ? AND ended_at < ?",
            (_db_timestamp(db, today_start), _db_timestamp(db, tomorrow)),
        ).fetchone()
        trip_count += toto_totals["trip_count"]
        fares += toto_totals["fares"]
        card_count = db.execute("SELECT COUNT(*) AS card_count FROM cards WHERE status = 'active'").fetchone()["card_count"]
        earnings = db.execute(
            "SELECT v.plate_number, v.route_name, COUNT(t.id) AS trip_count, "
            "COALESCE(SUM(t.fare_cents), 0) AS fare_cents FROM vehicles v "
            "LEFT JOIN card_trips t ON t.vehicle_id = v.id AND t.synced_at >= ? AND t.synced_at < ? "
            "GROUP BY v.id ORDER BY v.plate_number",
            (_db_timestamp(db, today_start), _db_timestamp(db, tomorrow)),
        ).fetchall()
        toto_earnings = db.execute(
            "SELECT bus_id, COUNT(*) AS trip_count, COALESCE(SUM("
            + fare_cents_expression
            + "), 0) AS fare_cents FROM trips "
            "WHERE status IN ('closed', 'missed_tap_off') AND ended_at >= ? AND ended_at < ? "
            "GROUP BY bus_id",
            (_db_timestamp(db, today_start), _db_timestamp(db, tomorrow)),
        ).fetchall()
        recent = db.execute(
            "SELECT t.id, COALESCE(a.full_name, c.legacy_owner_name, c.id) AS full_name, "
            "COALESCE(c.card_number, c.id) AS card_id, "
            "v.plate_number AS vehicle_plate, t.fare_cents, t.scanned_at, "
            "NULL AS origin_location, NULL AS dest_location "
            "FROM card_trips t JOIN cards c ON c.id = t.card_id "
            "LEFT JOIN rider_accounts a ON a.id = c.user_id "
            "JOIN vehicles v ON v.id = t.vehicle_id "
            "ORDER BY t.synced_at DESC LIMIT 20"
        ).fetchall()
        toto_recent = db.execute(
            "SELECT t.trip_id AS id, COALESCE(a.full_name, c.legacy_owner_name, c.id) AS full_name, "
            "COALESCE(c.card_number, c.id) AS card_id, t.bus_id AS vehicle_plate, "
            + fare_cents_expression
            + " AS fare_cents, t.ended_at AS scanned_at, "
            "t.origin_location, t.dest_location FROM trips t "
            "JOIN cards c ON c.id = t.card_id "
            "LEFT JOIN rider_accounts a ON a.id = c.user_id "
            "WHERE t.status IN ('closed', 'missed_tap_off') "
            "ORDER BY t.ended_at DESC LIMIT 20"
        ).fetchall()
    earnings_by_bus = {
        row["plate_number"]: {
            "plate_number": row["plate_number"],
            "route_name": row["route_name"],
            "trip_count": row["trip_count"],
            "fare_cents": row["fare_cents"],
        }
        for row in earnings
    }
    for row in toto_earnings:
        bus = earnings_by_bus.setdefault(
            row["bus_id"],
            {
                "plate_number": row["bus_id"],
                "route_name": row["bus_id"],
                "trip_count": 0,
                "fare_cents": 0,
            },
        )
        bus["trip_count"] += row["trip_count"]
        bus["fare_cents"] += row["fare_cents"]
    recent_rows = list(recent) + list(toto_recent)

    def recent_timestamp(row: Any) -> float:
        value = row["scanned_at"]
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()

    recent_rows.sort(key=recent_timestamp, reverse=True)
    return {
        "date_utc": today,
        "topups_today": _cents_to_money(topups),
        "fares_today": _cents_to_money(fares),
        "rides_today": trip_count,
        "active_cards": card_count,
        "earnings_per_vehicle": [
            {
                "plate_number": row["plate_number"],
                "route_name": row["route_name"],
                "rides": row["trip_count"],
                "fares": _cents_to_money(row["fare_cents"]),
            }
            for row in sorted(earnings_by_bus.values(), key=lambda item: item["plate_number"])
        ],
        "recent_trips": [
            {
                "trip_uuid": row["id"],
                "full_name": row["full_name"],
                "card_id": row["card_id"],
                "vehicle_plate": row["vehicle_plate"],
                "origin_location": row["origin_location"] or "",
                "dest_location": row["dest_location"] or "",
                "fare": _cents_to_money(row["fare_cents"]),
                "scanned_at": row["scanned_at"],
            }
            for row in recent_rows[:20]
        ],
    }


@app.get("/api/operator")
def operator_branding() -> dict[str, str]:
    """Public operator branding shown on cards, receipts, and claim slips."""
    return {
        "operator_name": OPERATOR_NAME,
        "support_contact": OPERATOR_SUPPORT_CONTACT,
        "app_mode": APP_MODE,
        "base_fare": f"{BASE_FARE_PHP:.2f}",
        "base_distance_km": f"{BASE_DISTANCE_KM:.2f}",
        "per_km_rate": f"{PER_KM_RATE_PHP:.2f}",
        "max_fare": f"{MAX_ROUTE_FARE_PHP:.2f}",
    }


def _parse_export_date(value: str | None) -> tuple[datetime, bool] | None:
    if value is None or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid date '{value}'; use YYYY-MM-DD") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc), len(text) == 10


def _export_conditions(db: DatabaseConnection, column: str, date_from: str | None, date_to: str | None) -> tuple[str, list[Any]]:
    conditions: list[str] = []
    params: list[Any] = []
    lower = _parse_export_date(date_from)
    if lower is not None:
        conditions.append(f"{column} >= ?")
        params.append(_db_timestamp(db, lower[0]))
    upper = _parse_export_date(date_to)
    if upper is not None:
        boundary, date_only = upper
        if date_only:
            conditions.append(f"{column} < ?")
            params.append(_db_timestamp(db, boundary + timedelta(days=1)))
        else:
            conditions.append(f"{column} <= ?")
            params.append(_db_timestamp(db, boundary))
    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    return where, params


def _csv_response(filename: str, header: list[str], rows: list[list[Any]]) -> Response:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _timestamp_text(value: Any) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value or "")


def _amount_text(value: Any) -> str:
    if value is None:
        return ""
    try:
        return f"{Decimal(value):.2f}"
    except (InvalidOperation, ValueError):
        return str(value)


@app.get("/reports/export/ledger.csv", dependencies=[Operator])
def export_ledger_csv(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
) -> Response:
    with _connect() as db:
        where, params = _export_conditions(db, "created_at", date_from, date_to)
        rows = db.execute(
            "SELECT id, idempotency_key, card_id, kind, amount_cents, note, created_at "
            "FROM ledger_entries" + where + " ORDER BY created_at",
            tuple(params),
        ).fetchall()
    return _csv_response(
        "ledger.csv",
        ["entry_id", "reference_id", "card_id", "entry_type", "amount_cents", "actor", "created_at"],
        [
            [
                row["id"],
                row["idempotency_key"],
                row["card_id"],
                row["kind"],
                row["amount_cents"],
                row["note"] or "",
                _timestamp_text(row["created_at"]),
            ]
            for row in rows
        ],
    )


@app.get("/reports/export/trips.csv", dependencies=[Operator])
def export_trips_csv(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
) -> Response:
    with _connect() as db:
        where, params = _export_conditions(db, "started_at", date_from, date_to)
        rows = db.execute(
            "SELECT card_id, bus_id, origin_location, dest_location, fare_amount, status, started_at, ended_at "
            "FROM trips" + where + " ORDER BY started_at",
            tuple(params),
        ).fetchall()
    return _csv_response(
        "trips.csv",
        ["card_id", "bus_id", "origin_location", "dest_location", "fare_amount", "status", "started_at", "ended_at"],
        [
            [
                row["card_id"],
                row["bus_id"],
                row["origin_location"] or "",
                row["dest_location"] or "",
                _amount_text(row["fare_amount"]),
                row["status"],
                _timestamp_text(row["started_at"]),
                _timestamp_text(row["ended_at"]),
            ]
            for row in rows
        ],
    )


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
