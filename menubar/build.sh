#!/usr/bin/env bash
# Build script for AEDScreenBar menu bar app
# Idempotent: can be run multiple times safely

set -euo pipefail
cd "$(dirname "$0")"

APP="AEDScreenBar.app"
BUNDLE="$APP/Contents"
MACOS_DIR="$BUNDLE/MacOS"
BINARY="$MACOS_DIR/AEDScreenBar"
PLIST="$BUNDLE/Info.plist"

# Create bundle structure
mkdir -p "$MACOS_DIR"
mkdir -p "$BUNDLE/Resources"

# Copy Info.plist if not already in place
if [ ! -f "$PLIST" ]; then
    cp Info.plist "$PLIST"
fi

echo "→ Compiling AEDScreenBar.swift..."
swiftc \
    -O \
    -swift-version 5 \
    -framework AppKit \
    -framework SwiftUI \
    -framework CoreImage \
    -framework Foundation \
    -target arm64-apple-macosx13.0 \
    AppDelegate.swift \
    -o "$BINARY"

echo "→ Bundle assembled at $APP"
echo "✓ Build succeeded. Run with: open $(pwd)/$APP"
