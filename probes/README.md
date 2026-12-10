# PhonePilot-Probe (Android & iOS Companion Debug SDK)

Zero-dependency Debug-only companion probe libraries implementing the neutral `/pp/v1/...` loopback protocol (default port `18999`).

## Neutral Endpoints
- `GET /pp/v1/ping` — Probe health, platform, coverage capability, and registered extensions.
- `POST /pp/v1/coverage/dump[?reset=true]` — Live memory dump of JaCoCo `.exec` (Android) or LLVM `.profraw` (iOS) without killing the app or rooting/jailbreaking the device.
- `POST /pp/v1/ext/<action>` — Custom business extension slot (`PhonePilotProbe.register(...)`).

## Quick Start
### Android (Debug-only)
1. Include `probes/android` as a `debugImplementation` module (Release builds get 0 bytes).
2. Enable coverage on demand: `-PenableCoverage=true` (sets `enableAndroidTestCoverage = true` on Debug buildType).
3. Forward port and collect:
```bash
adb forward tcp:18999 tcp:18999
phone-pilot cov collect --platform android --repo . --base origin/main --class-dir app/build/intermediates/javac/debug/classes --out diff-cov.html
```

### iOS (Debug-only)
1. Add via CocoaPods (`pod 'PhonePilotProbe', :path => '...', :configurations => ['Debug']`) or SwiftPM.
2. Build Debug with `-fprofile-instr-generate -fcoverage-mapping`.
3. Collect:
```bash
phone-pilot cov collect --platform ios --repo . --base origin/main --binary /path/to/App.app/App --out diff-cov.html
```
