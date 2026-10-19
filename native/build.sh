#!/bin/sh
# Build the native SwiftUI app into native/build/Cipher Native.app.
# Like the web-view app (packaging/build.py), the bundle holds Cipher's source and uv.
# On first launch uv installs Python and the libraries into the user data folder,
# which both apps share. Set CIPHER_REPO when opening the app to run a checkout instead.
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

# The runtime (source, assets, uv) and the icon come from the desktop build's helpers,
# so both apps ship the same files. Prints the version from pyproject.toml.
version="$(cd "$repo" && uv run python - "$app/Contents/Resources" <<'EOF'
import sys
from pathlib import Path

sys.path.insert(0, "packaging")
from build import project_version, stage_runtime, write_icns

resources = Path(sys.argv[1])
stage_runtime(resources / "runtime")
write_icns(resources / "Cipher.icns")
print(project_version())
EOF
)"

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
    <key>CFBundleShortVersionString</key><string>$version</string>
    <key>CFBundleVersion</key><string>$version</string>
    <key>LSMinimumSystemVersion</key><string>26.0</string>
    <key>LSApplicationCategoryType</key><string>public.app-category.music</string>
    <key>NSHumanReadableCopyright</key><string>© 2026 Jamie Wilkinson</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>NSSupportsAutomaticTermination</key><false/>
    <key>NSAppTransportSecurity</key>
    <dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict>
</plist>
EOF

# Ad-hoc signature, including the bundled uv: Apple Silicon won't run unsigned code. Not notarized.
codesign --force --deep --sign - "$app"
echo "$app"
