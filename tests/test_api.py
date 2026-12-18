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
    with TestClient(main.app, base_url="https://testserver") as test_client:
        yield test_client


def register_account(client, email="rider@example.com"):
    return client.post(
        "/api/auth/register",
        json={"email": email, "full_name": "A Rider", "password": "safe-passphrase-1"},
    )


def issue_card(client):
    return client.post("/api/operator/cards", headers=HEADERS)


def load_card(client, card_id, amount, key=None):
    return client.post(
        "/api/cashier/topup",
        headers=HEADERS,
        json={
            "card_id": card_id,
            "amount": amount,
            "payment_method": "CASH",
            "cashier_name": "Mina",
            "idempotency_key": str(key or uuid.uuid4()),
        },
    )


def add_vehicle(client, plate="ABC-1234", fare="15.00"):
    return client.post(
        "/api/admin/vehicles",
        headers=HEADERS,
        json={"plate_number": plate, "route_name": "Loop", "flat_fare": fare},
    )


def test_staff_portal_is_separate_from_rider_home(client):
    rider_page = client.get("/")
    staff_page = client.get("/staff")

    assert rider_page.status_code == 200
    assert staff_page.status_code == 200
    assert 'href="#staff-access"' not in rider_page.text
    assert 'id="staff-access" class="panel" hidden' in rider_page.text
    assert 'id="rider-auth" hidden' in rider_page.text
    assert staff_page.text == rider_page.text


def sync_trip(client, card, plate="ABC-1234", trip_id=None):
    return client.post(
        "/api/offline-sync/trips",
        headers=HEADERS,
        json={
            "trips": [
                {
                    "trip_uuid": str(trip_id or uuid.uuid4()),
                    "qr_token": card["qr_token"],
                    "vehicle_plate": plate,
                    "scanned_at": datetime.now(timezone.utc).isoformat(),
                }
            ]
        },
    )


def test_account_registration_claims_card_and_hides_credentials(client):
    assert client.get("/api/cards/mine").status_code == 401
    assert client.get("/api/auth/session").json() == {"authenticated": False, "user": None}
    issued = issue_card(client)
    assert issued.status_code == 201
    card = issued.json()
    assert card["qr_token"].startswith(f"v1.{card['card_id']}.1.")
    qr_image = client.get(f"/api/cards/{card['card_id']}/qr")
    assert qr_image.headers["content-type"] == "image/png"
    assert qr_image.headers["cache-control"] == "no-store"

    registered = register_account(client)
    assert registered.status_code == 201
    assert "httponly" in registered.headers["set-cookie"].lower()
    assert registered.headers["cache-control"] == "no-store"
    assert client.get("/api/auth/session").json()["authenticated"] is True
    assert client.get("/api/cards/mine").json()["cards"] == []

    claimed = client.post(
        "/api/cards/claim",
        json={"qr_token": card["qr_token"], "claim_code": card["claim_code"]},
    )
    assert claimed.status_code == 200
    mine = client.get("/api/cards/mine").json()
    assert mine["user"]["email"] == "rider@example.com"
    assert mine["cards"][0]["card_id"] == card["card_id"]
    assert mine["cards"][0]["balance"] == "0.00"
    with main._connect() as db:
        password_hash = db.execute(
            "SELECT password_hash FROM rider_accounts WHERE email = ?",
            ("rider@example.com",),
        ).fetchone()["password_hash"]
        session_hash = db.execute("SELECT token_hash FROM rider_sessions").fetchone()["token_hash"]
    assert password_hash != "safe-passphrase-1"
    assert len(session_hash) == 64

    duplicate_email = register_account(client)
    assert duplicate_email.status_code == 409
    assert "password_hash" not in duplicate_email.text


