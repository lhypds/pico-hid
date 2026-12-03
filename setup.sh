#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

# Never overwrite an existing settings.toml — it holds your WiFi credentials.
if [ -e settings.toml ]; then
    echo "settings.toml already exists, leaving it unchanged."
    exit 0
fi

cp settings.toml.example settings.toml
echo "Created settings.toml from settings.toml.example."
echo "Edit settings.toml and set your WiFi SSID and password."
