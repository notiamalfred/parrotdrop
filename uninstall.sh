#!/usr/bin/env bash
# Remove parrotdrop. With --remove-owly or --purge-owly (and root), also remove Owly.
set -euo pipefail

REMOVE_OWLY=0
PURGE_OWLY=0

for arg in "$@"; do
  case "$arg" in
    --remove-owly) REMOVE_OWLY=1 ;;
    --purge-owly)
      REMOVE_OWLY=1
      PURGE_OWLY=1
      ;;
    -h | --help)
      cat <<'EOF'
Usage:
  ./uninstall.sh                      remove the per-user wrapper, if present
  sudo ./uninstall.sh                 remove the system wrapper
  sudo ./uninstall.sh --remove-owly   also stop and remove the owly package (keeps /etc config)
  sudo ./uninstall.sh --purge-owly    also stop and purge owly and its /etc config (incl. NM rule)
EOF
      exit 0
      ;;
    *)
      printf 'uninstall.sh: unknown option: %s\n' "$arg" >&2
      exit 1
      ;;
  esac
done

remove_if_present() {
  local target="$1"
  if [[ -e "$target" || -L "$target" ]]; then
    rm -f "$target"
    printf 'Removed %s\n' "$target"
  else
    printf '%s not found (already removed).\n' "$target"
  fi
}

if [[ $EUID -eq 0 ]]; then
  remove_if_present "/usr/local/bin/parrotdrop"
  if [[ $REMOVE_OWLY -eq 1 ]]; then
    systemctl disable --now owlyd.service 2>/dev/null || true
    if [[ $PURGE_OWLY -eq 1 ]]; then
      DEBIAN_FRONTEND=noninteractive apt-get purge -y owly || true
      nmcli general reload conf >/dev/null 2>&1 || true
      printf 'Purged the owly package and system config (including its NetworkManager awdl0 rule).\n'
    else
      DEBIAN_FRONTEND=noninteractive apt-get remove -y owly || true
      printf 'Removed the owly package. System config in /etc/owly and /etc/NetworkManager/conf.d was kept; use --purge-owly to remove it.\n'
    fi
  fi
else
  remove_if_present "${HOME}/.local/bin/parrotdrop"
  if [[ $REMOVE_OWLY -eq 1 ]]; then
    printf 'Owly is a system package; run: sudo %s %s\n' "$0" "$([[ $PURGE_OWLY -eq 1 ]] && printf -- '--purge-owly' || printf -- '--remove-owly')" >&2
    exit 1
  fi
fi