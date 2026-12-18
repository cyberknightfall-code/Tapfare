import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import main

KEY = "test-operator-key"
HEADERS = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", tmp_path / "fares.db")
    monkeypatch.setattr(main, "DATABASE_URL", None)
    monkeypatch.setattr(main, "OPERATOR_API_KEY", KEY)
    monkeypatch.setattr(main, "QR_SECRET", "test-qr-secret")
    with TestClient(main.app) as test_client:
        yield test_client


def test_register_topup_and_public_balance(client):
    created = client.post(
        "/api/cashier/register",
        headers=HEADERS,
        json={"full_name": "Alex Rider", "initial_load": "50.00"},
    )
    assert created.status_code == 201
    rider = created.json()
    assert rider["balance"] == "50.00"
    assert len(rider["card_code"]) > 10
    assert rider["qr_payload"].startswith(f"{rider['card_code']}|")
    qr_image = client.get(f"/api/rider/{rider['card_code']}/qr")
    assert qr_image.status_code == 200
    assert qr_image.headers["content-type"] == "image/png"

    loaded = client.post(
        "/api/cashier/topup",
        headers=HEADERS,
        json={
            "card_code": rider["card_code"],
            "amount": "10.25",
            "payment_method": "CASH",
            "cashier_name": "Mina",
        },
    )
    assert loaded.status_code == 200
    assert client.get(f"/api/rider/{rider['card_code']}").json()["balance"] == "60.25"
    summary = client.get("/api/admin/summary", headers=HEADERS).json()
    assert summary["topups_today"] == "60.25"
    assert summary["active_riders"] == 1


def test_operator_endpoints_require_key(client):
    response = client.get("/api/offline-sync/riders")
    assert response.status_code == 401


def test_postgres_adapter_translates_placeholders_and_transaction_start():
    class FakeConnection:
        def __init__(self):
            self.calls = []

        def execute(self, query, params=()):
            self.calls.append((query, params))
            return None

    connection = FakeConnection()
    db = main.DatabaseConnection(connection, postgres=True)
    db.execute("SELECT id FROM riders WHERE id = ?", ("rider-id",))
    db.execute("BEGIN IMMEDIATE")
    assert connection.calls == [
        ("SELECT id FROM riders WHERE id = %s", ("rider-id",)),
        ("BEGIN", ()),
    ]


def test_trip_sync_uses_server_fare_and_is_idempotent(client):
    rider = client.post(
        "/api/cashier/register",
        headers=HEADERS,
        json={"full_name": "Sam Rider", "initial_load": "100.00"},
    ).json()
    vehicle = client.post(
        "/api/admin/vehicles",
        headers=HEADERS,
        json={"plate_number": "ABC-1234", "route_name": "Loop", "flat_fare": "15.00"},
    )
    assert vehicle.status_code == 201
    trip_id = str(uuid.uuid4())
    trip = {
        "trip_uuid": trip_id,
        "card_code": rider["card_code"],
        "qr_signature": rider["qr_payload"].split("|")[1],
        "vehicle_plate": "ABC-1234",
        "scanned_at": datetime.now(timezone.utc).isoformat(),
        "fare_amount": "0.01",
    }
    first = client.post("/api/offline-sync/trips", headers=HEADERS, json={"trips": [trip]})
    second = client.post("/api/offline-sync/trips", headers=HEADERS, json={"trips": [trip]})
    assert first.json()["results"] == [{"trip_uuid": trip_id, "status": "accepted"}]
    assert second.json()["results"] == [{"trip_uuid": trip_id, "status": "duplicate"}]
    assert client.get(f"/api/rider/{rider['card_code']}").json()["balance"] == "85.00"


def test_trip_sync_does_not_allow_negative_balance(client):
    rider = client.post(
        "/api/cashier/register",
        headers=HEADERS,
        json={"full_name": "Low Balance", "initial_load": "12.00"},
    ).json()
    client.post(
        "/api/admin/vehicles",
        headers=HEADERS,
        json={"plate_number": "LOW-123", "route_name": "Short route", "flat_fare": "15.00"},
    )
    response = client.post(
        "/api/offline-sync/trips",
        headers=HEADERS,
        json={
            "trips": [
                {
                    "trip_uuid": str(uuid.uuid4()),
                    "card_code": rider["card_code"],
                    "qr_signature": rider["qr_payload"].split("|")[1],
                    "vehicle_plate": "LOW-123",
                    "scanned_at": datetime.now(timezone.utc).isoformat(),
                }
            ]
        },
    )
    assert response.json()["results"][0]["status"] == "insufficient_balance"
    assert client.get(f"/api/rider/{rider['card_code']}").json()["balance"] == "12.00"


def test_trip_sync_rejects_forged_signature(client):
    rider = client.post(
        "/api/cashier/register",
        headers=HEADERS,
        json={"full_name": "Taylor Rider", "initial_load": "30"},
    ).json()
    client.post(
        "/api/admin/vehicles",
        headers=HEADERS,
        json={"plate_number": "XYZ-999", "route_name": "Town", "flat_fare": "10.00"},
    )
    response = client.post(
        "/api/offline-sync/trips",
        headers=HEADERS,
        json={
            "trips": [
                {
                    "trip_uuid": str(uuid.uuid4()),
                    "card_code": rider["card_code"],
                    "qr_signature": "0" * 64,
                    "vehicle_plate": "XYZ-999",
                    "scanned_at": datetime.now(timezone.utc).isoformat(),
                }
            ]
        },
    )
    assert response.json()["results"][0]["status"] == "invalid_pass"
    assert client.get(f"/api/rider/{rider['card_code']}").json()["balance"] == "30.00"
