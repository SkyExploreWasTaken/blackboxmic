# BlackboxMic Android Client

Targets Android 10+ (API 29+, `compileSdk = 35`), tested design for **Samsung Galaxy S22**.

## Features
- Foreground Service (`foregroundServiceType="microphone"`) with `START_STICKY` and `PARTIAL_WAKE_LOCK`.
- `AudioRecord` (48 kHz mono) -> `MediaCodec` (`audio/opus`, 24 kbps) -> OkHttp WebSocket binary frames.
- 30-second in-memory ring buffer (`LinkedBlockingDeque`) + exponential backoff auto-reconnect.
- Adaptive bitrate support via server `bitrate_hint` messages.
- `BootReceiver` to auto-resume streaming after reboot if active before shutdown.
- Battery optimization exemption + optional Shizuku / root (`su`) hardening (`dumpsys deviceidle whitelist`, `appops`).

## Build & Test in Android Studio
1. Open `/data/blackboxmic/android` in **Android Studio**.
2. Let Gradle sync (AGP `8.7.3`, Kotlin `2.0.21`, Gradle `8.9`).
3. On the server (`config.toml`), set `host = "0.0.0.0"` and configure your `galaxy-s22` token.
4. Run on your **Samsung Galaxy S22** over USB/Wi-Fi debugging.
5. Enter `ws://<server-lan-ip>:8765`, device ID `galaxy-s22`, and your token, then tap **Exempt Battery Optimization** and **Start Stream**.
