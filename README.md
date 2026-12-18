# TAP Fare

A mobile-first FastAPI app for commuter QR passes, cashier top-ups, driver fare scans, and an operator dashboard. It uses SQLite locally and PostgreSQL when `DATABASE_URL` is configured.

## Run locally

Requires Python 3.10 or newer.

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:OPERATOR_API_KEY = "choose-a-long-random-operator-key"
$env:QR_SECRET = "choose-a-different-long-random-secret"
uvicorn app.main:app --reload
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). Riders create an email/password account, then claim an operator-issued card using its QR token and separate six-digit claim code. The rider page does not display staff sign-in; staff use `/staff` and must verify the operator key before cashier, driver, and operator tools are shown. API docs are available at `/docs`.

Without `DATABASE_URL`, the local database is created at `data/fares.db`; set `DB_PATH` to change it. Both secrets are required at every startup. Use long, independently generated values and keep `QR_SECRET` stable: changing it invalidates issued QR passes. New and existing card balances are limited to ₱5,000 for cashier loads.

## Deploy a free demo on Render + Supabase

The root `render.yaml` configures a Render web service and prompts for `DATABASE_URL`, `OPERATOR_API_KEY`, and `QR_SECRET`. Before deploying:

1. Create a Supabase project and copy its PostgreSQL connection string from **Project Settings → Database → Connection string**. Use the session pooler connection if the direct connection is unavailable from Render, and keep the password/URL private.
2. Push this project to a private GitHub repository. Do not commit credentials, a `.env` file, or `data/fares.db`.
3. In Render, choose **New → Blueprint**, connect the repository, and provide the three environment values when prompted. Generate new operator and QR secrets for the hosted service; do not reuse values shared in chat. Keep the QR secret stable after issuing passes.
4. Wait for the deployment to become healthy, then open its Render URL followed by `/staff` and enter the hosted operator key in the staff portal.

The hosted app creates its account, card, session, and ledger tables in PostgreSQL at startup. Existing prototype riders, balances, top-ups, and trips are migrated into the card and ledger tables; old cards need an operator-issued claim code and a newly printed QR before riders can claim them. Local SQLite records are not automatically copied. The free Render service sleeps when idle and may take about a minute to wake; Supabase Free projects pause after a week without activity. Treat this as a pilot until backups, email verification, and per-staff accounts are configured.

## Features

- Rider email/password accounts with hashed passwords and hashed, HttpOnly-cookie session tokens.
- Operator-issued, versioned QR cards; riders claim cards using a separate six-digit code with a five-attempt lockout.
- Staff can issue up to 100 store cards per batch and print QR cards separately from matching claim-code slips.
- Staff can search and filter card inventory, view stock/claimed/frozen/replaced states, print active QR cards, and reset claim codes for unclaimed stock.
- Account-owned balance and ledger history, card freezing, and atomic reissue with balance transfer.
- Cashier top-ups capped at ₱5,000 per card, with idempotency keys and append-only ledger entries.
- Vehicle/route and flat-fare setup.
- Driver roster download, camera/manual scan, local trip queue, 30-second per-device repeat lock, and batch sync.
- Server-side HMAC QR verification, server-selected fares, locked atomic balance deductions, and UUID-based idempotency.
- Operator totals, per-vehicle fare summary, and recent trips.
- Cached app shell and browser-local roster/queue for intermittent connectivity.

## Rider and card workflow

1. Staff sign in with `OPERATOR_API_KEY` and configure vehicles/routes. Use Card inventory to check stock and find cards by ID. For store stock, generate a batch of up to 100 cards and print the QR cards and matching claim-code slips as separate sheets. Claim codes are shown once and only their hashes are stored; print the slips immediately, keep them separate from the QR cards, and pair each code by card ID. If a slip is lost, reset the code for that unclaimed card.
2. At the store, give the rider the physical card and its matching six-digit claim code. The QR is printed on the card; never print the claim code on the QR card.
3. The rider creates an account with an email and password, signs in, scans or enters the QR token, and enters the separate claim code to link the card.
4. Cashiers load the card by ID. The per-card balance cap is ₱5,000; all loads, fares, and card replacements update the centavo ledger in the same transaction as the balance.
5. Riders can view recent activity, freeze/unfreeze a card, or reissue it. Reissue moves the full balance to the replacement and invalidates the old QR token.

The app creates the account/card/session/ledger schema and migrates legacy local tables at startup. Existing prototype cards need an operator to issue a fresh claim code and print the new versioned QR before they can be claimed.

## Important limitations before a live rollout

- SQLite is for a single-instance pilot. Use PostgreSQL and a managed migration strategy before running multiple app instances.
- Protect the service with HTTPS, rotate the shared operator key, and replace shared-key access with individual cashier/driver accounts and audit controls before public hosting.
- The browser's cached roster and local trip queue are best-effort offline storage, not tamper-proof device storage. The server validates signatures and balances when trips sync; offline display balances may be stale, and separate offline phones cannot share a duplicate-tap lock.
- Rider accounts use password authentication without email verification or login rate limiting; add both before a wider public launch.
- Offline queues and device rosters are best-effort local storage. A freeze takes effect at the server immediately but cannot stop an offline scanner until its next sync; the ₱5,000 balance cap limits this exposure.
- QR tokens contain only a card ID, token version, and HMAC-SHA256 signature. Keep the claim code separate from the QR; never print them together.
- Existing prototype cards are migrated with their balances and legacy signatures for pending offline trips. Operators should reissue their claim codes and print new versioned QR cards before riders claim them.
- Camera access requires HTTPS or `localhost`; the QR-scanner library is loaded from a CDN, so it must have been cached/available before going offline.
- The summary's “today” totals use UTC dates.

## Test

```powershell
python -m pytest
```
