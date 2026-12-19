# TAP Fare

A mobile-first FastAPI app for commuter QR passes, cashier top-ups, driver fare scans, and an operator dashboard. It uses SQLite locally and PostgreSQL when `DATABASE_URL` is configured.

## Run locally

Requires Python 3.10 or newer.

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:OPERATOR_API_KEY = "choose-a-long-random-operator-key"
$env:QR_SECRET = "choose-a-different-long-random-secret"
$env:GOOGLE_CLIENT_ID = "your-web-oauth-client-id.apps.googleusercontent.com"
uvicorn app.main:app --reload
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). Riders create an email/password account, then claim an operator-issued card using its QR token and separate six-digit claim code. The rider page does not display staff sign-in; staff use `/staff` and must verify the operator key before cashier, driver, and operator tools are shown. API docs are available at `/docs`.

Without `DATABASE_URL`, the local database is created at `data/fares.db`; set `DB_PATH` to change it. Both secrets are required at every startup. Use long, independently generated values and keep `QR_SECRET` stable: changing it invalidates issued QR passes. New and existing card balances are limited to ₱5,000 for cashier loads.

Google sign-in is optional. Create a Google OAuth client of type **Web application**, add your local and deployed website origins as authorized JavaScript origins, and set `GOOGLE_CLIENT_ID` on the app. No Google client secret or redirect URI is used. Google sign-in requires a verified Google email; a matching verified email links to the existing TAP Fare account. Email/password sign-in remains available.

## Deploy a free demo on Render + Supabase

The root `render.yaml` configures a Render web service and prompts for `DATABASE_URL`, `OPERATOR_API_KEY`, and `QR_SECRET`. Before deploying:

1. Create a Supabase project and copy its PostgreSQL connection string from **Project Settings → Database → Connection string**. Use the session pooler connection if the direct connection is unavailable from Render, and keep the password/URL private.
2. Push this project to a private GitHub repository. Do not commit credentials, a `.env` file, or `data/fares.db`.
3. In Render, choose **New → Blueprint**, connect the repository, and provide the three environment values when prompted. Generate new operator and QR secrets for the hosted service; do not reuse values shared in chat. Keep the QR secret stable after issuing passes. To enable Google sign-in, also add `GOOGLE_CLIENT_ID` in the service's Environment settings.
4. Wait for the deployment to become healthy, then open its Render URL followed by `/staff` and enter the hosted operator key in the staff portal.

The hosted app creates its account, card, session, and ledger tables in PostgreSQL at startup. Existing prototype riders, balances, top-ups, and trips are migrated into the card and ledger tables; old cards need an operator-issued claim code and a newly printed QR before riders can claim them. Local SQLite records are not automatically copied. The free Render service sleeps when idle and may take about a minute to wake; Supabase Free projects pause after a week without activity. Treat this as a pilot until backups, email verification, and per-staff accounts are configured.

For an existing Supabase database, apply [`supabase/migrations/20261220000000_tap_on_tap_off.sql`](./supabase/migrations/20261220000000_tap_on_tap_off.sql) after the app has created its existing `cards` table. It preserves the app's `cards.id` and centavo-based balance schema, renames the prototype `trips` table to `legacy_trips`, and creates the GPS tap-event and passenger-ride tables. The app also applies the same schema during startup. Set optional fare variables on the host to override the defaults: `BASE_FARE_PHP=15.00`, `BASE_DISTANCE_KM=5.0`, `PER_KM_RATE_PHP=2.65`, `MAX_ROUTE_FARE_PHP=60.00`, and `MIN_ALLOWED_BALANCE_PHP=-20.00`.

## Features

