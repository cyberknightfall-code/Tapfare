import re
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
    monkeypatch.setattr(main, "GOOGLE_CLIENT_ID", "")
    email_codes = {}
    monkeypatch.setattr(
        main,
        "_send_email_code",
        lambda email, code, purpose: email_codes.__setitem__((email, purpose), code),
    )
    with TestClient(main.app, base_url="https://testserver") as test_client:
        test_client.email_codes = email_codes
        yield test_client


def new_uid():
    return uuid.uuid4().hex.upper()[:16]


def register_account(client, email="rider@example.com"):
    response = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "full_name": "A Rider",
            "password": "safe-passphrase-1",
            "terms_accepted": True,
            "privacy_acknowledged": True,
            "age_confirmed": True,
        },
    )
    if response.status_code == 202:
        code = client.email_codes[(email.lower(), "verify_email")]
        return client.post("/api/auth/verify-email", json={"email": email, "code": code})
    return response


def issue_card(client, card_uid=None):
    return client.post("/api/operator/cards", headers=HEADERS, json={"card_uid": card_uid or new_uid()})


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
    agent_page = client.get("/agent")

    assert rider_page.status_code == 200
    assert staff_page.status_code == 200
    assert 'href="#staff-access"' not in rider_page.text
    assert 'id="staff-access" class="panel" hidden' in rider_page.text
    assert 'id="rider-auth" hidden' in rider_page.text
    assert staff_page.text == rider_page.text

    assert agent_page.status_code == 200
    assert 'id="agent-login-form"' in agent_page.text
    assert "OPERATOR_API_KEY" not in agent_page.text


