#!/usr/bin/env bash
# Builds SaveSync.pext on macOS/Linux (needs the .NET SDK 6+ and zip).
set -euo pipefail
cd "$(dirname "$0")"
dotnet build -c Release
rm -f SaveSync.pext
(cd bin/Release && zip -q ../../SaveSync.pext SaveSyncPlaynite.dll extension.yaml icon.png)
echo "Built $(pwd)/SaveSync.pext"
