# TAP Fare

A mobile-first FastAPI app for MIFARE DESFire EV3 fare cards, cashier top-ups, driver fare taps, and an operator dashboard. It uses SQLite locally and PostgreSQL when `DATABASE_URL` is configured.

## Run locally

Requires Python 3.10 or newer.

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:OPERATOR_API_KEY = "choose-a-long-random-operator-key"
$env:GOOGLE_CLIENT_ID = "your-web-oauth-client-id.apps.googleusercontent.com"
uvicorn app.main:app --reload
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). Riders create an email/password account, accept the required terms/privacy/age acknowledgements, verify a six-digit email code, then link an operator-issued card using its printed card ID (for example `SC-2C5B-GDC4`) and separate six-digit claim code. The rider page does not display staff sign-in; staff use `/staff` and must verify the operator key before cashier, driver, and operator tools are shown. API docs are available at `/docs` in sandbox mode only.

Without `DATABASE_URL`, the local database is created at `data/fares.db`; set `DB_PATH` to change it. `OPERATOR_API_KEY` is required at every startup. Use a long, randomly generated value. New and existing card balances are limited to ₱5,000 for cashier loads.

Email codes require SMTP to be configured before live mode starts. Copy the SMTP fields from `.env.example`; use the delivery provider's authenticated TLS settings and a sender address you control. Sandbox mode prints verification codes to the server console so local development works without an email service. Live mode refuses to start unless `SMTP_HOST` and `SMTP_FROM` are set.

Google sign-in is optional. Create a Google OAuth client of type **Web application**, add your local and deployed website origins as authorized JavaScript origins, and set `GOOGLE_CLIENT_ID` on the app. No Google client secret or redirect URI is used. The browser does not load Google's identity script until the user opts in through cookie preferences. Google sign-in requires a verified Google email; a matching verified email links to the existing TAP Fare account. Email/password sign-in remains available.

## Cards and DESFire EV3

The physical card is a MIFARE DESFire EV3 card. A browser cannot perform DESFire AES authentication or secure messaging, so a companion reader or native app performs the card read and hands the result to the web app.

- **Card identity** is the DESFire UID (8–20 hex characters). It is captured once at issue time by tapping the blank card on the reader and typing the reported UID. The UID is the card's primary key and is what the driver's reader reports at every tap.
- **Secure token** is a random 32-hex-character value written to the card. Only its hash is stored on the server; the reader presents the raw token at tap time and the server verifies it against the stored hash.
- **Card number (printed "CARD ID")** is a grouped `SC-XXXX-XXXX` identifier generated per card (for example `SC-2C5B-GDC4`). It is the human-facing identifier: printed on the card, used by riders to link a card, and used by staff for inventory search, claim-code reset, and top-up. It is unique.
- **Claim code** is a separate six-digit code (shown grouped as `482 910`) shown once at issue, with a five-attempt lockout. Only its hash is stored.

The physical card follows the TAP FARE design. The **front** is dark green with a lime `TAP FARE` wordmark beside a bus icon, an NFC-waves icon, the line "MIFARE DESFire EV3 · 13.56 MHz · AES-128", a masked card ID (`SC-2C5B •••• GDC4`), and "PHILIPPINES". The **back** is white with a green top stripe, the tap-on/tap-off and linking instructions, and a boxed field list — `CARD ID`, `CHIP: MF3D43 (DESFire EV3)`, and `CLAIM CODE` — above the footer "Contactless NFC smartcard only · Account-based transit pass". The card design is rendered in the app for issued cards, staff batch sheets, the rider wallet, and claim-code slips.

Legacy cards created before the DESFire migration are still accepted by their old `BUS-…` identifier, and are assigned a new card ID on startup.

## Deploy a free demo on Render + Supabase

The root `render.yaml` configures a Render web service and prompts for `DATABASE_URL`, `OPERATOR_API_KEY`, SMTP delivery settings, and the optional Google client ID. Set `APP_MODE=live`; live mode will not start without `SMTP_HOST` and `SMTP_FROM`. Before deploying:

