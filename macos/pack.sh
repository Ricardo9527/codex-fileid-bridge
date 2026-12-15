#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
export PYINSTALLER_CONFIG_DIR="$PWD/build/pycache"
build/pack/bin/python -m PyInstaller --noconfirm --windowed --onedir --paths . --name BridgeHelper --specpath build --distpath build/runtime --workpath build/work macos/control.py
