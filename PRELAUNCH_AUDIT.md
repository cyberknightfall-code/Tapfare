# TAP Fare pre-launch audit

This report describes the repository as it stands after the security and compliance changes. The legal pages are working drafts: bracketed values must be completed and the policies must be reviewed before public launch.

## Audit items

| # | Area | Status and change |
|---|---|---|
| 1 | Privacy policy | Added `/privacy`, linked from app, staff, and agent footers. It documents account, card, ledger, GPS, offline storage, Google, SMTP, hosting, deletion, and retention. Complete controller identity, contact, provider regions, and retention placeholders. |
| 2 | Terms | Added `/terms` with acceptable use, availability, liability, dispute, and governing-law sections. Liability, governing law, effective date, appeal process, and other bracketed fields need the operator and counsel. |
| 3 | Refunds | Added `/refunds`. The app only records loads and selected Cash/GCash QR method; it has no payment gateway or self-service refund. The operator must decide eligibility, processing, fees, unused balances, and deletion of accounts with stored value. |
| 4 | Cookies and storage | Added `/cookies` inventorying rider and Google cookies, local/session storage, service-worker cache, and offline tap data. Verify again after selecting the final hosting, identity, email, and Android wrapper. |
| 5 | Consent banner | Added an unchecked-by-default preference banner. It does not load Google Identity Services until the user opts in; choosing essential-only hides the sign-in panel and clears its consent checkboxes. No analytics or marketing scripts are in the repository. |
| 6 | Form consent | Signup and new Google account flows require explicit, unchecked Terms, Privacy, and age eligibility acknowledgements. There are no checkout, newsletter, or public contact forms. |
| 7 | Data minimization | Removed rider names, printed card IDs, and balances from the offline driver roster; it now returns only the card UID needed for offline membership checks. Exact GPS is removed from completed trip records and tap events; coordinates remain temporarily in unsynced device queues and are used to calculate fares. |
| 8 | Third parties | Documented Google Identity Services (`google-auth` server verification), configured SMTP, and optional Render/Supabase hosting. No payment gateway, analytics, ad, or marketing SDK is included. Providers and account regions must be confirmed by the operator. |
| 9 | Dark patterns | Source scan found no fake urgency timers, forced continuity, confirm-shaming, or preselected consent boxes. Account deletion warns clearly that associated balances and history are erased. |
| 10 | Pricing | Rider home shows the configured base fare, distance rule, per-kilometre rate, and trip cap. Staff top-up states the amount is the exact load with no app-added fee; store float previews discount and amount due. Tax treatment and the actual operator fare schedule still require business confirmation. |
| 11 | Reviews and counts | No hardcoded testimonials, star ratings, or fabricated user counts found. |
| 12 | Claims | Removed the unsupported “Secure staff session” label. No “100% secure”, guaranteed, or ranking claims found. Technical descriptions remain qualified in the Privacy Policy. |
| 13 | Images and alt text | No HTML `<img>` elements or external image/media assets exist. Inline SVG icons are decorative and hidden from assistive technology. Added original local PWA PNG icons; no stock asset license is involved. |
| 14 | Contrast | Darkened muted, label, placeholder, and footer text colors; made keyboard focus rings visible. Common small text colors were checked against light backgrounds for WCAG AA normal text contrast. |
| 15 | Keyboard access | Inputs, links, buttons, and native `<details>` disclosures are keyboard reachable and use native Enter/Space behavior. There are no custom modal or dropdown widgets requiring an Escape handler; account confirmation uses the browser's native confirmation dialog. |
| 16 | Business details | Footers and `/contact` include `[COMPANY_NAME]`, `[BUSINESS_ADDRESS]`, and `[SUPPORT_EMAIL]`. Replace placeholders before release. |
| 17 | Age | Signup and Google account creation require an explicit eligibility checkbox. The minimum age and any parental-consent process are not defined; the operator must set the audience and implement the legal flow if children are in scope. |
| 18 | Unsubscribe | No marketing email templates or newsletter flows exist. Emails are transactional verification/deletion codes; there is no marketing subscription to unsubscribe from. |
| 19 | Asset licensing | Repository has no stock or externally sourced media. PWA icons were created for this app from simple vector-like shapes. |
| 20 | Data deletion | Added in-app deletion, `DELETE /api/account`, and public `/delete-account` resource. Rider password or verified-email OTP is required. Current behavior permanently deletes the account, its cards/balances, ledger, and related trips from the primary database. Backup/provider retention and balance treatment must be finalized and disclosed. |

