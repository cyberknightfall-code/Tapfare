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

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). Enter the operator key at the top of the page to use cashier, driver, and operator functions. API docs are available at `/docs`.

Without `DATABASE_URL`, the local database is created at `data/fares.db`; set `DB_PATH` to change it. Both secrets are required at every startup. Use long, independently generated values and keep `QR_SECRET` stable: changing it invalidates issued QR passes.

## Deploy a free demo on Render + Supabase

The root `render.yaml` configures a Render web service and prompts for `DATABASE_URL`, `OPERATOR_API_KEY`, and `QR_SECRET`. Before deploying:

1. Create a Supabase project and copy its PostgreSQL connection string from **Project Settings → Database → Connection string**. Use the session pooler connection if the direct connection is unavailable from Render, and keep the password/URL private.
2. Push this project to a private GitHub repository. Do not commit credentials, a `.env` file, or `data/fares.db`.
3. In Render, choose **New → Blueprint**, connect the repository, and provide the three environment values when prompted. Generate new operator and QR secrets for the hosted service; do not reuse values shared in chat. Keep the QR secret stable after issuing passes.
4. Wait for the deployment to become healthy, then open its Render URL and enter the hosted operator key in the UI.

The hosted app creates its tables in PostgreSQL at startup. It starts with an empty database; local SQLite records are not automatically copied. The free Render service sleeps when idle and may take about a minute to wake; Supabase Free projects pause after a week without activity. Treat this as a demo, not a live fare ledger: use paid hosting with backups and individual staff accounts before collecting real fares.

## Features

- Cashier registration and top-ups, with generated printable QR passes.
- Public rider balance and recent-trip lookup by card code.
- Vehicle/route and flat-fare setup.
- Driver roster download, camera/manual scan, local trip queue, 30-second per-device repeat lock, and batch sync.
- Server-side HMAC verification, server-selected fare, atomic balance deductions, and UUID-based idempotency.
- Operator totals, per-vehicle fare summary, and recent trips.
- Cached app shell and browser-local roster/queue for intermittent connectivity.

## Important limitations before a live rollout

- SQLite is for a single-instance pilot. Use PostgreSQL and a managed migration strategy before running multiple app instances.
- Protect the service with HTTPS, rotate the shared operator key, and replace shared-key access with individual cashier/driver accounts and audit controls before public hosting.
- The browser's cached roster and local trip queue are best-effort offline storage, not tamper-proof device storage. The server validates signatures and balances when trips sync; offline display balances may be stale, and separate offline phones cannot share a duplicate-tap lock.
- Rider lookup is public by card code, so codes are generated with 64 bits of randomness. Keep cards private; add rider authentication and request rate-limiting before a wider public launch.
- QR signatures use HMAC-SHA256, verified by the server on sync. The phone matches QR data against its downloaded roster; it does not receive the HMAC secret. For stronger offline verification, replace this with server-side asymmetric signing and a pinned public key in a managed driver app.
- Camera access requires HTTPS or `localhost`; the QR-scanner library is loaded from a CDN, so it must have been cached/available before going offline.
- The summary's “today” totals use UTC dates. Cashier top-ups made during registration are recorded as CASH.

## Test

```powershell
python -m pytest
```
