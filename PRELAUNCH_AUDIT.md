# TAP Fare pre-launch audit

This report describes the repository after the security, policy, and account-deletion changes. Policy pages reflect the operator details and rules supplied for this project. Provider configuration and final legal review still need to be checked against the live service before publication.

## Supplied operator and policy details

- **Operator:** SKILLPASS
- **Business address:** Purok 2, Taripe Drive, Mangagoy, Bislig City, Surigao del Sur, Philippines
- **Support and privacy email:** jimrudrojas060060@gmail.com
- **Production domain:** https://tap-fare.onrender.com/
- **Governing law and venue:** Republic of the Philippines; courts of Davao City
- **Privacy framework:** Republic Act No. 10173 (Data Privacy Act of 2012) and National Privacy Commission guidelines
- **Minimum age:** 13. Users under 18 require parent or legal guardian consent before registration or use of stored-value cards.
- **Refunds:** Unused balance is eligible for a requested refund within 7 calendar days of the last top-up or upon account closure, less applicable payment gateway/transfer fees. Duplicate or erroneous charges/taps reported within 48 hours are reviewed and reversed after verification. Completed trip fares are non-refundable unless a verified system error caused them.
- **Deletion and retention:** Self-service deletion is blocked while any linked card has a balance above ₱0. Active account data is retained while the account is open. Once balances are settled, account/profile and linked records are removed from the live database immediately. Encrypted server backups are to be purged on a rolling 30-day cycle.

## Audit items

| # | Area | Status and change |
|---|---|---|
| 1 | Privacy policy | `/privacy` exists and is linked from app, staff, and agent footers. It documents account, card, ledger, GPS, offline storage, Google, SMTP, hosting, deletion, retention, operator identity, contact, age, and Philippine privacy framework. The deployed hosting, email, database, and backup configuration still needs verification. |
| 2 | Terms | `/terms` exists and covers acceptable use, service availability, refunds, deletion, liability, governing law, and Davao City venue. No liability cap or detailed liability exclusions were supplied; the terms say so and need review by Philippine counsel before publication. |
| 3 | Refunds | `/refunds` documents the supplied 7-day/closure unused-balance rule, applicable gateway/transfer fees, 48-hour duplicate/error review, and non-refundable completed fares except verified system error. Staff have an operator-protected manual refund/cash-out ledger endpoint. It records a payout after staff have made it; it does not initiate a payment. Fee amounts, review time, and payout timing/method details remain unspecified. |
| 4 | Cookies and storage | `/cookies` inventories rider and Google cookies, local/session storage, service-worker cache, and offline tap data. Verify again after selecting the final hosting, identity, email, and Android wrapper. |
| 5 | Consent banner | An unchecked-by-default preference banner is present. It does not load Google Identity Services until the user opts in; choosing essential-only hides the sign-in panel and clears its consent checkboxes. No analytics or marketing scripts are in the repository. |
| 6 | Form consent | Signup and new Google account flows require explicit, unchecked Terms, Privacy, and age/guardian-consent acknowledgements. There are no checkout, newsletter, or public contact forms. The age checkbox is a self-attestation and does not independently verify age or guardian consent. |
| 7 | Data minimization | The offline driver roster omits rider names, printed card IDs, and balances; it returns only the card UID needed for offline membership checks. Exact GPS is removed from completed trip records and tap events; coordinates remain temporarily in unsynced device queues and are used to calculate fares. |
| 8 | Third parties | Documented Google Identity Services, configured SMTP, Render hosting, the database provider, and OpenStreetMap tile requests when the rider opens the map. Tile requests can include IP address, browser information, referring site and requested area. Confirm the production tile provider, database provider, SMTP vendor and regions. No payment gateway, analytics, ad, or marketing SDK is included. |
| 9 | Dark patterns | Source scan found no fake urgency timers, forced continuity, confirm-shaming, or preselected consent boxes. The deletion screen explains that deletion is blocked while a linked card has a positive balance and directs the user to spend it or request refund/cash-out. |
| 10 | Pricing | Rider home shows the configured base fare, distance rule, per-kilometre rate, and trip cap. Staff top-up states the amount is the exact load with no app-added fee; store float previews discount and amount due. Tax treatment and the actual operator fare schedule still require business confirmation. |
| 11 | Reviews and counts | No hardcoded testimonials, star ratings, or fabricated user counts found. |
| 12 | Claims | Removed the unsupported “Secure staff session” label. No “100% secure”, guaranteed, or ranking claims found. Technical descriptions remain qualified in the Privacy Policy. |
| 13 | Images and alt text | Inline SVG icons are decorative or accompanied by labels. The map uses labeled markers and equivalent bus and stop lists. Leaflet supplies map-control images and requests external map tiles from OpenStreetMap. |
| 14 | Contrast | Darkened muted, label, placeholder, and footer text colors; made keyboard focus rings visible. Common small text colors were checked against light backgrounds for WCAG AA normal text contrast. |
| 15 | Keyboard access | Inputs, links, buttons, and native `<details>` disclosures are keyboard reachable and use native Enter/Space behavior. There are no custom modal or dropdown widgets requiring an Escape handler; account confirmation uses the browser's native confirmation dialog. |
| 16 | Business details | `/contact` and app/staff/agent footers display SKILLPASS, the supplied Bislig City business address, and the supplied support/privacy email. `/privacy`, `/terms`, and `/refunds` identify the production domain and supplied governing law/venue where applicable. |
| 17 | Age | Signup states the 13+ minimum and asks users under 18 to confirm parent/legal guardian consent. The checkbox does not independently verify date of birth or guardian consent. Implement and document a verification approach before serving minors if this self-attestation is insufficient for the operator's obligations. |
| 18 | Unsubscribe | No marketing email templates or newsletter flows exist. Emails are transactional verification/deletion codes; there is no marketing subscription to unsubscribe from. |
| 19 | Asset licensing | PWA icons are app assets. Leaflet 1.9.4 and its control images are bundled under the BSD 2-Clause license in `app/static/leaflet/LICENSE`. Map tiles display OpenStreetMap attribution. Confirm production tile-provider terms and capacity before rollout. |
| 20 | Data deletion | In-app deletion, `DELETE /api/account`, and public `/delete-account` resource are present. Rider password or verified-email OTP is required. The API rejects deletion with HTTP 409 if any linked card has a balance above ₱0, before consuming the confirmation code or removing data. After balances are settled, it immediately removes the account, cards, ledger, and related trips from the live database. Staff can record a verified manual refund/cash-out. The app does not control provider backups; confirm encrypted backup and 30-day purge settings with the hosting/database providers. |

