# TAP Fare Android release

## Current status

The Android project in `android/` launches the hosted TAP Fare website as a Trusted Web Activity. It targets Android 16 / API 36 and uses the supplied green bus logo. The proposed application ID is `ph.skillpass.tapfare`. Confirm that ID before the first Play upload because the published package identity cannot be changed.

The release build completed successfully with Gradle 8.11.1 and JDK 21. The generated bundle reports application ID `ph.skillpass.tapfare`, version `1.0.0`, version code `1`, minimum API `23`, and target API `36`.

This project is not a published Play release. The generated bundle is unsigned. Play Console setup, website ownership association, device testing, and the operator's final declarations remain required.

## Build

Install JDK 17 or 21 and Android SDK Platform 36 with Android SDK Build Tools 35.0.0. Open `android/` in Android Studio, or run from PowerShell in the repository root

```powershell
Set-Location android
.\gradlew.bat :app:bundleRelease
```

The default Gradle release output is `app/build/outputs/bundle/release/app-release.aab`. It is unsigned until the release is signed through the operator's Android release process. Keep signing material outside this repository.

For a full-screen Trusted Web Activity, the hosted website must be associated with the final Android application identity and Play app-signing certificate. Complete this with the actual Play Console values. Without that association, the browser can open the site in a Custom Tab.

## Play Console checklist

1. Confirm the package ID, developer account, app name, distribution countries, and the operator responsible for the listing.
2. Prepare the signed Android App Bundle and enroll in Play App Signing. Increase `versionCode` for each subsequent upload.
3. Complete the website association for the final Play app-signing identity and check the installed Play build opens as intended.
4. Supply a 512 × 512 Play icon, 1024 × 500 feature graphic, and real screenshots from the installed app. `play-store-assets/` contains the updated icon and feature graphic. Its two `preview-*.png` files show the previous branding and should be replaced with screenshots of the final installed Android build after deploying the website changes.
5. Complete App access with a working reviewer account and any needed review instructions. Complete content rating, target audience, ads declaration, and Financial features declaration. Review the stored-value and transit-payment features with the operator.
6. Complete Data safety using the actual production behavior, including account data, fare records, driver GPS, optional Google sign-in, email delivery, and map-tile requests. Confirm that the public privacy and account-deletion pages work on the production domain.
7. Verify actual provider retention and backups, refund handling, age/guardian consent, and any applicable Philippine transport or stored-value requirements with the responsible operator and qualified advisers.
8. Run an internal device release and check sign-in, email delivery, account deletion with settled balances, the rider map and location permission, and the companion reader workflow. Browser-based NFC handling still requires the existing companion integration.
9. If the Play developer account is a personal account created after 13 November 2023, check the applicable closed testing requirement. Google currently specifies at least 12 continuously opted-in testers for 14 days before applying for production access.

## Listing draft

**App name** TAP Fare

**Short description** Manage transit fare cards, view trips and find live buses.

**Full description**

TAP Fare helps riders manage their transit fare cards. View linked cards and balances, review fare activity, and find active buses and registered stops on the live map. Choose to show your location to see it alongside buses on the map. Location availability depends on the device and permission settings.

## Official references

- [Google Play target API requirements](https://support.google.com/googleplay/android-developer/answer/11926878)
- [Trusted Web Activity quick start](https://developer.chrome.com/docs/android/trusted-web-activity/quick-start)
- [Android App Bundle uploads](https://developer.android.com/studio/publish/upload-bundle)
- [Data safety](https://support.google.com/googleplay/android-developer/answer/10787469)
- [Account deletion](https://support.google.com/googleplay/android-developer/answer/13327111)
- [Financial features declaration](https://support.google.com/googleplay/android-developer/answer/13849271)
- [Personal developer account testing](https://support.google.com/googleplay/android-developer/answer/14151465)
