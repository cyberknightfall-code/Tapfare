from __future__ import annotations

import base64
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Generator, Literal

import qrcode
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DB_PATH", "data/fares.db"))
DATABASE_URL = os.environ.get("DATABASE_URL")
OPERATOR_API_KEY = os.environ.get("OPERATOR_API_KEY", "")
QR_SECRET = os.environ.get("QR_SECRET", "")
MAX_CARD_BALANCE_CENTAVOS = 500_000
RIDER_SESSION_DAYS = 30


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not OPERATOR_API_KEY or not QR_SECRET:
        raise RuntimeError("Set OPERATOR_API_KEY and QR_SECRET before starting the app")
    _init_db()
    yield


app = FastAPI(title="TAP Fare", version="0.1.0", lifespan=lifespan)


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


def _legacy_signature(card_code: str) -> str:
    return hmac.new(QR_SECRET.encode(), card_code.encode(), hashlib.sha256).hexdigest()


def _sign_qr_token(card_id: str, token_version: int) -> str:
    payload = f"v1.{card_id}.{token_version}"
    digest = hmac.new(QR_SECRET.encode(), payload.encode(), hashlib.sha256).digest()
    signature = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"{payload}.{signature}"


def _verify_qr_token(token: str) -> tuple[str, int] | None:
    parts = token.strip().split(".")
    if len(parts) != 4 or parts[0] != "v1" or not parts[2].isdigit() or not parts[3].isascii():
        return None
    _, card_id, version_text, provided_signature = parts
    version = int(version_text)
    if not card_id or version < 1:
        return None
    expected_signature = _sign_qr_token(card_id, version).rsplit(".", 1)[1]
    if not hmac.compare_digest(expected_signature, provided_signature):
        return None
    return card_id, version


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


