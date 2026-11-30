#!/bin/bash
# Builds dist/MixID-<version>.zip: runs the tests, then copies app/ into the app bundle.
set -euo pipefail
cd "$(dirname "$0")"
VER=$(grep -m1 'APP_VERSION = ' app/server.py | sed -E 's/.*"([^"]+)".*/\1/')
if [ "${SKIP_TESTS:-0}" != "1" ]; then MIXID_QUICK=1 python3 tests/run_tests.py; fi
rm -rf build && mkdir -p build dist
cp -R packaging/MixID.app build/
cp app/*.py app/ui.html build/MixID.app/Contents/Resources/
/usr/bin/sed -i.bak -E "s#(<key>CFBundleShortVersionString</key>[[:space:]]*<string>)[^<]*#\1$VER#" build/MixID.app/Contents/Info.plist 2>/dev/null || true
rm -f build/MixID.app/Contents/Info.plist.bak
find build -name __pycache__ -prune -exec rm -rf {} +
(cd build && zip -qry "../dist/MixID-$VER.zip" MixID.app)
echo "Built dist/MixID-$VER.zip"
