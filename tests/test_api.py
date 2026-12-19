import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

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
    monkeypatch.setattr(main, "GOOGLE_CLIENT_ID", "")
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


def test_google_sign_in_verifies_nonce_and_creates_account(client, monkeypatch):
    client_id = "tapfare-test-client.apps.googleusercontent.com"
    monkeypatch.setattr(main, "GOOGLE_CLIENT_ID", client_id)
    assert client.get("/api/auth/google/config").json() == {
        "enabled": True,
        "client_id": client_id,
    }

    claims = {
        "sub": "google-user-001",
        "email": "Google.Rider@example.com",
        "email_verified": True,
        "name": "Google Rider",
    }

    def fake_verify(*args, **kwargs):
        assert args[0] == "test-google-id-token"
        assert kwargs["audience"] == client_id
        return claims

    monkeypatch.setattr(main, "verify_oauth2_token", fake_verify)
    assert client.post(
        "/api/auth/google",
        json={"credential": "test-google-id-token"},
    ).status_code == 401

    client.get("/api/auth/google/nonce")
    claims["nonce"] = "wrong-nonce"
    rejected = client.post(
        "/api/auth/google",
        json={"credential": "test-google-id-token"},
    )
    assert rejected.status_code == 401

    nonce = client.get("/api/auth/google/nonce").json()["nonce"]
    claims["nonce"] = nonce
    signed_in = client.post(
        "/api/auth/google",
        json={"credential": "test-google-id-token"},
    )
    assert signed_in.status_code == 200
    assert "httponly" in signed_in.headers["set-cookie"].lower()
    assert signed_in.json()["user"]["email"] == "google.rider@example.com"
    assert client.get("/api/auth/session").json()["authenticated"] is True
    with main._connect() as db:
        accounts = db.execute(
            "SELECT id, email, full_name, google_sub, password_hash FROM rider_accounts "
            "WHERE google_sub = ?",
            ("google-user-001",),
        ).fetchall()
    assert len(accounts) == 1
    assert accounts[0]["email"] == "google.rider@example.com"
    assert accounts[0]["full_name"] == "Google Rider"
    assert "$" in accounts[0]["password_hash"]


def test_google_sign_in_links_verified_email_to_existing_account(client, monkeypatch):
    existing = register_account(client, "same@example.com").json()["user"]
    client_id = "tapfare-test-client.apps.googleusercontent.com"
    monkeypatch.setattr(main, "GOOGLE_CLIENT_ID", client_id)
    claims = {
        "sub": "google-user-existing",
        "email": "same@example.com",
        "email_verified": True,
        "name": "Same Person",
    }
    def fake_verify(*args, **kwargs):
        assert args[0] == "test-google-id-token"
        assert kwargs["audience"] == client_id
        return claims

    monkeypatch.setattr(main, "verify_oauth2_token", fake_verify)
    nonce = client.get("/api/auth/google/nonce").json()["nonce"]
    claims["nonce"] = nonce
    response = client.post("/api/auth/google", json={"credential": "test-google-id-token"})
    assert response.status_code == 200
    assert response.json()["user"]["id"] == existing["id"]
    with main._connect() as db:
        account_count = db.execute("SELECT COUNT(*) AS count FROM rider_accounts").fetchone()["count"]
        linked_sub = db.execute(
            "SELECT google_sub FROM rider_accounts WHERE id = ?",
            (existing["id"],),
        ).fetchone()["google_sub"]
    assert account_count == 1
    assert linked_sub == "google-user-existing"
    client.post("/api/auth/logout")
    password_login = client.post(
        "/api/auth/login",
        json={"email": "same@example.com", "password": "safe-passphrase-1"},
    )
    assert password_login.status_code == 200
    assert password_login.json()["user"]["id"] == existing["id"]


def test_google_sign_in_is_optional_without_client_id(client):
    assert client.get("/api/auth/google/config").json() == {"enabled": False, "client_id": ""}
    assert client.get("/api/auth/google/nonce").status_code == 503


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


