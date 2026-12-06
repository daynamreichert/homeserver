#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Installing required packages (python3, curl, python3-keyring)..."
if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update
  sudo apt-get install -y python3 curl python3-keyring
else
  echo "Unsupported package manager. Install python3, curl, and python3-keyring manually." >&2
  exit 1
fi

if ! keyring get fios-router admin >/dev/null 2>&1; then
  echo "Store your router password in the keyring:"
  keyring set fios-router admin
fi

echo "Verifying setup with dry-run..."
python3 "${SCRIPT_DIR}/router_channel_scan.py" --dry-run