def test_operator_can_generate_and_riders_can_claim_card_batches(client):
    unauthenticated = client.post("/api/operator/cards/batch", json={"count": 2})
    assert unauthenticated.status_code == 401
    assert client.get("/api/operator/cards").status_code == 401
    too_many = client.post(
        "/api/operator/cards/batch",
        headers=HEADERS,
        json={"count": 101},
    )
    assert too_many.status_code == 422

    response = client.post(
        "/api/operator/cards/batch",
        headers=HEADERS,
        json={"count": 3},
    )
    assert response.status_code == 201
    result = response.json()
    cards = result["cards"]
    assert result["count"] == 3
    assert len({card["card_id"] for card in cards}) == 3
    assert all(main._verify_qr_token(card["qr_token"]) == (card["card_id"], 1) for card in cards)
    assert all(len(card["claim_code"]) == 6 and card["claim_code"].isdigit() for card in cards)
    with main._connect() as db:
        stored_hashes = {
            row["id"]: row["claim_code_hash"]
            for row in db.execute(
                "SELECT id, claim_code_hash FROM cards WHERE id IN (?, ?, ?)",
                tuple(card["card_id"] for card in cards),
            ).fetchall()
        }
    assert all(
        stored_hashes[card["card_id"]] != card["claim_code"]
        and "$" in stored_hashes[card["card_id"]]
        for card in cards
    )
    stock = client.get(
        "/api/operator/cards",
        headers=HEADERS,
        params={"status": "unclaimed", "limit": 2},
    ).json()
    assert stock["total"] == 3
    assert len(stock["cards"]) == 2
    assert all(card["claim_code_ready"] for card in stock["cards"])
    searched = client.get(
        "/api/operator/cards",
        headers=HEADERS,
        params={"status": "unclaimed", "search": cards[0]["card_id"]},
    ).json()
    assert searched["total"] == 1
    assert searched["cards"][0]["card_id"] == cards[0]["card_id"]

    register_account(client)
    for card in cards[:1]:
        claimed = client.post(
            "/api/cards/claim",
            json={"qr_token": card["qr_token"], "claim_code": card["claim_code"]},
        )
        assert claimed.status_code == 200
    assert client.get(
        "/api/operator/cards",
        headers=HEADERS,
        params={"status": "unclaimed"},
    ).json()["total"] == 2
    claimed_inventory = client.get(
        "/api/operator/cards",
        headers=HEADERS,
        params={"status": "claimed"},
    ).json()
    assert claimed_inventory["total"] == 1
    assert claimed_inventory["cards"][0]["owner_name"] == "A Rider"

    for card in cards[1:]:
        claimed = client.post(
            "/api/cards/claim",
            json={"qr_token": card["qr_token"], "claim_code": card["claim_code"]},
        )
        assert claimed.status_code == 200
    assert {card["card_id"] for card in client.get("/api/cards/mine").json()["cards"]} == {
        card["card_id"] for card in cards
    }
    last_page = client.get(
        "/api/operator/cards",
        headers=HEADERS,
        params={"status": "all", "limit": 2, "offset": 2},
    ).json()
    assert last_page["total"] == 3
    assert len(last_page["cards"]) == 1

    legacy_card = issue_card(client).json()
    with main._connect() as db:
        db.execute(
            "UPDATE cards SET legacy_owner_name = ? WHERE id = ?",
            ("Legacy Rider", legacy_card["card_id"]),
        )
        db.commit()
    assert client.get(
        "/api/operator/cards",
        headers=HEADERS,
        params={"status": "unclaimed"},
    ).json()["total"] == 0
    legacy_inventory = client.get(
        "/api/operator/cards",
        headers=HEADERS,
        params={"status": "claimed", "search": legacy_card["card_id"]},
    ).json()
    assert legacy_inventory["total"] == 1
    assert legacy_inventory["cards"][0]["owner_name"] == "Legacy Rider"


