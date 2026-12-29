# MacBridge

Local, offline continuity bridge between **macOS (Apple Silicon)** and **Android 11+** devices (companion app: **MacBridge**, package `com.macbridge.companion`).

## First-Time Setup (Standalone Apps)

### macOS (`MacBridge.app`)
1. **Approve unsigned app on first launch:**
   - Try opening `MacBridge.app` once; if macOS blocks it, open **System Settings → Privacy & Security** and click **Open Anyway**.
   - Alternatively, clear the download quarantine flag in Terminal:
     ```zsh
     xattr -cr /Applications/MacBridge.app
     ```
2. **Enable Accessibility (for 2-finger trackpad swipes over the mirror window):**
   - Open **System Settings → Privacy & Security → Accessibility** and toggle **MacBridge** ON.
   - If you ever rebuild or replace the app with an ad-hoc signed build, remove any stale entry from Accessibility and re-add the new `MacBridge.app`.
3. **Local Network & Firewall:**
   - Allow **Local Network** when prompted so same-Wi-Fi discovery and QR pairing work.
   - If using macOS Firewall, allow incoming **TCP 8765** and **UDP 45678**.

### Android (`MacBridge` / `MacBridge.apk`)
1. Install `MacBridge.apk` on your Android 11+ device.
2. On Android 13–15, if **Notification Access** is greyed out for a sideloaded APK, open **App Info → ⋮ → Allow restricted settings**, then enable Notification Access.
3. Set **Battery Optimization** to **Unrestricted** so background sync stays alive.

## Developer Build (Mac)

```zsh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 main.py
```

To rebuild `dist/MacBridge.app` locally:
```zsh
python3 scripts/build_macos_app.py
```

## Android Companion

Open `android/` in Android Studio (JDK 17) to build `com.macbridge.companion`. For a signed release APK, copy `android/keystore.properties.example` to `android/keystore.properties` (gitignored) and point it at your private `.jks` keystore.

---

**Disclaimer:** Not affiliated with Apple Inc. or Google LLC.
