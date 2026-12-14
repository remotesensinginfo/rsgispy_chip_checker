#!/usr/bin/env bash
# Build the plugin zip for "Install from ZIP" in the QGIS plugin manager.
set -euo pipefail
cd "$(dirname "$0")/.."
version=$(sed -n 's/^version=//p' rsgispy_chip_checker/metadata.txt)
mkdir -p dist
out="dist/rsgispy_chip_checker_v${version}.zip"
rm -f "$out"
zip -r -q "$out" rsgispy_chip_checker -x '*__pycache__*' '*.pyc' '*.DS_Store'
echo "$out"
