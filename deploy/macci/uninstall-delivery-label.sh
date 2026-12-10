#!/bin/bash
# Unload one delivery LaunchAgent. The role must be named; this does not
# match a prefix and does not load or unload com.layho.macci.
set -euo pipefail
role="${1:-}"
case "$role" in
  preview-merge)
    label="com.layho.delivery.preview-merge"
    legacy="com.layho.macci-preview-merge"
    ;;
  main-publish)
    label="com.layho.delivery.main-publish"
    legacy="com.layho.macci-main-publish"
    ;;
  receipts)
    label="com.layho.delivery.receipts"
    legacy="com.layho.macci-receipt-delivery"
    ;;
  *)
    echo "Usage: $0 preview-merge|main-publish|receipts" >&2
    exit 2
    ;;
esac
domain="gui/$(id -u)"
launchctl bootout "$domain/$label" 2>/dev/null || true
launchctl disable "$domain/$label"
launchctl bootout "$domain/$legacy" 2>/dev/null || true
launchctl disable "$domain/$legacy"
echo "Unloaded $label and disabled legacy $legacy."
