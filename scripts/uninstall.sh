#!/usr/bin/env bash
set -euo pipefail

BIN_PATH="$HOME/.local/bin/ubuntu-gemini-app"
APP_ID="io.github.orhunakkan.UbuntuGeminiApp"
DESKTOP_PATH="$HOME/.local/share/applications/$APP_ID.desktop"
ICON_PATH="$HOME/.local/share/icons/hicolor/scalable/apps/$APP_ID.svg"
SERVICE_PATH="$HOME/.config/systemd/user/ubuntu-gemini-app.service"

echo "==> Stopping and disabling systemd --user service..."
systemctl --user disable --now ubuntu-gemini-app.service >/dev/null 2>&1 || true
rm -f "$SERVICE_PATH"
systemctl --user daemon-reload >/dev/null 2>&1 || true

echo "==> Removing CLI wrapper, desktop entry, and icon..."
rm -f "$BIN_PATH" "$DESKTOP_PATH" "$ICON_PATH"
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$HOME/.local/share/applications" >/dev/null 2>&1 || true
fi

echo "Uninstalled ubuntu-gemini-app desktop integration and autostart service."
echo "Note: ~/.config/ubuntu-gemini-app/ and your project .env were left untouched."