## Login and deployment changes

- New email/password accounts cannot sign in until their email is verified with a one-time code. Codes expire after 10 minutes, are stored as hashes, and allow five attempts.
- Rider, agent, and operator-key sign-in attempts are throttled. Rider sessions use hashed server tokens in HttpOnly cookies with a seven-day expiry.
- Live mode requires SMTP settings and will fail startup if email delivery is not configured. Sandbox codes are logged only to the development server.
- Staff operator key and store-agent credentials are stored in tab session storage instead of local storage.
- Added security response headers and disabled API docs in live mode.
- Improved PWA manifest and added 192px/512px app icons, but this repository still has no Android project or signed Android App Bundle.

## Third-party inventory

- **Google Identity Services JavaScript** (`accounts.google.com/gsi/client`): optional, fetched by the browser only after the user allows Google sign-in. Google handles the sign-in interaction and returns a credential for verification.
- **`google-auth[requests]`**: server-side OAuth token verifier. Used only for Google sign-in; no Google auth SDK is loaded for email/password-only users.
- **`psycopg[binary]`**: PostgreSQL database driver. It sends app records to the host named by `DATABASE_URL` (for the documented deployment, this can be Supabase).
- **SMTP**: Python standard-library mail client, not a third-party SDK. The operator-selected mail provider receives account verification/deletion messages and destination addresses.
- **Render**: optional hosting provider in `render.yaml`; it runs the app and may handle service logs. **Supabase** is the documented optional PostgreSQL provider; exact region, backups, and retention depend on the selected project and plan.
- **FastAPI/Uvicorn, pytest, and httpx**: app framework/server and development/test dependencies. No analytics, advertising, payment gateway, marketing email, or external image SDK is present.

## Play Store readiness

The app is **not ready to upload to Google Play yet**. It is currently a FastAPI web/PWA app. The release needs a chosen public HTTPS domain, a verified Android wrapper (for example, a Trusted Web Activity), Android package ID, signing key, built App Bundle, and device testing. Google Play currently requires new apps and updates to target Android 16 / API 36 or higher from 31 August 2026. The final app and any wrapper SDK must be included in a fresh privacy/Data safety review.

Policy references: [account deletion](https://support.google.com/googleplay/android-developer/answer/13327111?hl=en), [User Data policy](https://support.google.com/googleplay/android-developer/answer/10144311), [Data safety](https://support.google.com/googleplay/android-developer/answer/10787469), [target API levels](https://support.google.com/googleplay/android-developer/answer/11926878), and [Trusted Web Activities](https://developer.android.com/develop/ui/views/layout/webapps/trusted-web-activities).

For local privacy review, see the Philippine [Data Privacy Act](https://privacy.gov.ph/DATA-PRIVACY-ACT/) and National Privacy Commission [data subject rights](https://privacy.gov.ph/data-subject-rights/).

Before submission, the operator still needs to supply:

- Production domain and public, stable `/privacy` and `/delete-account` URLs.
- Legal company name, business address, support/privacy contact, effective date, governing law, liability terms, and finalized refund/balance policy.
- SMTP vendor/account, verified sender address, and retention configuration.
- Android application/package ID, Play developer account, signing setup, target audience/minimum age, content rating, store listing, screenshots, reviewer access steps, and Play Console Data safety declarations.
- Confirmation of whether the app/wrapper will be distributed to children and how consent will work if so.

