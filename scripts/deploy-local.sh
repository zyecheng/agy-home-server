#!/usr/bin/env bash
# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause
#
# Deploy v3 Autonomous Missions from a local dev checkout to the live home-server
# runtime directory without disturbing secrets, SQLite DB, or ~/missions/ repos.
#
# Usage:
#   ./scripts/deploy-local.sh
#   ./scripts/deploy-local.sh --service-user zyecheng-agents --base-dir /home/zyecheng-agents/agy-periodic-agent-tasks
#   ./scripts/deploy-local.sh --service-user agy --target-dir /home/agy/agy-server --skip-tests

set -euo pipefail

SERVICE_USER="agy"
BASE_DIR=""
TARGET_DIR=""
SKIP_TESTS=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --service-user)
            SERVICE_USER="${2:?--service-user requires a value}"
            shift 2
            ;;
        --base-dir)
            BASE_DIR="${2:?--base-dir requires a value}"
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
            sed -n '1,14p' "$0"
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

if [[ -z "$BASE_DIR" ]]; then
    BASE_DIR="$SERVICE_HOME"
elif [[ "$BASE_DIR" != /* ]]; then
    BASE_DIR="$SERVICE_HOME/$BASE_DIR"
fi
BASE_DIR="${BASE_DIR%/}"

if [[ -z "$TARGET_DIR" ]]; then
    TARGET_DIR="$BASE_DIR/agy-server"
fi

MISSIONS_DIR="$BASE_DIR/missions"
ALPHA_DIR="$BASE_DIR/alpha"
CREDENTIALS_DIR="$BASE_DIR/credentials"
GEMINI_CFG="$SERVICE_HOME/.gemini/config"

if [[ "$(readlink -f "$REPO_ROOT")" == "$(readlink -f "$TARGET_DIR")" ]]; then
    echo "Refusing to deploy from live target dir ($TARGET_DIR). Keep a separate dev checkout." >&2
    exit 1
fi

if [[ "$SKIP_TESTS" -eq 0 ]]; then
    echo "Running offline Tier 1 tests in dev checkout ($REPO_ROOT) before touching production..."
    (cd "$REPO_ROOT" && python3 -m unittest discover -s tests)
fi

echo "Deploying v3 $REPO_ROOT -> $TARGET_DIR (service user: $SERVICE_USER, base dir: $BASE_DIR)..."

sudo install -d -o "$SERVICE_USER" -g "$SERVICE_USER" \
    "$BASE_DIR" \
    "$TARGET_DIR" \
    "$MISSIONS_DIR" \
    "$ALPHA_DIR" \
    "$ALPHA_DIR/.agents" \
    "$ALPHA_DIR/.agents/skills" \
    "$ALPHA_DIR/.agents/skills/manage-missions" \
    "$SERVICE_HOME/.gemini" \
    "$GEMINI_CFG" \
    "$GEMINI_CFG/skills"

sudo install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" \
    "$TARGET_DIR/data" \
    "$TARGET_DIR/data/backups" \
    "$TARGET_DIR/data/staged_merges" \
    "$ALPHA_DIR/inbox" \
    "$SERVICE_HOME/.gemini/antigravity-cli"

# Strict OS-level credentials folder (root:root 0700; loaded by systemd EnvironmentFile= as root)
sudo install -d -m 700 -o root -g root "$CREDENTIALS_DIR"
if sudo test -f "$TARGET_DIR/.env"; then
    if ! sudo test -f "$CREDENTIALS_DIR/.env"; then
        echo "Migrating legacy $TARGET_DIR/.env -> $CREDENTIALS_DIR/.env (root:root 0600)..."
        sudo install -m 600 -o root -g root "$TARGET_DIR/.env" "$CREDENTIALS_DIR/.env"
    fi
    sudo rm -f "$TARGET_DIR/.env"
fi
if sudo test -f "$CREDENTIALS_DIR/.env"; then
    sudo chown root:root "$CREDENTIALS_DIR/.env"
    sudo chmod 600 "$CREDENTIALS_DIR/.env"
fi
# Remove legacy on-disk ipc.token (now stored in systemd RuntimeDirectory /run/agy-telegram/ipc.token)
sudo rm -f "$TARGET_DIR/data/ipc.token"

sudo rm -rf "$TARGET_DIR/server" "$TARGET_DIR/tests" "$TARGET_DIR/global-config" "$TARGET_DIR/alpha-workspace" "$TARGET_DIR/systemd"

tar -C "$REPO_ROOT" \
    --exclude=".git" \
    --exclude="vm" \
    --exclude=".env" \
    --exclude=".venv" \
    --exclude="__pycache__" \
    --exclude="data" \
    --exclude="watcher-ipc" \
    -cf - . | sudo -u "$SERVICE_USER" tar -xf - -C "$TARGET_DIR"

sudo find "$TARGET_DIR/server" "$TARGET_DIR/systemd" "$TARGET_DIR/global-config" "$TARGET_DIR/alpha-workspace" "$TARGET_DIR/tests" \
    -type f -exec sed -i 's/\r$//' {} +

sudo chmod +x \
    "$TARGET_DIR/server/hooks/hook_approve.py" \
    "$TARGET_DIR/server/set_env.py" \
    "$TARGET_DIR/server/cli.py" \
    "$TARGET_DIR/tests/fake_agy_v3.py"

install_rewritten() {
    local src="$1"
    local dst="$2"
    local owner="$3"
    local tmp_out
    tmp_out="$(mktemp)"
    sudo sed \
        -e "s|/home/agy/agy-server|$TARGET_DIR|g" \
        -e "s|/home/agy/missions|$MISSIONS_DIR|g" \
        -e "s|/home/agy/alpha|$ALPHA_DIR|g" \
        -e "s|/home/agy/credentials|$CREDENTIALS_DIR|g" \
        -e "s|AGY_BASE_DIR=/home/agy|AGY_BASE_DIR=$BASE_DIR|g" \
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

echo "Syncing global hooks, skills, shared rules, AppArmor profile, and systemd units..."
install_rewritten "$TARGET_DIR/global-config/hooks.json" "$GEMINI_CFG/hooks.json" "$SERVICE_USER"
for skill_dir in "$REPO_ROOT/global-config/skills"/*/; do
    [[ -d "$skill_dir" ]] || continue
    skill_name="$(basename "$skill_dir")"
    sudo rm -rf "$GEMINI_CFG/skills/$skill_name"
    sudo cp -r "$TARGET_DIR/global-config/skills/$skill_name" "$GEMINI_CFG/skills/$skill_name"
    if [[ "$BASE_DIR" != "$SERVICE_HOME" ]]; then
        sudo find "$GEMINI_CFG/skills/$skill_name" -type f -name "*.md" -exec sed -i \
            -e "s|~/missions|$MISSIONS_DIR|g" \
            -e "s|~/alpha|$ALPHA_DIR|g" \
            -e "s|/home/agy/agy-server|$TARGET_DIR|g" {} +
    fi
    sudo chown -R "$SERVICE_USER:$SERVICE_USER" "$GEMINI_CFG/skills/$skill_name"
    sudo chmod -R u+rwX,go+rX,go-w "$GEMINI_CFG/skills/$skill_name"
done
install_rewritten "$TARGET_DIR/global-config/missions-GEMINI.md" "$MISSIONS_DIR/GEMINI.md" "$SERVICE_USER"
install_rewritten "$TARGET_DIR/alpha-workspace/GEMINI.md" "$ALPHA_DIR/GEMINI.md" "$SERVICE_USER"
install_rewritten "$TARGET_DIR/alpha-workspace/.agents/skills/manage-missions/SKILL.md" "$ALPHA_DIR/.agents/skills/manage-missions/SKILL.md" "$SERVICE_USER"
if [[ "$BASE_DIR" != "$SERVICE_HOME" ]]; then
    sudo sed -i -e "s|~/missions|$MISSIONS_DIR|g" -e "s|~/alpha|$ALPHA_DIR|g" \
        "$MISSIONS_DIR/GEMINI.md" \
        "$ALPHA_DIR/GEMINI.md" \
        "$ALPHA_DIR/.agents/skills/manage-missions/SKILL.md"
    printf 'MISSIONS_DIR=%s\nALPHA_DIR=%s\n' "$MISSIONS_DIR" "$ALPHA_DIR" \
        | sudo env BRIDGE_ENV_FILE="$CREDENTIALS_DIR/.env" python3 "$TARGET_DIR/server/set_env.py"
    sudo chown root:root "$CREDENTIALS_DIR/.env"
    sudo chmod 600 "$CREDENTIALS_DIR/.env"
fi

if command -v apparmor_parser >/dev/null 2>&1; then
    install_rewritten "$TARGET_DIR/global-config/apparmor/agy" "/etc/apparmor.d/agy" "root"
    sudo apparmor_parser -r /etc/apparmor.d/agy
    if sudo test -f "$TARGET_DIR/global-config/apparmor/bwrap"; then
        install_rewritten "$TARGET_DIR/global-config/apparmor/bwrap" "/etc/apparmor.d/bwrap" "root"
        sudo apparmor_parser -r /etc/apparmor.d/bwrap
    fi
fi

sudo systemctl disable --now agy-watcher.timer agy-watcher-run.path agy-watcher.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/agy-watcher.service /etc/systemd/system/agy-watcher.timer /etc/systemd/system/agy-watcher-run.path

for unit in \
    agy-telegram.service \
    agy-health.service \
    agy-health.timer; do
    install_rewritten "$TARGET_DIR/systemd/$unit" "/etc/systemd/system/$unit" "root"
done

sudo systemctl daemon-reload
sudo systemctl enable agy-telegram.service
sudo systemctl restart agy-telegram.service
sudo systemctl is-active agy-telegram.service
sudo systemctl enable --now agy-health.timer

for _ in 1 2 3 4 5; do
    if curl -fsS http://127.0.0.1:8765/health; then
        echo ""
        echo "Local deploy complete!"
        exit 0
    fi
    sleep 1
done

echo "Mission Control health check failed" >&2
exit 1
