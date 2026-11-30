#!/bin/bash
# Builds dist/MixID-<version>.dmg (macOS only): the app, an Applications shortcut to drag it onto,
# and the install instructions. Runs the tests first unless SKIP_TESTS=1.
set -euo pipefail
cd "$(dirname "$0")/.."
./build.sh
VER=$(grep -m1 'APP_VERSION = ' app/server.py | sed -E 's/.*"([^"]+)".*/\1/')
STAGE=build/dmg
rm -rf "$STAGE" && mkdir -p "$STAGE"
cp -R build/MixID.app "$STAGE/"
ln -s /Applications "$STAGE/Applications"
cp "packaging/dmg/How to install MixID.png" "$STAGE/"
xattr -cr "$STAGE/MixID.app" 2>/dev/null || true
rm -f "dist/MixID-$VER.dmg"
hdiutil create -volname "MixID $VER" -srcfolder "$STAGE" -fs HFS+ -format UDZO -imagekey zlib-level=9 -ov "dist/MixID-$VER.dmg"
hdiutil verify "dist/MixID-$VER.dmg"
echo "Built dist/MixID-$VER.dmg"