## Login and deployment changes

- New email/password accounts cannot sign in until their email is verified with a one-time code. Codes expire after 10 minutes, are stored as hashes, and allow five attempts.
- Rider, agent, and operator-key sign-in attempts are throttled. Rider sessions use hashed server tokens in HttpOnly cookies with a seven-day expiry.
- Live mode requires SMTP settings and will fail startup if email delivery is not configured. Sandbox codes are logged only to the development server.
- Staff operator key and store-agent credentials are stored in tab session storage instead of local storage.
- Added security response headers and disabled API docs in live mode.
- Improved PWA manifest and added 192px/512px app icons, but this repository still has no Android project or signed Android App Bundle.

## Third-party inventory

- **Leaflet 1.9.4**: locally bundled BSD 2-Clause map library and control images. The rider map requests tiles from OpenStreetMap, which receives the requested map area and may receive the browser's IP address, browser information and referring site.

- **Google Identity Services JavaScript** (`accounts.google.com/gsi/client`): optional, fetched by the browser only after the user allows Google sign-in. Google handles the sign-in interaction and returns a credential for verification.
- **`google-auth[requests]`**: server-side OAuth token verifier. Used only for Google sign-in; no Google auth SDK is loaded for email/password-only users.
- **`psycopg[binary]`**: PostgreSQL database driver. It sends app records to the host named by `DATABASE_URL`; the production database provider/region must be confirmed.
- **SMTP**: Python standard-library mail client, not a third-party SDK. The operator-selected mail provider receives account verification/deletion messages and destination addresses.
- **Render**: production domain is hosted at `tap-fare.onrender.com`; Render runs the app and may handle service logs. Database provider, region, backups, and retention depend on the configured `DATABASE_URL` and selected plan.
- **FastAPI/Uvicorn, pytest, and httpx**: app framework/server and development/test dependencies. No analytics, advertising, payment gateway, marketing email, or external image SDK is present.

## Play Store readiness

The repository includes an Android Trusted Web Activity project targeting API 36 and draft store artwork. The app is **not published or ready for production release**. Confirm the proposed package ID, complete the signed bundle and website association, test the installed build, and finish Play Console declarations and final privacy/Data safety review. See [the Android release checklist](PLAY_STORE_RELEASE.md).

Policy references: [account deletion](https://support.google.com/googleplay/android-developer/answer/13327111?hl=en), [User Data policy](https://support.google.com/googleplay/android-developer/answer/10144311), [Data safety](https://support.google.com/googleplay/android-developer/answer/10787469), [target API levels](https://support.google.com/googleplay/android-developer/answer/11926878), and [Trusted Web Activities](https://developer.android.com/develop/ui/views/layout/webapps/trusted-web-activities).

For local privacy review, see the Philippine [Data Privacy Act](https://privacy.gov.ph/DATA-PRIVACY-ACT/) and National Privacy Commission [data subject rights](https://privacy.gov.ph/data-subject-rights/).

## Items requiring operator or provider input

- Confirm SKILLPASS's registered DTI/SEC entity details and whether additional controller/registration details must be published.
- Have Philippine counsel review the final terms, including an approved liability limit/exclusions if desired, and the refund policy.
- Confirm SMTP vendor, account, verified sender address, and provider retention settings.
- Confirm the database provider/region and configure/verify encrypted backups with the stated rolling 30-day purge cycle. This retention schedule is a policy commitment; the app cannot itself purge provider-managed backups.
- Supply any applicable fee amounts before payout and set customer-facing refund review and payout timeframes/methods.
- Decide how parent/legal guardian consent will be verified for users aged 13–17.
- Choose the Android application/package ID, Play developer account, signing setup, target audience, content rating, store listing, screenshots, reviewer access steps, and Play Console Data safety declarations.
