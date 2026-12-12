#!/usr/bin/env bash
set -euo pipefail

ODM_PURGE_DATA=0
if [[ "${1:-}" == "--purge-data" ]]; then
  ODM_PURGE_DATA=1
  shift
fi
if (($#)); then
  printf 'Aufruf: sudo ./uninstall.sh [--purge-data]\n' >&2
  exit 2
fi
if ((EUID != 0)); then
  printf 'FEHLER: als root ausführen: sudo ./uninstall.sh\n' >&2
  exit 1
fi

# Stop the trigger first; never interrupt an applying helper with SIGTERM.
systemctl disable --now open-dachs-manager-update.path 2>/dev/null || true
if systemctl is-active --quiet open-dachs-manager-update.service; then
  echo 'FEHLER: Update läuft; nach Abschluss erneut deinstallieren. Update-Trigger ist deaktiviert.' >&2
  exit 1
fi
systemctl disable --now open-dachs-manager-web.service open-dachs-manager-serial.service 2>/dev/null || true
rm -f -- /etc/systemd/system/open-dachs-manager-update.path
rm -f -- /etc/systemd/system/open-dachs-manager-update.service
rm -f -- /etc/systemd/system/open-dachs-manager-web.service
rm -f -- /etc/systemd/system/open-dachs-manager-serial.service
systemctl daemon-reload
rm -f -- /usr/local/bin/open-dachs
rm -f -- /usr/local/bin/open-dachs-manager
rm -rf -- /opt/open-dachs-manager
rm -rf -- /etc/open-dachs-manager
rm -f -- /usr/local/libexec/open-dachs-update-helper
rm -f -- /usr/local/share/open-dachs-manager/update_release_public_key.pem
rm -rf -- /run/open-dachs-manager-updater

if ((ODM_PURGE_DATA)); then
  rm -rf -- /var/lib/open-dachs-manager
  rm -rf -- /var/lib/open-dachs-manager-updater
  userdel open-dachs 2>/dev/null || true
  groupdel open-dachs 2>/dev/null || true
  printf 'Open Dachs Manager und alle lokalen Daten wurden entfernt.\n'
else
  printf 'Open Dachs Manager wurde entfernt. Lokale Daten bleiben unter /var/lib/open-dachs-manager erhalten.\n'
fi