1. Create a Supabase project and copy its PostgreSQL connection string from **Project Settings → Database → Connection string**. Use the session pooler connection if the direct connection is unavailable from Render, and keep the password/URL private.
2. Push this project to a private GitHub repository. Do not commit credentials, a `.env` file, or `data/fares.db`.
3. In Render, choose **New → Blueprint**, connect the repository, and provide the environment values when prompted. Generate a new operator key for the hosted service. Configure SMTP with your chosen email provider; do not add credentials to git. To enable Google sign-in, add `GOOGLE_CLIENT_ID` in the service's Environment settings.
4. Wait for the deployment to become healthy, then open its Render URL followed by `/staff` and enter the hosted operator key in the staff portal.

The hosted app creates its account, card, session, and ledger tables in PostgreSQL at startup. Existing prototype riders, balances, top-ups, and trips are migrated into the card and ledger tables; migrated cards receive a new card ID and need an operator-issued claim code before riders can link them. Local SQLite records are not automatically copied. The free Render service sleeps when idle and may take about a minute to wake; Supabase Free projects pause after a week without activity. Treat this as a pilot until backups, an approved balance/refund policy, legal details, and per-staff accounts are configured.

For an existing Supabase database, apply [`supabase/migrations/20261220000000_tap_on_tap_off.sql`](./supabase/migrations/20261220000000_tap_on_tap_off.sql) after the app has created its existing `cards` table. It preserves the app's `cards.id` and centavo-based balance schema, renames the prototype `trips` table to `legacy_trips`, and creates the GPS tap-event and passenger-ride tables. The app also applies the same schema during startup. Set optional fare variables on the host to override the defaults: `BASE_FARE_PHP=15.00`, `BASE_DISTANCE_KM=5.0`, `PER_KM_RATE_PHP=2.65`, `MAX_ROUTE_FARE_PHP=300.00`, and `MIN_ALLOWED_BALANCE_PHP=-20.00`. The Golden Valley northbound corridor (`DAVAO CITY TO NEW BATAAN`) is configured in `PLACE_POINTS` (Davao City → Panabo City → Carmen → Tagum City → Mawab → Nabunturan → Montevista → Compostela → New Bataan); checkpoint `lat`/`lng`/`km` stay server-internal for fare calculation and only `City, Barangay, Purok` labels are ever returned or shown.

## Features

- Rider email/password accounts with hashed passwords and hashed, HttpOnly-cookie session tokens.
- Optional Google sign-in with verified ID-token, audience, and per-attempt nonce validation.
- Operator-issued DESFire EV3 cards with a UID, a hashed secure token, and a printed `SC-XXXX-XXXX` card ID; riders link cards with the card ID and a separate six-digit claim code with a five-attempt lockout.
- Staff can issue up to 100 store cards per batch and print card sheets separately from matching claim-code slips.
- Staff can search and filter card inventory by card ID, view stock/claimed/frozen/replaced states, print active cards, and reset claim codes for unclaimed stock.
- Account-owned balance and ledger history, card freezing, and atomic reissue with balance transfer.
- Cashier top-ups capped at ₱5,000 per card, with idempotency keys and append-only ledger entries.
- Operator-managed partner stores with PIN sign-in, discounted float purchases, quota-limited card loads, and store-scoped recent load history.
- Vehicle/route and flat-fare setup.
- Driver roster download, GPS tap-on/tap-off reader intake, 10-second per-card repeat lock, local offline queue, and automatic batch sync.
- Haversine-based fare calculation, server-side DESFire token verification, negative-balance support to the configured threshold, and event-ID idempotency.
- Operator-protected trip closeout that marks outstanding passenger rides as missed tap-offs and applies the maximum route fare atomically.
- Operator totals, per-vehicle fare summary, and recent trips.
- Cached app shell and browser-local roster/queue for intermittent connectivity.

## Rider and card workflow

1. Staff sign in with `OPERATOR_API_KEY` and configure vehicles/routes. In the Card desk, tap a blank card on the DESFire reader to capture its UID. The app assigns a `SC-XXXX-XXXX` card ID, generates the secure token to write to the card, and shows a one-time six-digit claim code. Use Card inventory to check stock and find cards by card ID.
2. For store stock, generate a batch of up to 100 cards and print the card sheets and matching claim-code slips as separate sheets. Claim codes are shown once and only their hashes are stored; print the slips immediately, keep them separate from the cards, and pair each code by card ID. If a slip is lost, reset the code for that unclaimed card.
3. At the store, give the rider the physical card and its matching six-digit claim code. Never print the claim code on the card.
4. The rider creates an account with email/password or signs in with Google, then enters the card ID and separate claim code to link the card.
5. Cashiers load the card by its card ID. The per-card balance cap is ₱5,000; all loads, fares, and card replacements update the centavo ledger in the same transaction as the balance.
6. Riders can view recent activity, freeze/unfreeze a card, or reissue it. Reissue moves the full balance to the replacement and invalidates the old card's credentials.

