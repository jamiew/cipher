#!/bin/sh
# Build the native SwiftUI app into native/build/Cipher Native.app.
# The app runs serve.py from this checkout, so the repo path is baked into Info.plist.
set -eu

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/.." && pwd)"
app="$here/build/Cipher Native.app"

cd "$here"
swift build -c release
bin="$(swift build -c release --show-bin-path)/CipherNative"

rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp "$bin" "$app/Contents/MacOS/Cipher Native"

# The icon comes from assets/icon.png through the same helper the desktop build uses.
(cd "$repo" && uv run python -c "
import sys
from pathlib import Path
sys.path.insert(0, 'packaging')
from build import _write_icns
_write_icns(Path(sys.argv[1]))
" "$app/Contents/Resources/Cipher.icns")

uv_path="$(command -v uv || true)"
cat > "$app/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>Cipher Native</string>
    <key>CFBundleDisplayName</key><string>Cipher Native</string>
    <key>CFBundleIdentifier</key><string>com.jamiew.cipher.native</string>
    <key>CFBundleExecutable</key><string>Cipher Native</string>
    <key>CFBundleIconFile</key><string>Cipher</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>0.1</string>
    <key>CFBundleVersion</key><string>1</string>
    <key>LSMinimumSystemVersion</key><string>26.0</string>
    <key>LSApplicationCategoryType</key><string>public.app-category.music</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>NSSupportsAutomaticTermination</key><false/>
    <key>NSAppTransportSecurity</key>
    <dict><key>NSAllowsLocalNetworking</key><true/></dict>
    <key>CipherRepoRoot</key><string>$repo</string>
    <key>CipherUV</key><string>$uv_path</string>
</dict>
</plist>
EOF

# Ad-hoc signature: Apple Silicon won't run unsigned code. Not notarized.
codesign --force --sign - "$app"
echo "$app"