def test_toto_sync_sorts_events_and_retries_without_double_charging(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "100.00")
    add_vehicle(client)
    started_at = datetime.now(timezone.utc)
    tap_on = {
        "event_id": str(uuid.uuid4()),
        "token": card["qr_token"],
        "bus_id": "ABC-1234",
        "trip_id": "run-2026-12-19",
        "lat": 14.5995,
        "lng": 120.9842,
        "scanned_at": started_at.isoformat(),
    }
    tap_off = {
        "event_id": str(uuid.uuid4()),
        "token": card["qr_token"],
        "bus_id": "ABC-1234",
        "trip_id": "run-2026-12-19",
        "lat": 14.5547,
        "lng": 121.0244,
        "scanned_at": (started_at + timedelta(minutes=2)).isoformat(),
    }

    response = client.post(
        "/taps/sync",
        headers={"X-Operator-Key": KEY},
        json={"events": [tap_off, tap_on]},
    )
    assert response.status_code == 200
    results = response.json()["results"]
    assert [item["event_id"] for item in results] == [tap_on["event_id"], tap_off["event_id"]]
    assert results[0]["action"] == "tap_on"
    assert results[1]["action"] == "tap_off"
    expected_distance = main.haversine_km(14.5995, 120.9842, 14.5547, 121.0244)
    expected_fare = main.calculate_toto_fare(expected_distance)
    assert results[1]["distance_km"] == round(expected_distance, 2)
    assert results[1]["fare_amount"] == f"{expected_fare:.2f}"
    assert results[1]["low_balance"] is False

    retry = client.post(
        "/taps/sync",
        headers={"X-Operator-Key": KEY},
        json={"events": [tap_on, tap_off]},
    )
    assert [item["status"] for item in retry.json()["results"]] == ["duplicate", "duplicate"]
    with main._connect() as db:
        balance = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["card_id"],)).fetchone()
        stored_trip = db.execute("SELECT status, fare_amount FROM trips").fetchone()
        event_count = db.execute("SELECT COUNT(*) AS count FROM tap_events").fetchone()["count"]
        fare_count = db.execute(
            "SELECT COUNT(*) AS count FROM ledger_entries WHERE card_id = ? AND kind = 'fare'",
            (card["card_id"],),
        ).fetchone()["count"]
    assert balance["balance_cents"] == 10000 - int(expected_fare * 100)
    assert stored_trip["status"] == "closed"
    assert event_count == 2
    assert fare_count == 1
    summary = client.get("/api/admin/summary", headers=HEADERS).json()
    assert summary["fares_today"] == f"{expected_fare:.2f}"
    assert summary["rides_today"] == 1
    assert summary["recent_trips"][0]["vehicle_plate"] == "ABC-1234"


def test_toto_fare_cap_allows_low_balance_and_flags_it(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "10.00")
    bus_id = "XYZ-999"
    trip_id = "long-run"
    started_at = datetime.now(timezone.utc)
    events = [
        {
            "event_id": str(uuid.uuid4()),
            "token": card["qr_token"],
            "bus_id": bus_id,
            "trip_id": trip_id,
            "lat": 14.5,
            "lng": 120.9,
            "scanned_at": started_at.isoformat(),
        },
        {
            "event_id": str(uuid.uuid4()),
            "token": card["qr_token"],
            "bus_id": bus_id,
            "trip_id": trip_id,
            "lat": 15.5,
            "lng": 120.9,
            "scanned_at": (started_at + timedelta(hours=1)).isoformat(),
        },
    ]
    response = client.post("/taps/sync", headers=HEADERS, json=events)
    assert response.status_code == 200
    tap_off = response.json()["results"][1]
    assert tap_off["fare_amount"] == "60.00"
    assert tap_off["low_balance"] is True
    assert tap_off["balance"] == "-50.00"
    with main._connect() as db:
        balance = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["card_id"],)).fetchone()
    assert balance["balance_cents"] == -5000


def test_toto_uses_base_fare_when_gps_is_missing(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "50.00")
    started_at = datetime.now(timezone.utc)
    events = [
        {
            "event_id": str(uuid.uuid4()),
            "token": card["qr_token"],
            "bus_id": "NO-GPS",
            "trip_id": "missing-location-run",
            "lat": None,
            "lng": None,
            "scanned_at": started_at.isoformat(),
        },
        {
            "event_id": str(uuid.uuid4()),
            "token": card["qr_token"],
            "bus_id": "NO-GPS",
            "trip_id": "missing-location-run",
            "lat": None,
            "lng": None,
            "scanned_at": (started_at + timedelta(minutes=5)).isoformat(),
        },
    ]
    response = client.post("/taps/sync", headers=HEADERS, json={"events": events})
    tap_off = response.json()["results"][1]
    assert tap_off["distance_km"] is None
    assert tap_off["fare_amount"] == "15.00"