def _init_db() -> None:
    timestamp_type = "TIMESTAMPTZ" if DATABASE_URL else "TEXT"
    with _connect() as db:
        db.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS riders (
                id TEXT PRIMARY KEY,
                full_name TEXT NOT NULL,
                card_code TEXT NOT NULL UNIQUE,
                qr_signature TEXT NOT NULL,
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
            CREATE TABLE IF NOT EXISTS trips (
                id TEXT PRIMARY KEY,
                rider_id TEXT NOT NULL REFERENCES riders(id),
                vehicle_id TEXT NOT NULL REFERENCES vehicles(id),
                fare_cents INTEGER NOT NULL CHECK (fare_cents > 0),
                scanned_at TEXT NOT NULL,
                synced_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS trips_scanned_at_idx ON trips(scanned_at);
            CREATE INDEX IF NOT EXISTS topups_created_at_idx ON topups(created_at);
            CREATE TABLE IF NOT EXISTS rider_accounts (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at {timestamp_type} NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rider_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES rider_accounts(id) ON DELETE CASCADE,
                expires_at {timestamp_type} NOT NULL,
                created_at {timestamp_type} NOT NULL
            );
            CREATE INDEX IF NOT EXISTS rider_sessions_user_id_idx ON rider_sessions(user_id);
            CREATE TABLE IF NOT EXISTS cards (
                id TEXT PRIMARY KEY,
                user_id TEXT REFERENCES rider_accounts(id) ON DELETE SET NULL,
                claim_code_hash TEXT,
                claim_attempts INTEGER NOT NULL DEFAULT 0,
                claimed_at {timestamp_type},
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'frozen', 'replaced')),
                token_version INTEGER NOT NULL DEFAULT 1,
                balance_cents BIGINT NOT NULL DEFAULT 0 CHECK (balance_cents >= 0),
                replaced_by_card_id TEXT REFERENCES cards(id),
                legacy_qr_signature TEXT,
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
            """
        )
        db.commit()
        _migrate_legacy_cards(db)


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
            "INSERT INTO cards (id, balance_cents, status, token_version, legacy_qr_signature, legacy_owner_name, created_at) "
            "VALUES (?, ?, ?, 1, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
            (
                rider["card_code"],
                rider["balance_cents"],
                "active" if rider["is_active"] else "frozen",
                rider["qr_signature"],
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
        "FROM trips t JOIN riders r ON r.id = t.rider_id"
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


def require_operator_key(authorization: str | None = Header(default=None)) -> None:
    supplied = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if not supplied.isascii() or not OPERATOR_API_KEY.isascii() or not hmac.compare_digest(supplied, OPERATOR_API_KEY):
        raise HTTPException(status_code=401, detail="Valid operator key required")


Operator = Depends(require_operator_key)


class RiderRegistration(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    full_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=8, max_length=128)


class RiderLogin(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)


class CardClaim(BaseModel):
    qr_token: str = Field(min_length=1, max_length=256)
    claim_code: str = Field(pattern=r"^\d{6}$")


class TopupRequest(BaseModel):
    card_id: str = Field(min_length=1, max_length=40)
    amount: Decimal = Field(gt=0)
    payment_method: Literal["CASH", "GCASH_QR"]
    cashier_name: str = Field(default="Cashier", min_length=1, max_length=120)
    idempotency_key: uuid.UUID


class CardBatchRequest(BaseModel):
    count: int = Field(ge=1, le=100)


class VehicleCreate(BaseModel):
    plate_number: str = Field(min_length=1, max_length=20)
    route_name: str = Field(min_length=1, max_length=120)
    flat_fare: Decimal = Field(gt=0)


class OfflineTrip(BaseModel):
    trip_uuid: uuid.UUID
    qr_token: str | None = Field(default=None, max_length=256)
    card_code: str | None = Field(default=None, max_length=32)
    qr_signature: str | None = Field(default=None, max_length=64)
    vehicle_plate: str = Field(min_length=1, max_length=20)
    scanned_at: datetime


class TripBatch(BaseModel):
    trips: list[OfflineTrip] = Field(max_length=500)


def _new_card_id(db: DatabaseConnection) -> str:
    for _ in range(10):
        card_id = f"BUS-{secrets.token_hex(16).upper()}"
        if not db.execute("SELECT 1 FROM cards WHERE id = ?", (card_id,)).fetchone():
            return card_id
    raise HTTPException(status_code=503, detail="Could not allocate a unique card code")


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


def _rider_from_request(request: Request) -> dict[str, str] | None:
    token = request.cookies.get("rider_session", "")
    if not token:
        return None
    with _connect() as db:
        account = db.execute(
            "SELECT a.id, a.email, a.full_name FROM rider_sessions s "
            "JOIN rider_accounts a ON a.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ?",
            (_hash_session_token(token), _db_timestamp(db, datetime.now(timezone.utc))),
        ).fetchone()
    if account is None:
        return None
    return {"id": account["id"], "email": account["email"], "full_name": account["full_name"]}


def require_rider(request: Request) -> dict[str, str]:
    user = _rider_from_request(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in to your rider account")
    return user


Rider = Depends(require_rider)


def _card_payload(card: Any, owner_name: str | None = None) -> dict[str, object]:
    return {
        "card_id": card["id"],
        "owner_name": owner_name,
        "status": card["status"],
        "balance": _cents_to_money(card["balance_cents"]),
        "qr_token": _sign_qr_token(card["id"], card["token_version"])
        if card["status"] != "replaced"
        else None,
    }


def _create_card(db: DatabaseConnection, claim_code_hash: str | None = None, user_id: str | None = None) -> tuple[str, int]:
    card_id = _new_card_id(db)
    now = datetime.now(timezone.utc)
    db.execute(
        "INSERT INTO cards (id, user_id, claim_code_hash, status, token_version, balance_cents, created_at) "
        "VALUES (?, ?, ?, 'active', 1, 0, ?)",
        (card_id, user_id, claim_code_hash, _db_timestamp(db, now)),
    )
    return card_id, 1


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


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/staff", include_in_schema=False)
def staff_portal() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/auth/register", status_code=201)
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
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(
                "INSERT INTO rider_accounts (id, email, full_name, password_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, email, full_name, password_hash, _db_timestamp(db, now)),
            )
        except (sqlite3.IntegrityError, psycopg.IntegrityError) as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="An account with this email already exists") from exc
        token = _new_session(db, user_id)
        db.commit()
    _set_rider_cookie(response, request, token)
    return {"user": {"id": user_id, "email": email, "full_name": full_name}}


@app.post("/api/auth/login")
def login_account(payload: RiderLogin, request: Request, response: Response) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    email = _normalize_email(payload.email)
    with _connect() as db:
        account = db.execute(
            "SELECT id, email, full_name, password_hash FROM rider_accounts WHERE email = ?",
            (email,),
        ).fetchone()
        if account is None:
            _hash_secret(payload.password)
            raise HTTPException(status_code=401, detail="Invalid email or password")
        if not _verify_secret(payload.password, account["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid email or password")
        token = _new_session(db, account["id"])
        db.commit()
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
        filters.append("LOWER(c.id) LIKE ?")
        params.append(f"%{search.strip().lower()}%")
    where_clause = f" WHERE {' AND '.join(filters)}" if filters else ""
    with _connect() as db:
        total = db.execute(
            "SELECT COUNT(*) AS total FROM cards c" + where_clause,
            tuple(params),
        ).fetchone()["total"]
        rows = db.execute(
            "SELECT c.id, c.status, c.balance_cents, c.created_at, c.claimed_at, "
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
def issue_card() -> dict[str, object]:
    claim_code = f"{secrets.randbelow(900_000) + 100_000:06d}"
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        card_id, token_version = _create_card(db, claim_code_hash=_hash_secret(claim_code))
        db.commit()
    return {
        "card_id": card_id,
        "qr_token": _sign_qr_token(card_id, token_version),
        "claim_code": claim_code,
        "status": "active",
        "balance": "0.00",
    }


@app.post("/api/operator/cards/batch", dependencies=[Operator], status_code=201)
def issue_card_batch(payload: CardBatchRequest) -> dict[str, object]:
    claim_codes: list[tuple[str, str]] = []
    for _ in range(payload.count):
        claim_code = f"{secrets.randbelow(900_000) + 100_000:06d}"
        claim_codes.append((claim_code, _hash_secret(claim_code)))
    cards: list[dict[str, object]] = []
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for claim_code, claim_code_hash in claim_codes:
            card_id, token_version = _create_card(db, claim_code_hash=claim_code_hash)
            cards.append(
                {
                    "card_id": card_id,
                    "qr_token": _sign_qr_token(card_id, token_version),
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
        card = db.execute(
            "SELECT * FROM cards WHERE id = ?" + _lock_clause(db),
            (card_id,),
        ).fetchone()
        if card is None:
            raise HTTPException(status_code=404, detail="Card not found")
        if card["user_id"] is not None or card["status"] != "active":
            raise HTTPException(status_code=409, detail="Only active, unclaimed cards can receive a new claim code")
        db.execute(
            "UPDATE cards SET claim_code_hash = ?, claim_attempts = 0, legacy_qr_signature = NULL WHERE id = ?",
            (_hash_secret(claim_code), card_id),
        )
        db.commit()
    return {
        "card_id": card_id,
        "claim_code": claim_code,
        "qr_token": _sign_qr_token(card["id"], card["token_version"]),
        "status": card["status"],
        "balance": _cents_to_money(card["balance_cents"]),
    }


@app.post("/api/cards/claim")
def claim_card(payload: CardClaim, user: dict[str, str] = Rider) -> dict[str, object]:
    verified = _verify_qr_token(payload.qr_token)
    if verified is None:
        raise HTTPException(status_code=400, detail="Invalid QR card token")
    card_id, token_version = verified
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        card = db.execute(
            "SELECT * FROM cards WHERE id = ?" + _lock_clause(db),
            (card_id,),
        ).fetchone()
        if card is None or card["token_version"] != token_version:
            raise HTTPException(status_code=404, detail="Card not found or QR token is no longer valid")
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
def reissue_card(card_id: str, user: dict[str, str] = Rider) -> dict[str, object]:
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
        new_card_id, _ = _create_card(db, user_id=user["id"])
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
            "replaced_by_card_id = ?, token_version = token_version + 1 WHERE id = ?",
            (new_card_id, card_id),
        )
        db.commit()
        new_card = db.execute("SELECT * FROM cards WHERE id = ?", (new_card_id,)).fetchone()
    result = _card_payload(new_card, user["full_name"])
    result["replaced_card_id"] = card_id
    return result


@app.get("/api/cards/{card_id}/qr")
def get_card_qr(card_id: str) -> Response:
    with _connect() as db:
        card = db.execute(
            "SELECT id, token_version FROM cards WHERE id = ? AND status = 'active'",
            (card_id,),
        ).fetchone()
    if card is None:
        raise HTTPException(status_code=404, detail="Active card not found")
    image = qrcode.make(_sign_qr_token(card["id"], card["token_version"]))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return Response(content=output.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/api/cashier/topup", dependencies=[Operator])
def topup_card(payload: TopupRequest) -> dict[str, object]:
    amount = _money_to_cents(payload.amount)
    if amount <= 0:
        raise HTTPException(status_code=422, detail="Top-up amount must be greater than zero")
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        card = db.execute(
            "SELECT * FROM cards WHERE id = ?" + _lock_clause(db),
            (payload.card_id.strip(),),
        ).fetchone()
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
            return {"card_id": card["id"], "balance": _cents_to_money(card["balance_cents"]), "duplicate": True}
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
        "balance": _cents_to_money(updated["balance_cents"]),
        "topup_amount": _cents_to_money(amount),
    }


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
            "SELECT c.id, c.token_version, c.balance_cents, c.legacy_qr_signature, "
            "COALESCE(a.full_name, c.legacy_owner_name) AS full_name "
            "FROM cards c LEFT JOIN rider_accounts a ON a.id = c.user_id "
            "WHERE c.status = 'active' ORDER BY c.id"
        ).fetchall()
    return {
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
        "riders": [
            {
                "full_name": row["full_name"] or "Unclaimed card",
                "card_id": row["id"],
                "qr_token": _sign_qr_token(row["id"], row["token_version"]),
                "qr_signature": row["legacy_qr_signature"],
                "balance": _cents_to_money(row["balance_cents"]),
            }
            for row in rows
        ],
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
            verified_token = _verify_qr_token(trip.qr_token) if trip.qr_token else None
            legacy_card_id = trip.card_code if trip.qr_signature else None
            if verified_token is None and legacy_card_id is None:
                results.append({"trip_uuid": trip_id, "status": "invalid_pass"})
                continue
            card_id, qr_version = verified_token if verified_token is not None else (legacy_card_id, 1)
            card = db.execute(
                "SELECT * FROM cards WHERE id = ?" + _lock_clause(db),
                (card_id,),
            ).fetchone()
            if card is None:
                results.append({"trip_uuid": trip_id, "status": "invalid_pass"})
                continue
            if card["status"] != "active":
                results.append({"trip_uuid": trip_id, "status": "inactive_card"})
                continue
            if verified_token is not None:
                if card["token_version"] != qr_version:
                    results.append({"trip_uuid": trip_id, "status": "invalid_pass"})
                    continue
            elif (
                card["token_version"] != 1
                or not (trip.qr_signature or "").isascii()
                or not card["legacy_qr_signature"]
                or not card["legacy_qr_signature"].isascii()
                or not hmac.compare_digest(card["legacy_qr_signature"], trip.qr_signature or "")
                or not hmac.compare_digest(_legacy_signature(card_id), trip.qr_signature or "")
            ):
                results.append({"trip_uuid": trip_id, "status": "invalid_pass"})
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
        card_count = db.execute("SELECT COUNT(*) AS card_count FROM cards WHERE status = 'active'").fetchone()["card_count"]
        earnings = db.execute(
            "SELECT v.plate_number, v.route_name, COUNT(t.id) AS trip_count, "
            "COALESCE(SUM(t.fare_cents), 0) AS fare_cents FROM vehicles v "
            "LEFT JOIN card_trips t ON t.vehicle_id = v.id AND t.synced_at >= ? AND t.synced_at < ? "
            "GROUP BY v.id ORDER BY v.plate_number",
            (_db_timestamp(db, today_start), _db_timestamp(db, tomorrow)),
        ).fetchall()
        recent = db.execute(
            "SELECT t.id, COALESCE(a.full_name, c.legacy_owner_name, c.id) AS full_name, c.id AS card_id, "
            "v.plate_number, t.fare_cents, t.scanned_at "
            "FROM card_trips t JOIN cards c ON c.id = t.card_id "
            "LEFT JOIN rider_accounts a ON a.id = c.user_id "
            "JOIN vehicles v ON v.id = t.vehicle_id "
            "ORDER BY t.synced_at DESC LIMIT 20"
        ).fetchall()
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
            for row in earnings
        ],
        "recent_trips": [
            {
                "trip_uuid": row["id"],
                "full_name": row["full_name"],
                "card_id": row["card_id"],
                "vehicle_plate": row["plate_number"],
                "fare": _cents_to_money(row["fare_cents"]),
                "scanned_at": row["scanned_at"],
            }
            for row in recent
        ],
    }


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