def test_login_logout_and_operator_routes_are_separate(client):
    register_account(client)
    client.post("/api/auth/logout")
    assert client.get("/api/cards/mine").status_code == 401

    logged_in = client.post(
        "/api/auth/login",
        json={"email": "RIDER@example.com", "password": "safe-passphrase-1"},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert logged_in.status_code == 200
    assert "secure" in logged_in.headers["set-cookie"].lower()
    assert client.get("/api/cards/mine").status_code == 200
    assert client.get("/api/admin/summary").status_code == 401
    assert client.get("/api/offline-sync/riders").status_code == 401

    client.post("/api/auth/logout")
    assert client.get("/api/cards/mine").status_code == 401
    bad_login = client.post(
        "/api/auth/login",
        json={"email": "rider@example.com", "password": "wrong-password"},
    )
    assert bad_login.status_code == 401


def test_claim_attempt_limit_and_operator_code_reset(client):
    card = issue_card(client).json()
    register_account(client)
    wrong_code = "000000" if card["claim_code"] != "000000" else "000001"

    for _ in range(4):
        response = client.post(
            "/api/cards/claim",
            json={"qr_token": card["qr_token"], "claim_code": wrong_code},
        )
        assert response.status_code == 401
    locked = client.post(
        "/api/cards/claim",
        json={"qr_token": card["qr_token"], "claim_code": wrong_code},
    )
    assert locked.status_code == 429
    correct_but_locked = client.post(
        "/api/cards/claim",
        json={"qr_token": card["qr_token"], "claim_code": card["claim_code"]},
    )
    assert correct_but_locked.status_code == 429

    reset = client.post(
        f"/api/operator/cards/{card['card_id']}/claim-code",
        headers=HEADERS,
    )
    assert reset.status_code == 200
    claimed = client.post(
        "/api/cards/claim",
        json={"qr_token": card["qr_token"], "claim_code": reset.json()["claim_code"]},
    )
    assert claimed.status_code == 200


def test_topups_are_idempotent_and_respect_balance_cap(client):
    card = issue_card(client).json()
    key = uuid.uuid4()
    first = load_card(client, card["card_id"], "5000.00", key)
    replay = load_card(client, card["card_id"], "5000.00", key)
    assert first.status_code == 200
    assert first.json()["balance"] == "5000.00"
    assert replay.status_code == 200
    assert replay.json()["duplicate"] is True
    assert replay.json()["balance"] == "5000.00"

    over_cap = load_card(client, card["card_id"], "0.01")
    assert over_cap.status_code == 422
    summary = client.get("/api/admin/summary", headers=HEADERS).json()
    assert summary["topups_today"] == "5000.00"
    assert summary["active_cards"] == 1


def test_offline_taps_are_atomic_idempotent_and_use_server_fare(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "100.00")
    assert add_vehicle(client).status_code == 201
    trip_id = uuid.uuid4()

    first = sync_trip(client, card, trip_id=trip_id)
    second = sync_trip(client, card, trip_id=trip_id)
    assert first.json()["results"] == [{"trip_uuid": str(trip_id), "status": "accepted"}]
    assert second.json()["results"] == [{"trip_uuid": str(trip_id), "status": "duplicate"}]

    with main._connect() as db:
        balance = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["card_id"],)).fetchone()[0]
        ledger_total = db.execute(
            "SELECT SUM(amount_cents) FROM ledger_entries WHERE card_id = ?",
            (card["card_id"],),
        ).fetchone()[0]
        assert balance == ledger_total == 8500


def test_freeze_and_reissue_preserve_balance_and_invalidate_old_qr(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "25.00")
    register_account(client)
    claimed = client.post(
        "/api/cards/claim",
        json={"qr_token": card["qr_token"], "claim_code": card["claim_code"]},
    )
    assert claimed.status_code == 200

    frozen = client.post(f"/api/cards/{card['card_id']}/freeze")
    assert frozen.json()["status"] == "frozen"
    assert add_vehicle(client).status_code == 201
    rejected = sync_trip(client, card)
    assert rejected.json()["results"][0]["status"] == "inactive_card"

    unfrozen = client.post(f"/api/cards/{card['card_id']}/freeze")
    assert unfrozen.json()["status"] == "active"
    replacement = client.post(f"/api/cards/{card['card_id']}/reissue")
    assert replacement.status_code == 200
    new_card = replacement.json()
    assert new_card["card_id"] != card["card_id"]
    assert new_card["balance"] == "25.00"
    assert new_card["qr_token"].startswith(f"v1.{new_card['card_id']}.1.")
    assert client.post(f"/api/cards/{card['card_id']}/reissue").status_code == 409
    assert sync_trip(client, card).json()["results"][0]["status"] == "inactive_card"

    mine = client.get("/api/cards/mine").json()["cards"]
    assert {item["status"] for item in mine} == {"active", "replaced"}
    assert sum(int(float(item["balance"]) * 100) for item in mine) == 2500


def test_rider_cannot_manage_another_account_card(client):
    card = issue_card(client).json()
    register_account(client)
    claimed = client.post(
        "/api/cards/claim",
        json={"qr_token": card["qr_token"], "claim_code": card["claim_code"]},
    )
    assert claimed.status_code == 200

    register_account(client, "other@example.com")
    assert client.get("/api/cards/mine").json()["cards"] == []
    assert client.post(f"/api/cards/{card['card_id']}/freeze").status_code == 404
    assert client.post(f"/api/cards/{card['card_id']}/reissue").status_code == 404


def test_forged_qr_tokens_cannot_charge_cards(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "30.00")
    assert add_vehicle(client, plate="XYZ-999", fare="10.00").status_code == 201
    forged = dict(card)
    forged["qr_token"] = card["qr_token"][:-1] + ("A" if card["qr_token"][-1] != "A" else "B")
    response = sync_trip(client, forged, plate="XYZ-999")
    assert response.json()["results"][0]["status"] == "invalid_pass"
    forged["qr_token"] = f"v1.{card['card_id']}.1.☃"
    non_ascii = sync_trip(client, forged, plate="XYZ-999")
    assert non_ascii.json()["results"][0]["status"] == "invalid_pass"
    assert load_card(client, card["card_id"], "1.00").status_code == 200


