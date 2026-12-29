#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="CallPilot"
APP_DISPLAY_NAME="灵犀外呼"
APP_VERSION="4.2.0"
BUNDLE_ID="com.callpilot.macos"
APP_DIR="$ROOT/${APP_NAME}.app"
INSTALL_DIR="/Applications/${APP_NAME}.app"

echo "[1/5] Running Python unit tests..."
/usr/bin/python3 -m unittest discover -s "$ROOT/tests" -p "test_callpilot_*.py" -v
if [[ -x "/opt/homebrew/bin/python3" ]] && [[ -d "/private/tmp/nlv/lib/python3.14/site-packages" ]]; then
  PYTHONPATH="$ROOT/engine:/private/tmp/nlv/lib/python3.14/site-packages" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /opt/homebrew/bin/python3 -B -m pytest -p no:cacheprovider -q "$ROOT/tests/v3" --tb=short
fi

echo "[2/5] Building Swift release binary..."
cd "$ROOT/app"
swift build -c release -Xswiftc -warnings-as-errors
BIN_PATH="$ROOT/app/.build/release/${APP_NAME}"
if [[ ! -x "$BIN_PATH" ]]; then
  echo "Error: compiled binary not found at $BIN_PATH" >&2
  exit 1
fi

echo "[3/5] Assembling ${APP_NAME}.app (v${APP_VERSION})..."
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

cp "$BIN_PATH" "$APP_DIR/Contents/MacOS/${APP_NAME}"
chmod +x "$APP_DIR/Contents/MacOS/${APP_NAME}"

for candidate in \
  "$ROOT/app/Resources/logo.png" \
  "$ROOT/assets/logo.png" \
  "$ROOT/logo.png"; do
  if [[ -f "$candidate" ]]; then
    cp "$candidate" "$APP_DIR/Contents/Resources/logo.png"
    break
  fi
done

for candidate in \
  "$ROOT/app/Resources/AppIcon.icns" \
  "$ROOT/assets/AppIcon.icns" \
  "$ROOT/AppIcon.icns"; do
  if [[ -f "$candidate" ]]; then
    cp "$candidate" "$APP_DIR/Contents/Resources/AppIcon.icns"
    break
  fi
done

for candidate in \
  "$ROOT/engine/orb_512.png" \
  "$ROOT/app/Resources/orb_512.png"; do
  if [[ -f "$candidate" ]]; then
    cp "$candidate" "$APP_DIR/Contents/Resources/orb_512.png"
    break
  fi
done

cp -R "$ROOT/engine" "$APP_DIR/Contents/Resources/engine"
rm -f "$APP_DIR/Contents/Resources/engine/twilio_totp.py" "$APP_DIR/Contents/Resources/engine/twilio_verify.py"
find "$APP_DIR/Contents/Resources/engine" -name "__pycache__" -type d -exec rm -rf {} +

cat > "$APP_DIR/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>en</string>
    <key>CFBundleExecutable</key>
    <string>${APP_NAME}</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>${BUNDLE_ID}</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>${APP_DISPLAY_NAME}</string>
    <key>CFBundleDisplayName</key>
    <string>${APP_DISPLAY_NAME}</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>${APP_VERSION}</string>
    <key>CFBundleVersion</key>
    <string>${APP_VERSION}</string>
    <key>LSMinimumSystemVersion</key>
    <string>14.0</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSMicrophoneUsageDescription</key>
    <string>灵犀外呼需要麦克风权限以采集并转发实时通话音频。</string>
    <key>NSBluetoothAlwaysUsageDescription</key>
    <string>灵犀外呼需要控制本机蓝牙开关以连接 iPhone 进行语音外呼。</string>
    <key>NSAppleEventsUsageDescription</key>
    <string>灵犀外呼需要 Apple Events 权限以协同本机外呼流程。</string>
</dict>
</plist>
EOF

echo "[4/5] Codesigning and installing to ${INSTALL_DIR}..."
codesign --force --deep --sign - "$APP_DIR"
rm -rf "$INSTALL_DIR"
cp -R "$APP_DIR" "$INSTALL_DIR"

echo "[5/5] Running /tmp out-of-source engine smoke test..."
(
  cd /tmp
  /usr/bin/python3 "/Applications/CallPilot.app/Contents/Resources/engine/callpilot_cli.py" --help >/dev/null
)

open "/Applications/CallPilot.app"
echo "Done: ${APP_NAME} v${APP_VERSION} built, signed, installed, and verified."
