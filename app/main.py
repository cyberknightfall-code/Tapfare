from __future__ import annotations

import hashlib
import hmac
import io
import os
import secrets
import sqlite3
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Generator, Literal

import qrcode
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DB_PATH", "data/fares.db"))
DATABASE_URL = os.environ.get("DATABASE_URL")
OPERATOR_API_KEY = os.environ.get("OPERATOR_API_KEY", "")
QR_SECRET = os.environ.get("QR_SECRET", "")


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


def _signature(card_code: str) -> str:
    return hmac.new(QR_SECRET.encode(), card_code.encode(), hashlib.sha256).hexdigest()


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
    with _connect() as db:
        db.executescript(
            """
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
            """
        )
        db.commit()


def require_operator_key(authorization: str | None = Header(default=None)) -> None:
    supplied = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if not hmac.compare_digest(supplied, OPERATOR_API_KEY):
        raise HTTPException(status_code=401, detail="Valid operator key required")


Operator = Depends(require_operator_key)


class RegisterRider(BaseModel):
    full_name: str = Field(min_length=1, max_length=120)
    initial_load: Decimal = Field(default=Decimal("0.00"), ge=0)


class TopupRequest(BaseModel):
    card_code: str = Field(min_length=1, max_length=32)
    amount: Decimal = Field(gt=0)
    payment_method: Literal["CASH", "GCASH_QR"]
    cashier_name: str = Field(default="Cashier", min_length=1, max_length=120)


class VehicleCreate(BaseModel):
    plate_number: str = Field(min_length=1, max_length=20)
    route_name: str = Field(min_length=1, max_length=120)
    flat_fare: Decimal = Field(gt=0)


class OfflineTrip(BaseModel):
    trip_uuid: uuid.UUID
    card_code: str = Field(min_length=1, max_length=32)
    qr_signature: str = Field(min_length=64, max_length=64)
    vehicle_plate: str = Field(min_length=1, max_length=20)
    scanned_at: datetime


class TripBatch(BaseModel):
    trips: list[OfflineTrip] = Field(max_length=500)


def _new_card_code(db: DatabaseConnection) -> str:
    for _ in range(10):
        code = f"BUS-{secrets.token_hex(8).upper()}"
        if not db.execute("SELECT 1 FROM riders WHERE card_code = ?", (code,)).fetchone():
            return code
    raise HTTPException(status_code=503, detail="Could not allocate a unique card code")


def _rider_payload(row: Any) -> dict[str, object]:
    return {
        "id": row["id"],
        "full_name": row["full_name"],
        "card_code": row["card_code"],
        "balance": _cents_to_money(row["balance_cents"]),
        "is_active": bool(row["is_active"]),
    }


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/cashier/register", dependencies=[Operator], status_code=201)
def register_rider(payload: RegisterRider) -> dict[str, object]:
    amount = _money_to_cents(payload.initial_load)
    if not payload.full_name.strip():
        raise HTTPException(status_code=422, detail="Name cannot be blank")
    with _connect() as db:
        card_code = _new_card_code(db)
        rider_id = str(uuid.uuid4())
        signature = _signature(card_code)
        now = datetime.now(timezone.utc).isoformat()
        db.execute(
            "INSERT INTO riders (id, full_name, card_code, qr_signature, balance_cents, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (rider_id, payload.full_name.strip(), card_code, signature, amount, now),
        )
        if amount:
            db.execute(
                "INSERT INTO topups (id, rider_id, amount_cents, payment_method, cashier_name, created_at) "
                "VALUES (?, ?, ?, 'CASH', 'Cashier', ?)",
                (str(uuid.uuid4()), rider_id, amount, now),
            )
        db.commit()
        rider = db.execute("SELECT * FROM riders WHERE id = ?", (rider_id,)).fetchone()
    result = _rider_payload(rider)
    result["qr_payload"] = f"{card_code}|{signature}"
    return result


@app.post("/api/cashier/topup", dependencies=[Operator])
def topup_rider(payload: TopupRequest) -> dict[str, object]:
    amount = _money_to_cents(payload.amount)
    if amount <= 0:
        raise HTTPException(status_code=422, detail="Top-up amount must be greater than zero")
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        rider = db.execute("SELECT * FROM riders WHERE card_code = ?", (payload.card_code.strip(),)).fetchone()
        if rider is None or not rider["is_active"]:
            raise HTTPException(status_code=404, detail="Active rider not found")
        now = datetime.now(timezone.utc).isoformat()
        db.execute("UPDATE riders SET balance_cents = balance_cents + ? WHERE id = ?", (amount, rider["id"]))
        db.execute(
            "INSERT INTO topups (id, rider_id, amount_cents, payment_method, cashier_name, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), rider["id"], amount, payload.payment_method, payload.cashier_name.strip(), now),
        )
        db.commit()
        updated = db.execute("SELECT * FROM riders WHERE id = ?", (rider["id"],)).fetchone()
    result = _rider_payload(updated)
    result["topup_amount"] = _cents_to_money(amount)
    return result


