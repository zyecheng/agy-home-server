# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

param(
    [string]$TargetHost = "agy-staging",
    [string]$RemoteDir = "~/agy-server"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DeployId = [guid]::NewGuid().ToString("N")
$TmpTar = Join-Path $env:TEMP "agy-server-deploy-$DeployId.tar.gz"
$RemoteArchive = "$RemoteDir/.deploy-$DeployId.tar.gz"

try {
    Write-Host "Packing $RepoRoot -> $TmpTar..."
    tar.exe -C $RepoRoot --exclude=".git" --exclude="vm" --exclude=".env" --exclude=".venv" --exclude="__pycache__" --exclude="data" --exclude="watcher-ipc" -czf $TmpTar .
    if ($LASTEXITCODE -ne 0) { throw "tar pack failed" }

    Write-Host "Uploading and extracting to ${TargetHost}:${RemoteDir}..."
    ssh $TargetHost "mkdir -p $RemoteDir $RemoteDir/data $RemoteDir/data/backups $RemoteDir/data/staged_merges ~/missions ~/alpha/.agents/skills/manage-missions ~/alpha/inbox ~/.gemini/config/skills/create-mission ~/.gemini/config/skills/commit-audit && chmod 700 $RemoteDir/data $RemoteDir/data/backups $RemoteDir/data/staged_merges ~/alpha/inbox"
    if ($LASTEXITCODE -ne 0) { throw "SSH mkdir failed" }

    scp -q $TmpTar "${TargetHost}:${RemoteArchive}"
    if ($LASTEXITCODE -ne 0) { throw "scp upload failed" }

    Write-Host "Syncing v3 code, global hooks/skills, AppArmor profile, and systemd units..."
    $remoteCmd = @"
set -euo pipefail
REMOTE_DIR=$RemoteDir
ARCHIVE=$RemoteArchive
trap 'rm -f "`$ARCHIVE"' EXIT
rm -rf "`$REMOTE_DIR/server" "`$REMOTE_DIR/tests" "`$REMOTE_DIR/global-config" "`$REMOTE_DIR/alpha-workspace" "`$REMOTE_DIR/systemd"
tar -xzf "`$ARCHIVE" -C "`$REMOTE_DIR"
rm -f "`$ARCHIVE"
find "`$REMOTE_DIR/server" "`$REMOTE_DIR/systemd" "`$REMOTE_DIR/global-config" "`$REMOTE_DIR/alpha-workspace" "`$REMOTE_DIR/tests" -type f -exec sed -i 's/\r`$//' {} +
chmod +x "`$REMOTE_DIR/server/hooks/hook_approve.py" "`$REMOTE_DIR/server/set_env.py" "`$REMOTE_DIR/server/cli.py" "`$REMOTE_DIR/tests/fake_agy_v3.py"
cp "`$REMOTE_DIR/global-config/hooks.json" ~/.gemini/config/hooks.json
cp "`$REMOTE_DIR/global-config/skills/create-mission/SKILL.md" ~/.gemini/config/skills/create-mission/SKILL.md
cp "`$REMOTE_DIR/global-config/skills/create-mission/checklist.md" ~/.gemini/config/skills/create-mission/checklist.md
cp "`$REMOTE_DIR/global-config/skills/commit-audit/SKILL.md" ~/.gemini/config/skills/commit-audit/SKILL.md
cp "`$REMOTE_DIR/global-config/missions-GEMINI.md" ~/missions/GEMINI.md
cp "`$REMOTE_DIR/alpha-workspace/GEMINI.md" ~/alpha/GEMINI.md
cp "`$REMOTE_DIR/alpha-workspace/.agents/skills/manage-missions/SKILL.md" ~/alpha/.agents/skills/manage-missions/SKILL.md
if command -v apparmor_parser >/dev/null 2>&1; then
    sudo cp "`$REMOTE_DIR/global-config/apparmor/agy" /etc/apparmor.d/agy
    sudo apparmor_parser -r /etc/apparmor.d/agy
    if [ -f "`$REMOTE_DIR/global-config/apparmor/bwrap" ]; then
        sudo cp "`$REMOTE_DIR/global-config/apparmor/bwrap" /etc/apparmor.d/bwrap
        sudo apparmor_parser -r /etc/apparmor.d/bwrap
    fi
fi
sudo systemctl disable --now agy-watcher.timer agy-watcher-run.path agy-watcher.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/agy-watcher.service /etc/systemd/system/agy-watcher.timer /etc/systemd/system/agy-watcher-run.path
sudo cp "`$REMOTE_DIR/systemd/agy-telegram.service" /etc/systemd/system/agy-telegram.service
sudo cp "`$REMOTE_DIR/systemd/agy-health.service" /etc/systemd/system/agy-health.service
sudo cp "`$REMOTE_DIR/systemd/agy-health.timer" /etc/systemd/system/agy-health.timer
sudo systemctl daemon-reload
sudo systemctl enable agy-telegram.service
sudo systemctl restart agy-telegram.service
sudo systemctl is-active agy-telegram.service
sudo systemctl enable --now agy-health.timer
for i in 1 2 3 4 5; do
    if curl -fsS http://127.0.0.1:8765/health; then
        echo ""
        exit 0
    fi
    sleep 1
done
echo "Mission Control health check failed" >&2
exit 1
"@
    $remoteCmd | ssh -T $TargetHost "tr -d '\r' | bash -s"
    if ($LASTEXITCODE -ne 0) { throw "Remote deploy failed" }

    Write-Host "Deploy complete!"
} finally {
    if (Test-Path $TmpTar) {
        Remove-Item -Path $TmpTar -Force -ErrorAction SilentlyContinue
    }
}