def test_close_bus_trip_charges_open_rides_once(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "100.00")
    event = {
        "event_id": str(uuid.uuid4()),
        "token": card["qr_token"],
        "bus_id": "ABC-1234",
        "trip_id": "end-of-shift-run",
        "lat": None,
        "lng": None,
        "scanned_at": datetime.now(timezone.utc).isoformat(),
    }
    opened = client.post("/taps/sync", headers=HEADERS, json={"events": [event]})
    assert opened.json()["results"][0]["action"] == "tap_on"
    assert client.post("/trips/close", json={"bus_id": "ABC-1234", "trip_id": "end-of-shift-run"}).status_code == 401

    response = client.post(
        "/trips/close",
        headers={"X-Operator-Key": KEY},
        json={"bus_id": "ABC-1234", "trip_id": "end-of-shift-run"},
    )
    assert response.status_code == 200
    assert response.json()["missed_tap_off_count"] == 1
    assert response.json()["fare_amount"] == "60.00"
    again = client.post(
        "/trips/close",
        headers=HEADERS,
        json={"bus_id": "ABC-1234", "trip_id": "end-of-shift-run"},
    )
    assert again.json()["missed_tap_off_count"] == 0
    with main._connect() as db:
        trip = db.execute("SELECT status, fare_amount FROM trips").fetchone()
        balance = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["card_id"],)).fetchone()
        fares = db.execute(
            "SELECT COUNT(*) AS count FROM ledger_entries WHERE card_id = ? AND kind = 'fare'",
            (card["card_id"],),
        ).fetchone()["count"]
    assert trip["status"] == "missed_tap_off"
    assert trip["fare_amount"] == 60
    assert balance["balance_cents"] == 4000
    assert fares == 1


def test_startup_migrates_legacy_trips_and_allows_toto_negative_balance(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy-fares.db"
    connection = sqlite3.connect(database_path)
    connection.executescript(
        """
        CREATE TABLE rider_accounts (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            full_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE cards (
            id TEXT PRIMARY KEY,
            user_id TEXT REFERENCES rider_accounts(id) ON DELETE SET NULL,
            claim_code_hash TEXT,
            claim_attempts INTEGER NOT NULL DEFAULT 0,
            claimed_at TEXT,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'frozen', 'replaced')),
            token_version INTEGER NOT NULL DEFAULT 1,
            balance_cents BIGINT NOT NULL DEFAULT 0 CHECK (balance_cents >= 0),
            replaced_by_card_id TEXT REFERENCES cards(id),
            legacy_qr_signature TEXT,
            legacy_owner_name TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX cards_user_id_idx ON cards(user_id);
        CREATE TABLE trips (
            id TEXT PRIMARY KEY,
            rider_id TEXT NOT NULL REFERENCES riders(id),
            vehicle_id TEXT NOT NULL REFERENCES vehicles(id),
            fare_cents INTEGER NOT NULL,
            scanned_at TEXT NOT NULL,
            synced_at TEXT NOT NULL
        );
        CREATE INDEX trips_scanned_at_idx ON trips(scanned_at);
        """
    )
    connection.commit()
    connection.close()

    monkeypatch.setattr(main, "DB_PATH", database_path)
    monkeypatch.setattr(main, "DATABASE_URL", None)
    main._init_db()

    with main._connect() as db:
        legacy_columns = main._table_columns(db, "legacy_trips")
        toto_columns = main._table_columns(db, "trips")
        account_columns = main._table_columns(db, "rider_accounts")
        db.execute(
            "INSERT INTO cards (id, created_at, balance_cents) VALUES (?, ?, ?)",
            ("BUS-MIGRATED", datetime.now(timezone.utc).isoformat(), -250),
        )
        negative_balance = db.execute(
            "SELECT balance_cents FROM cards WHERE id = ?",
            ("BUS-MIGRATED",),
        ).fetchone()["balance_cents"]
        broken_foreign_keys = db.execute("PRAGMA foreign_key_check").fetchall()
    assert "rider_id" in legacy_columns
    assert {"trip_id", "bus_trip_id", "status"}.issubset(toto_columns)
    assert "google_sub" in account_columns
    assert negative_balance == -250
    assert broken_foreign_keys == []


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
            "INSERT INTO legacy_trips (id, rider_id, vehicle_id, fare_cents, scanned_at, synced_at) "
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
    legacy_tap = client.post(
        "/taps/sync",
        headers=HEADERS,
        json={
            "events": [
                {
                    "event_id": str(uuid.uuid4()),
                    "token": f"{card_id}.{signature}",
                    "bus_id": "LEG-123",
                    "trip_id": "legacy-qr-run",
                    "lat": None,
                    "lng": None,
                    "scanned_at": datetime.now(timezone.utc).isoformat(),
                }
            ]
        },
    )
    assert legacy_tap.json()["results"][0]["action"] == "tap_on"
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