@app.get("/api/rider/{card_code}")
def get_rider(card_code: str) -> dict[str, object]:
    with _connect() as db:
        rider = db.execute("SELECT * FROM riders WHERE card_code = ?", (card_code,)).fetchone()
        if rider is None:
            raise HTTPException(status_code=404, detail="Rider not found")
        trips = db.execute(
            "SELECT t.id, t.fare_cents, t.scanned_at, v.plate_number, v.route_name "
            "FROM trips t JOIN vehicles v ON v.id = t.vehicle_id WHERE t.rider_id = ? "
            "ORDER BY t.scanned_at DESC LIMIT 20",
            (rider["id"],),
        ).fetchall()
    result = _rider_payload(rider)
    result["qr_payload"] = f"{rider['card_code']}|{rider['qr_signature']}"
    result["recent_trips"] = [
        {
            "trip_uuid": trip["id"],
            "fare": _cents_to_money(trip["fare_cents"]),
            "scanned_at": trip["scanned_at"],
            "vehicle_plate": trip["plate_number"],
            "route_name": trip["route_name"],
        }
        for trip in trips
    ]
    return result


@app.get("/api/rider/{card_code}/qr")
def get_rider_qr(card_code: str) -> Response:
    with _connect() as db:
        rider = db.execute(
            "SELECT card_code, qr_signature FROM riders WHERE card_code = ? AND is_active = 1",
            (card_code,),
        ).fetchone()
    if rider is None:
        raise HTTPException(status_code=404, detail="Active rider not found")
    image = qrcode.make(f"{rider['card_code']}|{rider['qr_signature']}")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return Response(content=output.getvalue(), media_type="image/png")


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
def offline_rider_roster() -> dict[str, object]:
    with _connect() as db:
        rows = db.execute(
            "SELECT full_name, card_code, qr_signature, balance_cents FROM riders WHERE is_active = 1"
        ).fetchall()
    return {
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
        "riders": [
            {
                "full_name": row["full_name"],
                "card_code": row["card_code"],
                "qr_signature": row["qr_signature"],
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
            if db.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
                results.append({"trip_uuid": trip_id, "status": "duplicate"})
                continue
            rider = db.execute(
                "SELECT * FROM riders WHERE card_code = ?", (trip.card_code,)
            ).fetchone()
            if rider is None or not hmac.compare_digest(rider["qr_signature"], trip.qr_signature) or not hmac.compare_digest(
                _signature(trip.card_code), trip.qr_signature
            ):
                results.append({"trip_uuid": trip_id, "status": "invalid_pass"})
                continue
            if not rider["is_active"]:
                results.append({"trip_uuid": trip_id, "status": "inactive_rider"})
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
            inserted = db.execute(
                "INSERT INTO trips (id, rider_id, vehicle_id, fare_cents, scanned_at, synced_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
                (
                    trip_id,
                    rider["id"],
                    vehicle["id"],
                    fare,
                    scanned_at.astimezone(timezone.utc).isoformat(),
                    datetime.now(timezone.utc).isoformat(),
                ),
            ).rowcount
            if not inserted:
                results.append({"trip_uuid": trip_id, "status": "duplicate"})
                continue
            changed = db.execute(
                "UPDATE riders SET balance_cents = balance_cents - ? WHERE id = ? AND balance_cents >= ?",
                (fare, rider["id"], fare),
            ).rowcount
            if not changed:
                db.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
                results.append({"trip_uuid": trip_id, "status": "insufficient_balance"})
                continue
            results.append({"trip_uuid": trip_id, "status": "accepted"})
        db.commit()
    return {"results": results}


@app.get("/api/admin/summary", dependencies=[Operator])
def admin_summary() -> dict[str, object]:
    today = datetime.now(timezone.utc).date().isoformat()
    with _connect() as db:
        topups = db.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS total FROM topups WHERE substr(created_at, 1, 10) = ?",
            (today,),
        ).fetchone()["total"]
        totals = db.execute(
            "SELECT COUNT(*) AS trip_count, COALESCE(SUM(fare_cents), 0) AS fares "
            "FROM trips WHERE substr(synced_at, 1, 10) = ?",
            (today,),
        ).fetchone()
        trip_count, fares = totals["trip_count"], totals["fares"]
        rider_count = db.execute(
            "SELECT COUNT(*) AS rider_count FROM riders WHERE is_active = 1"
        ).fetchone()["rider_count"]
        earnings = db.execute(
            "SELECT v.plate_number, v.route_name, COUNT(t.id) AS trip_count, "
            "COALESCE(SUM(t.fare_cents), 0) AS fare_cents FROM vehicles v "
            "LEFT JOIN trips t ON t.vehicle_id = v.id AND substr(t.synced_at, 1, 10) = ? "
            "GROUP BY v.id ORDER BY v.plate_number",
            (today,),
        ).fetchall()
        recent = db.execute(
            "SELECT t.id, r.full_name, r.card_code, v.plate_number, t.fare_cents, t.scanned_at "
            "FROM trips t JOIN riders r ON r.id = t.rider_id JOIN vehicles v ON v.id = t.vehicle_id "
            "ORDER BY t.synced_at DESC LIMIT 20"
        ).fetchall()
    return {
        "date_utc": today,
        "topups_today": _cents_to_money(topups),
        "fares_today": _cents_to_money(fares),
        "rides_today": trip_count,
        "active_riders": rider_count,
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
                "card_code": row["card_code"],
                "vehicle_plate": row["plate_number"],
                "fare": _cents_to_money(row["fare_cents"]),
                "scanned_at": row["scanned_at"],
            }
            for row in recent
        ],
    }


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
