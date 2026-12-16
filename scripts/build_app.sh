#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/app"
swift build -c release

APP_DIR="$ROOT/CallPilot.app"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

cp .build/release/CallPilot "$APP_DIR/Contents/MacOS/CallPilot"
cp "$ROOT/app/Resources/logo.png" "$APP_DIR/Contents/Resources/logo.png"
cp "$ROOT/app/Resources/AppIcon.icns" "$APP_DIR/Contents/Resources/AppIcon.icns"
rm -rf "$APP_DIR/Contents/Resources/engine"
cp -R "$ROOT/engine" "$APP_DIR/Contents/Resources/engine"

cat > "$APP_DIR/Contents/Info.plist" << 'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>灵犀外呼</string>
    <key>CFBundleDisplayName</key>
    <string>灵犀外呼</string>
    <key>CFBundleIdentifier</key>
    <string>com.callpilot.macos</string>
    <key>CFBundleVersion</key>
    <string>2.0.0</string>
    <key>CFBundleShortVersionString</key>
    <string>2.0.0</string>
    <key>CFBundleExecutable</key>
    <string>CallPilot</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>LSMinimumSystemVersion</key>
    <string>14.0</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSBluetoothAlwaysUsageDescription</key>
    <string>灵犀外呼需要控制本机蓝牙开关以连接 iPhone 进行语音外呼。</string>
</dict>
</plist>
EOF

codesign --force --deep --sign - "$APP_DIR"
rm -rf "/Applications/CallPilot.app"
cp -R "$APP_DIR" "/Applications/CallPilot.app"
open "/Applications/CallPilot.app"
echo "Installed /Applications/CallPilot.app"
