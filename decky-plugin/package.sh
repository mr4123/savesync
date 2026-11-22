#!/usr/bin/env bash
# Builds the frontend and produces SaveSync.zip, installable via
# Decky > Developer > Install Plugin from ZIP.
set -euo pipefail
cd "$(dirname "$0")"
cp ../shared/savesync_core.py ../shared/savesync_detect.py ../shared/savesync_vpn.py py_modules/
npm install
npm run build
rm -rf out && mkdir -p out/SaveSync
cp -r dist main.py plugin.json package.json py_modules vpn-setup.sh out/SaveSync/
rm -rf out/SaveSync/py_modules/__pycache__
(cd out && zip -qr ../SaveSync.zip SaveSync)
echo "Built $(pwd)/SaveSync.zip"
