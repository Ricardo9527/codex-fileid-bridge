#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
export CLANG_MODULE_CACHE_PATH="$PWD/../build/ModuleCache"
export MACOSX_DEPLOYMENT_TARGET=26.0
if [ "${1:-}" != "--reuse-helper" ]; then
  bash pack.sh
fi
mkdir -p ../dist build/Bridge.iconset
app="$(mktemp -d ../build/assembly.XXXXXX)/Codex Bridge.app"
ditto ../build/runtime/BridgeHelper.app "$app"
swiftc -swift-version 5 -O -framework AppKit -framework SwiftUI main.swift -o "$app/Contents/MacOS/CodexBridge"
cp ../LICENSE "$app/Contents/Resources/LICENSE.txt"
../build/pack/bin/python notices.py "$app/Contents/Resources/ThirdPartyNotices.txt"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>CodexBridge</string>
<key>CFBundleIdentifier</key><string>org.codexfileid.bridge.manager</string>
<key>CFBundleName</key><string>Codex Bridge</string>
<key>CFBundleShortVersionString</key><string>0.3.0</string>
<key>CFBundleVersion</key><string>1</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>LSMinimumSystemVersion</key><string>26.0</string>
<key>LSUIElement</key><true/>
<key>NSHighResolutionCapable</key><true/>
<key>CFBundleIconFile</key><string>Bridge</string>
</dict></plist>
PLIST
if test -f icon.swift; then
  mkdir -p build/Bridge.iconset
  swift icon.swift
  python3 - "$app/Contents/Resources/Bridge.icns" <<'PYICON'
from pathlib import Path
import struct,sys
def chunk(kind,data):
    return kind.encode()+struct.pack('>I',8+len(data))+data
parts=[]
for n,tags in [(16,('icp4','ic11')),(32,('icp5','ic12')),(128,('ic07','ic13')),(256,('ic08','ic14')),(512,('ic09','ic10'))]:
    for tag,suffix in zip(tags,('','@2x')):
        parts.append(chunk(tag,Path(f'build/Bridge.iconset/icon_{n}x{n}{suffix}.png').read_bytes()))
Path(sys.argv[1]).write_bytes(chunk('icns',b''.join(parts)))
PYICON
fi
codesign --force --sign - "$app/Contents/MacOS/BridgeHelper"
codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
if grep -arlF "$HOME/" "$app"; then
  echo 'Unexpected home directory reference in bundle' >&2
  exit 1
fi
archive="../dist/Codex-Bridge-0.3.0-macOS-arm64.zip"
ditto -c -k --norsrc --keepParent "$app" "$archive"
shasum -a 256 "$archive"