def test_legacy_card_migration_preserves_balance_and_history(client):
    rider_id = str(uuid.uuid4())
    card_id = "BUS-LEGACY12345678"
    vehicle_id = str(uuid.uuid4())
    old_trip_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    signature = main._legacy_signature(card_id)

    with main._connect() as db:
        db.execute(
            "INSERT INTO riders (id, full_name, card_code, qr_signature, balance_cents, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (rider_id, "Legacy Rider", card_id, signature, 8500, now),
        )
        db.execute(
            "INSERT INTO topups (id, rider_id, amount_cents, payment_method, cashier_name, created_at) "
            "VALUES (?, ?, ?, 'CASH', 'Desk', ?)",
            (str(uuid.uuid4()), rider_id, 10000, now),
        )
        db.execute(
            "INSERT INTO vehicles (id, plate_number, route_name, flat_fare_cents) VALUES (?, ?, ?, ?)",
            (vehicle_id, "LEG-123", "Legacy route", 1500),
        )
        db.execute(
            "INSERT INTO trips (id, rider_id, vehicle_id, fare_cents, scanned_at, synced_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (old_trip_id, rider_id, vehicle_id, 1500, now, now),
        )
        main._migrate_legacy_cards(db)
        main._migrate_legacy_cards(db)
        card = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card_id,)).fetchone()
        total = db.execute(
            "SELECT SUM(amount_cents) FROM ledger_entries WHERE card_id = ?",
            (card_id,),
        ).fetchone()[0]
        migrated_trip = db.execute("SELECT id FROM card_trips WHERE id = ?", (old_trip_id,)).fetchone()

    assert card["balance_cents"] == total == 8500
    assert migrated_trip["id"] == old_trip_id
    roster = client.get("/api/offline-sync/riders", headers=HEADERS).json()["riders"]
    legacy = next(item for item in roster if item["card_id"] == card_id)
    assert legacy["qr_signature"] == signature
    assert legacy["full_name"] == "Legacy Rider"
    pending_legacy_trip = client.post(
        "/api/offline-sync/trips",
        headers=HEADERS,
        json={
            "trips": [
                {
                    "trip_uuid": str(uuid.uuid4()),
                    "card_code": card_id,
                    "qr_signature": signature,
                    "vehicle_plate": "LEG-123",
                    "scanned_at": datetime.now(timezone.utc).isoformat(),
                }
            ]
        },
    )
    assert pending_legacy_trip.json()["results"][0]["status"] == "accepted"
    with main._connect() as db:
        updated_balance = db.execute(
            "SELECT balance_cents FROM cards WHERE id = ?",
            (card_id,),
        ).fetchone()["balance_cents"]
    assert updated_balance == 7000

    reset = client.post(
        f"/api/operator/cards/{card_id}/claim-code",
        headers=HEADERS,
    )
    assert reset.status_code == 200
    register_account(client, "legacy-rider@example.com")
    claimed = client.post(
        "/api/cards/claim",
        json={"qr_token": reset.json()["qr_token"], "claim_code": reset.json()["claim_code"]},
    )
    assert claimed.status_code == 200
    old_qr_rejected = client.post(
        "/api/offline-sync/trips",
        headers=HEADERS,
        json={
            "trips": [
                {
                    "trip_uuid": str(uuid.uuid4()),
                    "card_code": card_id,
                    "qr_signature": signature,
                    "vehicle_plate": "LEG-123",
                    "scanned_at": datetime.now(timezone.utc).isoformat(),
                }
            ]
        },
    )
    assert old_qr_rejected.json()["results"][0]["status"] == "invalid_pass"


def test_postgres_adapter_translates_placeholders_and_transaction_start():
    class FakeConnection:
        def __init__(self):
            self.calls = []

        def execute(self, query, params=()):
            self.calls.append((query, params))
            return None

    connection = FakeConnection()
    db = main.DatabaseConnection(connection, postgres=True)
    db.execute("SELECT id FROM cards WHERE id = ?", ("card-id",))
    db.execute("BEGIN IMMEDIATE")
    assert connection.calls == [
        ("SELECT id FROM cards WHERE id = %s", ("card-id",)),
        ("BEGIN", ()),
    ]