The app creates the account/card/session/ledger schema and migrates legacy local tables at startup. Existing prototype cards are assigned a new card ID and need an operator to issue a fresh claim code before they can be linked.

## Tap-on / tap-off

1. Select the vehicle, download the active-card roster while online, and allow GPS access. The selected vehicle ID is the `bus_id`; the current run's `trip_id` is generated and stored on the conductor's device.
2. The connected DESFire reader reports a tap with the card UID and secure token. A first tap opens the passenger's ride and a second tap closes it. GPS coordinates are attached automatically. A 10-second per-card cooldown prevents a held card from immediately toggling back.
3. Tap events queue in local storage and sync on the next tap, when the browser comes online, and every 15 seconds. The server orders them by scan time, verifies the secure token against the stored hash, and safely ignores retries with an already processed event ID.
4. End Trip syncs pending taps, closes any passenger rides still open with the maximum fare, and creates a fresh run ID. It cannot complete until the current run's queued taps have synced.

Fares use straight-line Haversine distance between the tap-on and tap-off GPS coordinates, not road-network distance. If either location is unavailable, the base fare applies. Tune the five fare environment variables for the operator's policy before deployment.

## Live rider map

1. In the staff dashboard, add vehicles and open **Overview → Manage route stops**. Enter the actual stop names, decimal latitude/longitude and stop order for each route.
2. On the driver's device, open **Driver scanner**, select the bus, and choose **Share live bus location**. Allow location access and keep the driver page open on HTTPS with an internet connection.
3. Riders can open **Map** in the wallet to see bus markers and registered stops. The map requests updates every 10 seconds and smoothly moves markers between received positions. Locations older than 90 seconds disappear.
4. Drivers can stop sharing from the same screen. Switching buses, ending the trip, signing out, or leaving the driver section also stops sharing. Riders can use **Report lost item** on a listed bus to email support with its number and route.

Mobile browsers may suspend GPS updates in the background. A permanently installed validator needs a native background location service for reliable all-day tracking. The map uses locally bundled Leaflet 1.9.4 and requests tiles from OpenStreetMap when opened. Review the [OpenStreetMap tile usage policy](https://operations.osmfoundation.org/policies/tiles/) and arrange a suitable tile provider for production traffic.

## Important limitations before a live rollout

- SQLite is for a single-instance pilot. Use PostgreSQL and a managed migration strategy before running multiple app instances.
- Protect the service with HTTPS, rotate the shared operator key, and replace shared-key access with individual cashier/driver accounts and audit controls before public hosting.
- A browser cannot read DESFire EV3 cards directly; the companion reader or native app is the trusted reader and must pass the card UID and secure token to the web app.
- The browser's cached roster, open-ride state, operator key, and local queues are stored in local storage for offline operation; this is not tamper-proof device storage. Protect conductor devices and sign out when they are shared.
- Keep one conductor device on a run: local tap-on state is not shared between phones, so another device cannot infer which passengers are already onboard.
- Rider accounts require an email verification code before email/password sign-in. Rider and agent login plus operator-key attempts are rate-limited. Live deployment still depends on the operator configuring SMTP and monitoring email delivery.
- Offline queues and device rosters are best-effort local storage. A freeze takes effect at the server immediately but cannot stop an offline reader until its next sync.
- Keep the claim code separate from the card ID; never print or issue them together.
- Existing prototype cards are migrated with their balances and history and assigned a new card ID. Operators should reissue their claim codes before riders link them.
- GPS access requires HTTPS or `localhost` and device permission. Haversine distance may be shorter than the road route, so validate the fare formula with real local trips before live use.
- The summary's “today” totals use UTC dates.

## Test

```powershell
python -m pytest
```
