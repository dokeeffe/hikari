#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"

cd "$PROJECT_DIR"

if ! command -v uv >/dev/null 2>&1; then
    echo "uv is required. Install it from https://docs.astral.sh/uv/ first." >&2
    exit 1
fi

if ! command -v systemctl >/dev/null 2>&1; then
    echo "systemctl is required to install the Hikari user service." >&2
    exit 1
fi

uv sync --project "$PROJECT_DIR" --no-dev

if [[ ! -e "$PROJECT_DIR/hikari.toml" ]]; then
    uv run --project "$PROJECT_DIR" hikari config
fi

mkdir -p "$UNIT_DIR"

systemd_escape_path() {
    local value="$1"
    value="${value//\\/\\x5c}"
    value="${value// /\\x20}"
    value="${value//\"/\\x22}"
    value="${value//%/%%}"
    printf '%s' "$value"
}

PROJECT_DIR_UNIT="$(systemd_escape_path "$PROJECT_DIR")"
HIKARI_BIN_UNIT="$(systemd_escape_path "$PROJECT_DIR/.venv/bin/hikari")"

cat > "$UNIT_DIR/hikari.service" <<UNIT
[Unit]
Description=Hikari photometry web dashboard
After=network.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_DIR_UNIT
ExecStart=$HIKARI_BIN_UNIT dashboard
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now hikari.service

echo "Hikari service installed. Web UI: http://127.0.0.1:8181"
