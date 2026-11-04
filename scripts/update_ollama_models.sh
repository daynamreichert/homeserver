#!/usr/bin/env bash
set -euo pipefail

# Fetch list of models from local Ollama instance
MODEL_DATA=$(curl -s http://localhost:11434/api/tags)
if [[ -z "$MODEL_DATA" ]]; then
  echo "Failed to fetch models from Ollama" >&2
  exit 1
fi

# Extract model names (omit the "latest" tag if present)
MODEL_NAMES=$(echo "$MODEL_DATA" | jq -r '.models[]?.name' | sed 's/:latest$//' || true)

# Build JSON array of model objects for pi configuration
MODELS_JSON=$(printf "%s\n" "$MODEL_NAMES" | jq -R '{id: ., name: .}' | jq -s '.')

# Update ~/.pi/agent/models.json, preserving other providers
CONFIG_FILE="$HOME/.pi/agent/models.json"
if [[ ! -f "$CONFIG_FILE" ]]; then
  # Create a fresh config if missing
  cat > "$CONFIG_FILE" <<EOF
{
  "$schema": "https://pi.dev/schemas/models.schema.json",
  "providers": {
    "ollama": {
      "baseUrl": "http://localhost:11434/v1",
      "api": "openai-completions",
      "apiKey": "ollama",
      "models": []
    }
  }
}
EOF
fi

# Use jq to replace the models array under ollama provider
TMP=$(mktemp)
jq ".providers.ollama.models = $MODELS_JSON" "$CONFIG_FILE" > "$TMP" && mv "$TMP" "$CONFIG_FILE"

echo "Ollama models refreshed in $CONFIG_FILE"

# Restart only the Pi binary (avoid stopping the whole pipeline)
if pgrep -f "$HOME/.pi/agent/bin/pi" > /dev/null; then
  pkill -f "$HOME/.pi/agent/bin/pi" || true
fi
nohup "$HOME/.pi/agent/bin/pi" >/dev/null 2>&1 &
