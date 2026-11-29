#!/bin/bash
# ONE-TIME setup on each Pi so "Update all printers" in the admin app works. Run it after pulling this version:
#   sudo bash pi/setup_remote_updates.sh            (service name other than spy-print-worker? pass it as 1st argument)
set -e
SERVICE="${1:-spy-print-worker}"
DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$DIR/.." && pwd)"
systemctl cat "$SERVICE" >/dev/null 2>&1 || { echo "Service $SERVICE not found. Run: systemctl list-units | grep -i print"; exit 1; }
RUNAS="$(systemctl show -p User --value "$SERVICE")"; RUNAS="${RUNAS:-root}"

mkdir -p "/etc/systemd/system/$SERVICE.service.d"
cat > "/etc/systemd/system/$SERVICE.service.d/remote-update.conf" <<CONF
# added by setup_remote_updates.sh: restart after an update, and undo an update that can't start
[Unit]
StartLimitIntervalSec=0
[Service]
Restart=always
RestartSec=5
ExecStartPre=-/bin/bash $DIR/update_guard.sh
CONF
systemctl daemon-reload

# The worker runs git as "$RUNAS": git refuses repos owned by another user unless they're marked safe.
sudo -u "$RUNAS" -H git config --global --get-all safe.directory 2>/dev/null | grep -qx "$REPO" \
  || sudo -u "$RUNAS" -H git config --global --add safe.directory "$REPO"
echo "Checking that $RUNAS can download updates from GitHub without a password..."
if sudo -u "$RUNAS" -H env GIT_TERMINAL_PROMPT=0 git -C "$REPO" fetch --quiet; then
  echo "  OK"
else
  echo "  NOT OK: $RUNAS can't fetch. If the GitHub repo is private, give this Pi a read-only deploy key"
  echo "  (or use a public repo / token in the remote URL), then run this script again."
fi
if [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]; then
  echo "  NOTE: this Pi has local changes to tracked files - remote updates will refuse until they're removed:"
  git -C "$REPO" status --short --untracked-files=no
fi
systemctl restart "$SERVICE"
echo "Done. $SERVICE restarted; this printer now takes updates from the admin app."