def sync_trip(client, card, plate="ABC-1234", trip_id=None):
    return client.post(
        "/api/offline-sync/trips",
        headers=HEADERS,
        json={
            "trips": [
                {
                    "trip_uuid": str(trip_id or uuid.uuid4()),
                    "card_uid": card["card_uid"],
                    "secure_token": card["secure_token"],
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
    assert re.fullmatch(r"[0-9A-F]{8,20}", card["card_uid"])
    assert re.fullmatch(r"SC-[0-9A-F]{4}-[0-9A-F]{4}", card["card_number"])
    assert len(card["secure_token"]) == 32

    registered = register_account(client)
    assert registered.status_code == 200
    assert "httponly" in registered.headers["set-cookie"].lower()
    assert registered.headers["cache-control"] == "no-store"
    assert client.get("/api/auth/session").json()["authenticated"] is True
    assert client.get("/api/cards/mine").json()["cards"] == []

    claimed = client.post(
        "/api/cards/claim",
        json={"card_number": card["card_number"], "claim_code": card["claim_code"]},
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


def test_email_verification_is_required_before_rider_login(client):
    response = client.post(
        "/api/auth/register",
        json={
            "email": "verify@example.com",
            "full_name": "Verify Rider",
            "password": "safe-passphrase-1",
            "terms_accepted": True,
            "privacy_acknowledged": True,
            "age_confirmed": True,
        },
    )
    assert response.status_code == 202
    assert response.json()["verification_required"] is True
    assert "set-cookie" not in response.headers
    assert "code" not in response.json()
    pending_login = client.post(
        "/api/auth/login",
        json={"email": "verify@example.com", "password": "safe-passphrase-1"},
    )
    assert pending_login.status_code == 403

    code = client.email_codes[("verify@example.com", "verify_email")]
    invalid = client.post(
        "/api/auth/verify-email",
        json={"email": "verify@example.com", "code": "000000" if code != "000000" else "000001"},
    )
    assert invalid.status_code == 400
    verified = client.post(
        "/api/auth/verify-email",
        json={"email": "verify@example.com", "code": code},
    )
    assert verified.status_code == 200
    assert "httponly" in verified.headers["set-cookie"].lower()
    assert client.get("/api/auth/session").json()["authenticated"] is True


def test_account_deletion_removes_linked_balance_card_and_history(client):
    account = register_account(client)
    card = issue_card(client).json()
    claimed = client.post(
        "/api/cards/claim",
        json={"card_number": card["card_number"], "claim_code": card["claim_code"]},
    )
    assert claimed.status_code == 200
    response = client.request(
        "DELETE",
        "/api/account",
        json={"confirmation": "DELETE", "current_password": "safe-passphrase-1"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "account and linked data deleted"
    assert client.get("/api/auth/session").json()["authenticated"] is False
    with main._connect() as db:
        assert db.execute("SELECT 1 FROM rider_accounts WHERE id = ?", (account.json()["user"]["id"],)).fetchone() is None
        assert db.execute("SELECT 1 FROM cards WHERE id = ?", (card["card_id"],)).fetchone() is None
        assert db.execute("SELECT 1 FROM ledger_entries WHERE card_id = ?", (card["card_id"],)).fetchone() is None


def test_account_deletion_blocks_positive_balance_until_verified_refund(client):
    account = register_account(client)
    card = issue_card(client).json()
    assert client.post(
        "/api/cards/claim",
        json={"card_number": card["card_number"], "claim_code": card["claim_code"]},
    ).status_code == 200
    assert load_card(client, card["card_id"], "50.00").status_code == 200

    deletion = {"confirmation": "DELETE", "current_password": "safe-passphrase-1"}
    blocked = client.request("DELETE", "/api/account", json=deletion)
    assert blocked.status_code == 409
    assert "balance above ₱0" in blocked.json()["detail"]
    assert "jimrudrojas060060@gmail.com" in blocked.json()["detail"]
    assert client.get("/api/auth/session").json()["authenticated"] is True
    with main._connect() as db:
        current = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["card_id"],)).fetchone()
    assert current["balance_cents"] == 5000

    refund_payload = {
        "card_id": card["card_id"],
        "amount": "50.00",
        "fee_amount": "1.25",
        "payment_method": "GCASH_QR",
        "cashier_name": "Operator",
        "reason": "account_closure",
        "idempotency_key": str(uuid.uuid4()),
    }
    refund = client.post("/api/cashier/refund", headers=HEADERS, json=refund_payload)
    assert refund.status_code == 200
    assert refund.json()["balance_debited"] == "50.00"
    assert refund.json()["fee_amount"] == "1.25"
    assert refund.json()["payout_amount"] == "48.75"
    assert refund.json()["balance"] == "0.00"
    duplicate_refund = client.post("/api/cashier/refund", headers=HEADERS, json=refund_payload)
    assert duplicate_refund.status_code == 200
    assert duplicate_refund.json()["status"] == "already_recorded"

    deletion_after_settlement = client.request("DELETE", "/api/account", json=deletion)
    assert deletion_after_settlement.status_code == 200
    with main._connect() as db:
        assert db.execute("SELECT 1 FROM rider_accounts WHERE id = ?", (account.json()["user"]["id"],)).fetchone() is None


def test_legal_pages_and_security_headers_are_available(client):
    for route, heading in (
        ("/privacy", "Privacy Policy"),
        ("/terms", "Terms of Service"),
        ("/refunds", "Refund Policy"),
        ("/cookies", "Cookie and Storage Policy"),
        ("/contact", "Contact and support"),
        ("/delete-account", "Delete your account"),
    ):
        response = client.get(route)
        assert response.status_code == 200
        assert heading in response.text
        assert "X-Content-Type-Options" in response.headers
        assert response.headers["X-Frame-Options"] == "DENY"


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
        json={"credential": "test-google-id-token", "terms_accepted": True, "privacy_acknowledged": True, "age_confirmed": True},
    ).status_code == 401

    client.get("/api/auth/google/nonce")
    claims["nonce"] = "wrong-nonce"
    rejected = client.post(
        "/api/auth/google",
        json={"credential": "test-google-id-token", "terms_accepted": True, "privacy_acknowledged": True, "age_confirmed": True},
    )
    assert rejected.status_code == 401

    nonce = client.get("/api/auth/google/nonce").json()["nonce"]
    claims["nonce"] = nonce
    signed_in = client.post(
        "/api/auth/google",
        json={"credential": "test-google-id-token", "terms_accepted": True, "privacy_acknowledged": True, "age_confirmed": True},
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
    response = client.post(
        "/api/auth/google",
        json={"credential": "test-google-id-token", "terms_accepted": True, "privacy_acknowledged": True, "age_confirmed": True},
    )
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
    unauthenticated = client.post("/api/operator/cards/batch", json={"card_uids": [new_uid(), new_uid()]})
    assert unauthenticated.status_code == 401
    assert client.get("/api/operator/cards").status_code == 401
    too_many = client.post(
        "/api/operator/cards/batch",
        headers=HEADERS,
        json={"card_uids": [f"{index:016X}" for index in range(101)]},
    )
    assert too_many.status_code == 422

    batch_uids = [new_uid() for _ in range(3)]
    response = client.post(
        "/api/operator/cards/batch",
        headers=HEADERS,
        json={"card_uids": batch_uids},
    )
    assert response.status_code == 201
    result = response.json()
    cards = result["cards"]
    assert result["count"] == 3
    assert {card["card_uid"] for card in cards} == set(batch_uids)
    assert all(len(card["secure_token"]) == 32 for card in cards)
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
            json={"card_number": card["card_number"], "claim_code": card["claim_code"]},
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
            json={"card_number": card["card_number"], "claim_code": card["claim_code"]},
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
            json={"card_number": card["card_number"], "claim_code": wrong_code},
        )
        assert response.status_code == 401
    locked = client.post(
        "/api/cards/claim",
        json={"card_number": card["card_number"], "claim_code": wrong_code},
    )
    assert locked.status_code == 429
    correct_but_locked = client.post(
        "/api/cards/claim",
        json={"card_number": card["card_number"], "claim_code": card["claim_code"]},
    )
    assert correct_but_locked.status_code == 429

    reset = client.post(
        f"/api/operator/cards/{card['card_id']}/claim-code",
        headers=HEADERS,
    )
    assert reset.status_code == 200
    claimed = client.post(
        "/api/cards/claim",
        json={"card_number": card["card_number"], "claim_code": reset.json()["claim_code"]},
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


def test_freeze_and_reissue_preserve_balance_and_invalidate_old_credentials(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "25.00")
    register_account(client)
    claimed = client.post(
        "/api/cards/claim",
        json={"card_number": card["card_number"], "claim_code": card["claim_code"]},
    )
    assert claimed.status_code == 200

    frozen = client.post(f"/api/cards/{card['card_id']}/freeze")
    assert frozen.json()["status"] == "frozen"
    assert add_vehicle(client).status_code == 201
    rejected = sync_trip(client, card)
    assert rejected.json()["results"][0]["status"] == "inactive_card"

    unfrozen = client.post(f"/api/cards/{card['card_id']}/freeze")
    assert unfrozen.json()["status"] == "active"
    replacement = client.post(f"/api/cards/{card['card_id']}/reissue", json={"card_uid": new_uid()})
    assert replacement.status_code == 200
    new_card = replacement.json()
    assert new_card["card_id"] != card["card_id"]
    assert new_card["balance"] == "25.00"
    assert len(new_card["secure_token"]) == 32
    assert client.post(
        f"/api/cards/{card['card_id']}/reissue", json={"card_uid": new_uid()}
    ).status_code == 409
    assert sync_trip(client, card).json()["results"][0]["status"] == "inactive_card"

    mine = client.get("/api/cards/mine").json()["cards"]
    assert {item["status"] for item in mine} == {"active", "replaced"}
    assert sum(int(float(item["balance"]) * 100) for item in mine) == 2500


def test_rider_cannot_manage_another_account_card(client):
    card = issue_card(client).json()
    register_account(client)
    claimed = client.post(
        "/api/cards/claim",
        json={"card_number": card["card_number"], "claim_code": card["claim_code"]},
    )
    assert claimed.status_code == 200

    register_account(client, "other@example.com")
    assert client.get("/api/cards/mine").json()["cards"] == []
    assert client.post(f"/api/cards/{card['card_id']}/freeze").status_code == 404
    assert client.post(
        f"/api/cards/{card['card_id']}/reissue", json={"card_uid": new_uid()}
    ).status_code == 404


def test_forged_credentials_cannot_charge_cards(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "30.00")
    assert add_vehicle(client, plate="XYZ-999", fare="10.00").status_code == 201
    forged = dict(card)
    last = card["secure_token"][-1]
    forged["secure_token"] = card["secure_token"][:-1] + ("a" if last != "a" else "b")
    response = sync_trip(client, forged, plate="XYZ-999")
    assert response.json()["results"][0]["status"] == "invalid_pass"
    forged["secure_token"] = "\u2603"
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
        "card_uid": card["card_uid"],
        "secure_token": card["secure_token"],
        "bus_id": "ABC-1234",
        "trip_id": "run-2026-12-19",
        "lat": 14.5995,
        "lng": 120.9842,
        "scanned_at": started_at.isoformat(),
    }
    tap_off = {
        "event_id": str(uuid.uuid4()),
        "card_uid": card["card_uid"],
        "secure_token": card["secure_token"],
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
    assert results[0]["location_name"] == main.resolve_place(14.5995, 120.9842)["location_name"]
    assert results[1]["origin_location"] == main.resolve_place(14.5995, 120.9842)["location_name"]
    assert results[1]["dest_location"] == main.resolve_place(14.5547, 121.0244)["location_name"]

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
    assert summary["recent_trips"][0]["origin_location"] == main.resolve_place(14.5995, 120.9842)["location_name"]
    assert summary["recent_trips"][0]["dest_location"] == main.resolve_place(14.5547, 121.0244)["location_name"]


def test_toto_fare_cap_allows_low_balance_and_flags_it(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "10.00")
    bus_id = "XYZ-999"
    trip_id = "long-run"
    started_at = datetime.now(timezone.utc)
    events = [
        {
            "event_id": str(uuid.uuid4()),
            "card_uid": card["card_uid"],
            "secure_token": card["secure_token"],
            "bus_id": bus_id,
            "trip_id": trip_id,
            "lat": 14.5,
            "lng": 120.9,
            "scanned_at": started_at.isoformat(),
        },
        {
            "event_id": str(uuid.uuid4()),
            "card_uid": card["card_uid"],
            "secure_token": card["secure_token"],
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
    expected_distance = main.haversine_km(14.5, 120.9, 15.5, 120.9)
    expected_fare = main.calculate_toto_fare(expected_distance)
    expected_fare_cents = int(expected_fare * 100)
    assert tap_off["fare_amount"] == f"{expected_fare:.2f}"
    assert tap_off["low_balance"] is True
    assert tap_off["balance"] == main._cents_to_money(1000 - expected_fare_cents)
    with main._connect() as db:
        balance = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["card_id"],)).fetchone()
    assert balance["balance_cents"] == 1000 - expected_fare_cents


def test_toto_uses_base_fare_when_gps_is_missing(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "50.00")
    started_at = datetime.now(timezone.utc)
    events = [
        {
            "event_id": str(uuid.uuid4()),
            "card_uid": card["card_uid"],
            "secure_token": card["secure_token"],
            "bus_id": "NO-GPS",
            "trip_id": "missing-location-run",
            "lat": None,
            "lng": None,
            "scanned_at": started_at.isoformat(),
        },
        {
            "event_id": str(uuid.uuid4()),
            "card_uid": card["card_uid"],
            "secure_token": card["secure_token"],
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
    assert tap_off["location_name"] == main.UNKNOWN_LOCATION_NAME
    assert tap_off["origin_location"] == main.UNKNOWN_LOCATION_NAME
    assert tap_off["dest_location"] == main.UNKNOWN_LOCATION_NAME


def test_resolve_place_maps_coordinates_and_falls_back():
    assert main.resolve_place(None, None) == {
        "city": "Unknown City",
        "barangay": "Unknown Barangay",
        "purok": "Unknown Purok",
        "location_name": main.UNKNOWN_LOCATION_NAME,
        "km": None,
    }
    point = main.PLACE_POINTS[0]
    resolved = main.resolve_place(point["lat"], point["lng"])
    assert resolved["city"] == point["city"]
    assert resolved["barangay"] == point["barangay"]
    assert resolved["purok"] == point["purok"]
    assert resolved["km"] == point["km"]
    assert resolved["location_name"] == f"{point['city']}, {point['barangay']}, {point['purok']}"


def test_close_bus_trip_charges_open_rides_once(client):
    card = issue_card(client).json()
    load_card(client, card["card_id"], "100.00")
    event = {
        "event_id": str(uuid.uuid4()),
        "card_uid": card["card_uid"],
        "secure_token": card["secure_token"],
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
    max_fare_cents = main._money_to_cents(main.MAX_ROUTE_FARE_PHP)
    assert response.json()["fare_amount"] == f"{main.MAX_ROUTE_FARE_PHP:.2f}"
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
    assert trip["fare_amount"] == int(main.MAX_ROUTE_FARE_PHP)
    assert balance["balance_cents"] == 10000 - max_fare_cents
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
            balance_cents BIGINT NOT NULL DEFAULT 0 CHECK (balance_cents >= 0),
            replaced_by_card_id TEXT REFERENCES cards(id),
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
        card_columns = main._table_columns(db, "cards")
        db.execute(
            "INSERT INTO cards (id, created_at, balance_cents) VALUES (?, ?, ?)",
            ("BUSMIGRATED12345", datetime.now(timezone.utc).isoformat(), -250),
        )
        negative_balance = db.execute(
            "SELECT balance_cents FROM cards WHERE id = ?",
            ("BUSMIGRATED12345",),
        ).fetchone()["balance_cents"]
        broken_foreign_keys = db.execute("PRAGMA foreign_key_check").fetchall()
    assert "rider_id" in legacy_columns
    assert {"trip_id", "bus_trip_id", "status"}.issubset(toto_columns)
    assert "google_sub" in account_columns
    assert "secure_token_hash" in card_columns
    assert "card_number" in card_columns
    assert negative_balance == -250
    assert broken_foreign_keys == []


def test_legacy_card_migration_preserves_balance_and_history(client):
    rider_id = str(uuid.uuid4())
    card_id = "BUSLEGACY12345678"
    vehicle_id = str(uuid.uuid4())
    old_trip_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    with main._connect() as db:
        db.execute(
            "INSERT INTO riders (id, full_name, card_code, balance_cents, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (rider_id, "Legacy Rider", card_id, 8500, now),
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
    legacy = next(item for item in roster if item["card_uid"] == card_id)
    assert set(legacy) == {"card_uid"}

    # Migrated legacy cards carry no DESFire secure token, so taps cannot be verified.
    legacy_tap = client.post(
        "/taps/sync",
        headers=HEADERS,
        json={
            "events": [
                {
                    "event_id": str(uuid.uuid4()),
                    "card_uid": card_id,
                    "secure_token": "0" * 32,
                    "bus_id": "LEG-123",
                    "trip_id": "legacy-run",
                    "lat": None,
                    "lng": None,
                    "scanned_at": datetime.now(timezone.utc).isoformat(),
                }
            ]
        },
    )
    assert legacy_tap.json()["results"][0]["status"] == "invalid_pass"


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


AGENT_PIN = "246810"


def register_agent(client, agent_id="STORE-DAVAO-01", discount="0.0200", pin=AGENT_PIN):
    return client.post(
        "/agents",
        headers=HEADERS,
        json={
            "agent_id": agent_id,
            "store_name": "Nena Sari-Sari",
            "location_name": "Davao City, Barangay 76-A Bucana, Purok 1",
            "discount_rate": discount,
            "pin": pin,
        },
    )


def agent_login(client, agent_id="STORE-DAVAO-01", pin=AGENT_PIN):
    return client.post("/agents/login", json={"agent_id": agent_id, "pin": pin})


def buy_float(client, agent_id, face_value, reference=None):
    return client.post(
        "/agents/float",
        headers=HEADERS,
        json={
            "reference_id": reference or f"FLOAT-{uuid.uuid4().hex[:8]}",
            "agent_id": agent_id,
            "face_value": face_value,
        },
    )


def agent_load(client, agent_id, card_id, amount, reference=None, token=None):
    if token is None:
        token = agent_login(client, agent_id).json()["access_token"]
    return client.post(
        "/cards/topup",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "reference_id": reference or f"LOAD-{uuid.uuid4().hex[:8]}",
            "card_id": card_id,
            "amount": amount,
        },
    )


def test_reload_agent_float_applies_wholesale_discount_and_is_idempotent(client):
    assert register_agent(client).status_code == 201
    assert register_agent(client).status_code == 409

    first = buy_float(client, "STORE-DAVAO-01", "500.00", "FLOAT-0001").json()
    assert first["status"] == "float_added"
    assert first["face_value"] == "500.00"
    assert first["amount_paid"] == "490.00"
    assert first["store_profit"] == "10.00"
    assert first["load_quota"] == "500.00"

    replay = buy_float(client, "STORE-DAVAO-01", "500.00", "FLOAT-0001").json()
    assert replay["status"] == "already_recorded"
    assert replay["load_quota"] == "500.00"

    assert buy_float(client, "STORE-MISSING", "100.00").status_code == 404

    agents = client.get("/agents", headers=HEADERS).json()
    assert [agent["agent_id"] for agent in agents] == ["STORE-DAVAO-01"]
    assert agents[0]["load_quota"] == "500.00"
    assert agents[0]["discount_rate"] == "0.0200"


def test_agent_load_deducts_quota_atomically_and_credits_card(client):
    card = issue_card(client).json()
    register_agent(client)
    buy_float(client, "STORE-DAVAO-01", "100.00")

    first = agent_load(client, "STORE-DAVAO-01", card["card_number"], "50.00", "LOAD-0001").json()
    assert first["status"] == "credited"
    assert first["agent_id"] == "STORE-DAVAO-01"
    assert first["balance"] == "50.00"
    assert first["remaining_quota"] == "50.00"

    replay = agent_load(client, "STORE-DAVAO-01", card["card_number"], "50.00", "LOAD-0001").json()
    assert replay["status"] == "already_credited"
    assert replay["balance"] == "50.00"

    overdraft = agent_load(client, "STORE-DAVAO-01", card["card_number"], "100.00")
    assert overdraft.status_code == 409
    assert client.get("/agents", headers=HEADERS).json()[0]["load_quota"] == "50.00"

    with main._connect() as db:
        card_row = db.execute("SELECT balance_cents FROM cards WHERE id = ?", (card["card_id"],)).fetchone()
        loads = db.execute(
            "SELECT amount_cents, kind, note FROM ledger_entries WHERE card_id = ?",
            (card["card_id"],),
        ).fetchall()
    assert card_row["balance_cents"] == 5000
    assert len(loads) == 1
    assert loads[0]["amount_cents"] == 5000
    assert loads[0]["kind"] == "load"
    assert loads[0]["note"] == "Agent top-up by STORE-DAVAO-01"


def test_agent_load_reference_appears_in_rider_activity(client):
    card = issue_card(client).json()
    assert register_account(client, "agent-rider@example.com").status_code == 200
    client.post(
        "/api/cards/claim",
        json={"card_number": card["card_number"], "claim_code": card["claim_code"]},
    )
    register_agent(client)
    buy_float(client, "STORE-DAVAO-01", "100.00")
    agent_load(client, "STORE-DAVAO-01", card["card_number"], "50.00", "LOAD-RIDER1")

    activity = client.get("/api/cards/activity").json()["entries"]
    assert activity[0]["kind"] == "load"
    assert activity[0]["reference_id"] == "LOAD-RIDER1"
    assert activity[0]["amount"] == "50.00"


def test_agent_login_issues_scoped_session_and_logout_revokes_it(client):
    register_agent(client, pin="135790")
    buy_float(client, "STORE-DAVAO-01", "500.00")

    bad = agent_login(client, "STORE-DAVAO-01", "000000")
    assert bad.status_code == 401
    assert agent_login(client, "STORE-MISSING", "135790").status_code == 401

    login = agent_login(client, "STORE-DAVAO-01", "135790").json()
    assert login["agent_id"] == "STORE-DAVAO-01"
    assert login["store_name"] == "Nena Sari-Sari"
    assert login["location_name"] == "Davao City, Barangay 76-A Bucana, Purok 1"
    assert login["load_quota"] == "500.00"
    token = login["access_token"]

    me = client.get("/agents/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["load_quota"] == "500.00"

    assert client.post("/agents/logout", headers={"Authorization": f"Bearer {token}"}).json() == {"status": "logged_out"}
    assert client.get("/agents/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_agent_topup_requires_session_and_ignores_client_agent_id(client):
    card = issue_card(client).json()
    register_agent(client, "STORE-DAVAO-01")
    register_agent(client, "STORE-CDO-02")
    buy_float(client, "STORE-DAVAO-01", "100.00")
    buy_float(client, "STORE-CDO-02", "100.00")

    assert client.post("/cards/topup", headers=HEADERS, json={
        "reference_id": "LOAD-NOAUTH", "card_id": card["card_number"], "amount": "10.00",
    }).status_code == 401

    token = agent_login(client, "STORE-DAVAO-01").json()["access_token"]
    spoof = client.post(
        "/cards/topup",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "reference_id": "LOAD-SPOOF",
            "agent_id": "STORE-CDO-02",
            "card_id": card["card_number"],
            "amount": "10.00",
        },
    )
    assert spoof.status_code == 200
    assert spoof.json()["agent_id"] == "STORE-DAVAO-01"

    quotas = {agent["agent_id"]: agent["load_quota"] for agent in client.get("/agents", headers=HEADERS).json()}
    assert quotas["STORE-DAVAO-01"] == "90.00"
    assert quotas["STORE-CDO-02"] == "100.00"


def test_agent_float_and_pin_reset_are_operator_only(client):
    register_agent(client, pin="111111")
    token = agent_login(client, "STORE-DAVAO-01", "111111").json()["access_token"]
    agent_auth = {"Authorization": f"Bearer {token}"}

    assert client.post("/agents/float", headers=agent_auth, json={
        "reference_id": "FLOAT-DENY", "agent_id": "STORE-DAVAO-01", "face_value": "100.00",
    }).status_code == 401
    assert client.post("/agents", headers=agent_auth, json={
        "agent_id": "STORE-X", "store_name": "X", "location_name": "Y",
    }).status_code == 401
    assert client.post("/agents/STORE-DAVAO-01/pin", headers=agent_auth, json={
        "pin": "999999",
    }).status_code == 401

    reset = client.post("/agents/STORE-DAVAO-01/pin", headers=HEADERS, json={"pin": "555555"})
    assert reset.status_code == 200
    assert agent_login(client, "STORE-DAVAO-01", "111111").status_code == 401
    assert agent_login(client, "STORE-DAVAO-01", "555555").status_code == 200
    assert client.post("/agents/STORE-MISSING/pin", headers=HEADERS, json={"pin": "555555"}).status_code == 404