- Rider email/password accounts with hashed passwords and hashed, HttpOnly-cookie session tokens.
- Optional Google sign-in with verified ID-token, audience, and per-attempt nonce validation.
- Operator-issued, versioned QR cards; riders claim cards using a separate six-digit code with a five-attempt lockout.
- Staff can issue up to 100 store cards per batch and print QR cards separately from matching claim-code slips.
- Staff can search and filter card inventory, view stock/claimed/frozen/replaced states, print active QR cards, and reset claim codes for unclaimed stock.
- Account-owned balance and ledger history, card freezing, and atomic reissue with balance transfer.
- Cashier top-ups capped at ₱5,000 per card, with idempotency keys and append-only ledger entries.
- Vehicle/route and flat-fare setup.
- Driver roster download, GPS tap-on/tap-off camera scanner, 10-second per-card repeat lock, local offline queue, and automatic batch sync.
- Haversine-based fare calculation, server-side HMAC QR verification, negative-balance support to the configured threshold, and event-ID idempotency.
- Operator-protected trip closeout that marks outstanding passenger rides as missed tap-offs and applies the maximum route fare atomically.
- Operator totals, per-vehicle fare summary, and recent trips.
- Cached app shell and browser-local roster/queue for intermittent connectivity.

## Rider and card workflow

1. Staff sign in with `OPERATOR_API_KEY` and configure vehicles/routes. Use Card inventory to check stock and find cards by ID. For store stock, generate a batch of up to 100 cards and print the QR cards and matching claim-code slips as separate sheets. Claim codes are shown once and only their hashes are stored; print the slips immediately, keep them separate from the QR cards, and pair each code by card ID. If a slip is lost, reset the code for that unclaimed card.
2. At the store, give the rider the physical card and its matching six-digit claim code. The QR is printed on the card; never print the claim code on the QR card.
3. The rider creates an account with email/password or signs in with Google, then scans or enters the QR token and separate claim code to link the card.
4. Cashiers load the card by ID. The per-card balance cap is ₱5,000; all loads, fares, and card replacements update the centavo ledger in the same transaction as the balance.
5. Riders can view recent activity, freeze/unfreeze a card, or reissue it. Reissue moves the full balance to the replacement and invalidates the old QR token.

The app creates the account/card/session/ledger schema and migrates legacy local tables at startup. Existing prototype cards need an operator to issue a fresh claim code and print the new versioned QR before they can be claimed.

## Tap-on / tap-off

1. Select the vehicle, download the active-card roster while online, and allow GPS access. The selected vehicle ID is the `bus_id`; the current run's `trip_id` is generated and stored on the conductor's device.
2. Scan a passenger QR once to open that passenger's ride and again to close it. GPS coordinates are attached automatically. A 10-second per-card cooldown prevents a held QR from immediately toggling back.
3. Tap events queue in local storage and sync on the next scan, when the browser comes online, and every 15 seconds. The server orders them by scan time, validates QR HMACs, and safely ignores retries with an already processed event ID.
4. End Trip syncs pending taps, closes any passenger rides still open with the maximum fare, and creates a fresh run ID. It cannot complete until the current run's queued taps have synced.

Fares use straight-line Haversine distance between the tap-on and tap-off GPS coordinates, not road-network distance. If either location is unavailable, the base fare applies. Tune the five fare environment variables for the operator's policy before deployment.

## Important limitations before a live rollout

- SQLite is for a single-instance pilot. Use PostgreSQL and a managed migration strategy before running multiple app instances.
- Protect the service with HTTPS, rotate the shared operator key, and replace shared-key access with individual cashier/driver accounts and audit controls before public hosting.
- The browser's cached roster, open-ride state, operator key, and local queues are stored in local storage for offline operation; this is not tamper-proof device storage. Protect conductor devices and sign out when they are shared.
- Keep one conductor device on a run: local tap-on state is not shared between phones, so another device cannot infer which passengers are already onboard.
- Email/password accounts do not have email verification or login rate limiting; add both before a wider public launch.
- Offline queues and device rosters are best-effort local storage. A freeze takes effect at the server immediately but cannot stop an offline scanner until its next sync.
- QR tokens contain only a card ID, token version, and HMAC-SHA256 signature. Keep the claim code separate from the QR; never print them together.
- Existing prototype cards are migrated with their balances and legacy signatures for pending offline trips. Operators should reissue their claim codes and print new versioned QR cards before riders claim them.
- Camera access requires HTTPS or `localhost`; the QR-scanner library is loaded from a CDN, so it must have been cached/available before going offline.
- GPS access requires HTTPS or `localhost` and device permission. Haversine distance may be shorter than the road route, so validate the fare formula with real local trips before live use.
- The summary's “today” totals use UTC dates.

## Test

```powershell
python -m pytest
```
