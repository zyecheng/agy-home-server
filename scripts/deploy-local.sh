#!/usr/bin/env bash
# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause
#
# Deploy from a local dev checkout (e.g. ~/dev/agy-home-server) to the live
# home-server runtime directory without disturbing secrets, SQLite DB, or
# active missions. Runs offline Tier 1 tests before touching production unless
# --skip-tests is passed.
#
# Usage:
#   ./scripts/deploy-local.sh
#   ./scripts/deploy-local.sh --service-user agy-prod
#   ./scripts/deploy-local.sh --service-user agy --target-dir /home/agy/agy-server --skip-tests

set -euo pipefail

SERVICE_USER="agy"
TARGET_DIR=""
SKIP_TESTS=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --service-user)
            SERVICE_USER="${2:?--service-user requires a value}"
            shift 2
            ;;
        --target-dir)
            TARGET_DIR="${2:?--target-dir requires a value}"
            shift 2
            ;;
        --skip-tests)
            SKIP_TESTS=1
            shift
            ;;
        -h|--help)
            sed -n '1,16p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    echo "Service user '$SERVICE_USER' does not exist." >&2
    exit 1
fi

SERVICE_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"
if [[ -z "$SERVICE_HOME" || ! -d "$SERVICE_HOME" ]]; then
    echo "Could not resolve home directory for '$SERVICE_USER'." >&2
    exit 1
fi

if [[ -z "$TARGET_DIR" ]]; then
    TARGET_DIR="$SERVICE_HOME/agy-server"
fi

ALPHA_DIR="$SERVICE_HOME/alpha-assistant"
SCOUT_DIR="$SERVICE_HOME/agy-scout-sandbox"
LOCAL_BIN="$SERVICE_HOME/.local/bin"

if [[ "$(readlink -f "$REPO_ROOT")" == "$(readlink -f "$TARGET_DIR")" ]]; then
    echo "Refusing to deploy from live target dir ($TARGET_DIR). Keep a separate dev checkout (e.g. ~/dev/agy-home-server)." >&2
    exit 1
fi

if [[ "$SKIP_TESTS" -eq 0 ]]; then
    echo "Running offline Tier 1 tests in dev checkout ($REPO_ROOT) before touching production..."
    (cd "$REPO_ROOT" && python3 -m unittest discover -s tests)
fi

echo "Deploying $REPO_ROOT -> $TARGET_DIR (service user: $SERVICE_USER)..."

sudo install -d -o "$SERVICE_USER" -g "$SERVICE_USER" \
    "$TARGET_DIR" \
    "$ALPHA_DIR/.agents/skills/plan-research-dag" \
    "$ALPHA_DIR/.agents/skills/manage-missions" \
    "$ALPHA_DIR/memory" \
    "$ALPHA_DIR/inbox" \
    "$ALPHA_DIR/watchers/missions" \
    "$ALPHA_DIR/watchers/reports" \
    "$SCOUT_DIR/.agents" \
    "$LOCAL_BIN"

sudo install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" \
    "$TARGET_DIR/data" \
    "$TARGET_DIR/data/backups" \
    "$TARGET_DIR/watcher-ipc" \
    "$ALPHA_DIR/watchers/state" \
    "$ALPHA_DIR/watchers/triggers" \
    "$ALPHA_DIR/watchers/ledger"

# Copy repo code excluding dev/runtime artifacts so production .env, data/, and watcher-ipc/ stay intact
tar -C "$REPO_ROOT" \
    --exclude=".git" \
    --exclude="vm" \
    --exclude=".env" \
    --exclude=".venv" \
    --exclude="__pycache__" \
    --exclude="data" \
    --exclude="watcher-ipc" \
    -cf - . | sudo -u "$SERVICE_USER" tar -xf - -C "$TARGET_DIR"

sudo find "$TARGET_DIR/server" "$TARGET_DIR/systemd" "$TARGET_DIR/alpha-workspace" "$TARGET_DIR/scout-sandbox" "$TARGET_DIR/tests" \
    -type f -exec sed -i 's/\r$//' {} +

sudo chmod +x \
    "$TARGET_DIR/server/bot.py" \
    "$TARGET_DIR/server/hook_notify.py" \
    "$TARGET_DIR/server/hook_approve.py" \
    "$TARGET_DIR/server/hook_scout_guard.py" \
    "$TARGET_DIR/server/alpha_ssh.py" \
    "$TARGET_DIR/server/set_env.py" \
    "$TARGET_DIR/tests/fake_agy.py"

# Helper to install a config/skill/unit file rewriting default /home/agy paths when deploying under another user/dir
install_rewritten() {
    local src="$1"
    local dst="$2"
    local owner="$3"
    local tmp_out
    tmp_out="$(mktemp)"
    sed \
        -e "s|/home/agy/agy-server|$TARGET_DIR|g" \
        -e "s|/home/agy|$SERVICE_HOME|g" \
        -e "s|^User=agy$|User=$SERVICE_USER|g" \
        "$src" > "$tmp_out"
    if [[ "$owner" == "root" ]]; then
        sudo install -m 644 "$tmp_out" "$dst"
    else
        sudo install -m 644 -o "$owner" -g "$owner" "$tmp_out" "$dst"
    fi
    rm -f "$tmp_out"
}

echo "Syncing Alpha workspace, scout sandbox, hooks, skills, and systemd units..."
sudo install -m 644 -o "$SERVICE_USER" -g "$SERVICE_USER" \
    "$TARGET_DIR/alpha-workspace/GEMINI.md" "$ALPHA_DIR/GEMINI.md"
install_rewritten "$TARGET_DIR/alpha-workspace/.agents/hooks.json" "$ALPHA_DIR/.agents/hooks.json" "$SERVICE_USER"
sudo rm -rf "$ALPHA_DIR/.agents/skills/watch-missions"
install_rewritten "$TARGET_DIR/alpha-workspace/.agents/skills/plan-research-dag/SKILL.md" \
    "$ALPHA_DIR/.agents/skills/plan-research-dag/SKILL.md" "$SERVICE_USER"
install_rewritten "$TARGET_DIR/alpha-workspace/.agents/skills/manage-missions/SKILL.md" \
    "$ALPHA_DIR/.agents/skills/manage-missions/SKILL.md" "$SERVICE_USER"
install_rewritten "$TARGET_DIR/scout-sandbox/.agents/hooks.json" "$SCOUT_DIR/.agents/hooks.json" "$SERVICE_USER"
sudo install -m 644 -o "$SERVICE_USER" -g "$SERVICE_USER" \
    "$TARGET_DIR/scout-sandbox/.agents/settings.json" "$SCOUT_DIR/.agents/settings.json"

sudo -u "$SERVICE_USER" ln -sf "$TARGET_DIR/server/alpha_ssh.py" "$LOCAL_BIN/alpha-ssh"

for unit in \
    agy-telegram.service \
    agy-watcher.service \
    agy-watcher.timer \
    agy-watcher-run.path \
    agy-health.service \
    agy-health.timer; do
    install_rewritten "$TARGET_DIR/systemd/$unit" "/etc/systemd/system/$unit" "root"
done

sudo systemctl daemon-reload
sudo systemctl enable agy-telegram.service
sudo systemctl restart agy-telegram.service
sudo systemctl is-active agy-telegram.service
sudo systemctl enable --now agy-watcher.timer agy-watcher-run.path agy-health.timer

for _ in 1 2 3 4 5; do
    if curl -fsS http://127.0.0.1:8765/health; then
        echo ""
        echo "Local deploy complete!"
        exit 0
    fi
    sleep 1
done

echo "Bridge health check failed" >&2
exit 1
