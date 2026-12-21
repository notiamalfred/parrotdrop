#!/usr/bin/env bash
# Install Owly (the AirDrop/AWDL engine) and parrotdrop.
#
#   sudo ./install.sh                                    # system install (pinned 0.4.3)
#   ./install.sh --user                                  # wrapper only; owly must already exist
#   sudo ./install.sh --deb FILE.deb [--sha256 HASH]     # local checksum-verified owly package
#
# Owly is MIT-licensed software by T4T5:
#   https://github.com/t4t5/owly
set -euo pipefail

OWLY_VERSION="0.4.3"
OWLY_ARCH="amd64"
OWLY_DEB="owly_${OWLY_VERSION}-1_${OWLY_ARCH}.deb"
OWLY_SHA256="bbad6251ed796b3815c40babb7f556b85c213d09ca910bf33d2d16b5b21fd2ab"
OWLY_URL="https://github.com/t4t5/owly/releases/download/v${OWLY_VERSION}/${OWLY_DEB}"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WRAPPER_SOURCE="${SCRIPT_DIR}/parrotdrop.py"

MODE="system"
DEB_PATH=""
EXPECTED_SHA256="$OWLY_SHA256"
CUSTOM_SHA256=0
FORCE=0

usage() {
  cat <<'EOF'
Usage:
  sudo ./install.sh [--deb PATH] [--sha256 HEX] [--force]
  ./install.sh --user

  --user          install only the parrotdrop wrapper into ~/.local/bin
                  (use this when owly 0.4.0+ is already installed)
  --deb PATH      install this owly .deb instead of downloading it
  --sha256 HEX    expected SHA-256 for --deb (use when installing a newer release)
  --force         reinstall/downgrade owly even if an equal or newer version exists
  -h, --help      show this help
EOF
}

die() {
  printf 'install.sh: %s\n' "$*" >&2
  exit 1
}

ver_ge() {
  local a="$1" b="$2"
  if command -v dpkg >/dev/null 2>&1; then
    dpkg --compare-versions "$a" ge "$b"
  else
    [[ "$(printf '%s\n%s\n' "$b" "$a" | sort -V | head -n1)" == "$b" ]]
  fi
}

ver_gt() {
  local a="$1" b="$2"
  if command -v dpkg >/dev/null 2>&1; then
    dpkg --compare-versions "$a" gt "$b"
  else
    [[ "$a" != "$b" ]] && ver_ge "$a" "$b"
  fi
}

while (($#)); do
  case "$1" in
    --user)
      MODE="user"
      ;;
    --deb)
      [[ $# -ge 2 ]] || die "--deb needs a path"
      DEB_PATH="$2"
      shift
      ;;
    --sha256)
      [[ $# -ge 2 ]] || die "--sha256 needs a 64-character hex digest"
      EXPECTED_SHA256="${2,,}"
      CUSTOM_SHA256=1
      shift
      ;;
    --force)
      FORCE=1
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      die "unknown option: $1 (try --help)"
      ;;
  esac
  shift
done

[[ -f "$WRAPPER_SOURCE" ]] || die "missing $WRAPPER_SOURCE"

if [[ $CUSTOM_SHA256 -eq 1 ]]; then
  [[ -n "$DEB_PATH" ]] || die "--sha256 can only be used with --deb"
  [[ "$EXPECTED_SHA256" =~ ^[0-9a-f]{64}$ ]] || die "invalid --sha256 digest: $EXPECTED_SHA256"
fi

install_wrapper() {
  local dest_dir="$1"
  install -d "$dest_dir"
  install -m 0755 "$WRAPPER_SOURCE" "${dest_dir}/parrotdrop"
  printf 'Installed %s\n' "${dest_dir}/parrotdrop"
}

verify_owly_deb() {
  local file="$1" actual
  [[ -f "$file" ]] || die "no such file: $file"
  actual="$(sha256sum "$file" | awk '{print $1}')"
  if [[ "$actual" != "$EXPECTED_SHA256" ]]; then
    die "checksum mismatch for $file
  expected: $EXPECTED_SHA256
  actual:   $actual
Refusing to install an unexpected package. Pass --sha256 HEX if installing a verified newer release."
  fi
}

# ---------------------------------------------------------------------------
# Wrapper-only install
# ---------------------------------------------------------------------------
if [[ "$MODE" == "user" ]]; then
  [[ -z "$DEB_PATH" && $FORCE -eq 0 && $CUSTOM_SHA256 -eq 0 ]] ||
    die "--deb, --sha256, and --force cannot be combined with --user"
  [[ $EUID -ne 0 ]] || die "--user must be run without sudo"
  command -v owly >/dev/null 2>&1 ||
    die "owly is not installed. Run: sudo $0"
  version="$(owly --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
  [[ -n "$version" ]] || die "could not determine the owly version"
  if ! ver_ge "$version" "0.4.0"; then
    die "owly $version is too old; parrotdrop needs 0.4.0+"
  fi

  dest="${HOME}/.local/bin"
  install_wrapper "$dest"
  case ":${PATH}:" in
    *":${dest}:"*) ;;
    *) printf 'Note: %s is not on your PATH. Add it, for example:\n  export PATH="$HOME/.local/bin:$PATH"\n' "$dest" ;;
  esac
  printf '\nNext:\n  parrotdrop doctor\n  parrotdrop send --to "Your iPhone" FILE\n'
  exit 0
fi

# ---------------------------------------------------------------------------
# System install
# ---------------------------------------------------------------------------
[[ $EUID -eq 0 ]] || die "system install needs root. Run: sudo \"$0\" $*"

if ! command -v apt-get >/dev/null 2>&1 || ! command -v dpkg >/dev/null 2>&1; then
  die "this installer currently supports Debian/Ubuntu/Parrot (apt/dpkg)."
fi

host_arch="$(dpkg --print-architecture)"
if [[ -z "$DEB_PATH" && "$host_arch" != "$OWLY_ARCH" ]]; then
  die "pinned download is for ${OWLY_ARCH}, but this host is ${host_arch}. Download the matching .deb from https://github.com/t4t5/owly/releases and pass --deb PATH --sha256 HEX."
fi

target_version="$OWLY_VERSION"
if [[ -n "$DEB_PATH" ]]; then
  [[ -f "$DEB_PATH" ]] || die "no such file: $DEB_PATH"
  deb_ver="$(dpkg-deb -f "$DEB_PATH" Version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
  if [[ -n "$deb_ver" ]]; then
    target_version="$deb_ver"
  fi
fi

current=""
if command -v owly >/dev/null 2>&1; then
  current="$(owly --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
fi

skip_owly=0
apt_flags=()
if [[ -n "$current" ]]; then
  if ver_gt "$current" "$target_version"; then
    if [[ $FORCE -eq 1 ]]; then
      printf 'Forcing downgrade of owly %s -> %s.\n' "$current" "$target_version"
      apt_flags+=(--allow-downgrades)
    else
      printf 'owly %s is newer than %s; leaving it alone (pass --force to override).\n' "$current" "$target_version"
      skip_owly=1
    fi
  elif ver_ge "$current" "$target_version"; then
    if [[ $FORCE -eq 1 ]]; then
      printf 'Forcing reinstall of owly %s.\n' "$target_version"
      apt_flags+=(--reinstall)
    else
      printf 'owly %s is already installed; leaving it alone (pass --force to reinstall).\n' "$current"
      skip_owly=1
    fi
  fi
fi

if [[ $skip_owly -eq 0 ]]; then
  tmpdir=""
  if [[ -z "$DEB_PATH" ]]; then
    tmpdir="$(mktemp -d)"
    trap 'if [[ -n "${tmpdir:-}" ]]; then rm -rf "$tmpdir"; fi' EXIT
    DEB_PATH="${tmpdir}/${OWLY_DEB}"
    printf 'Downloading owly %s…\n' "$OWLY_VERSION"
    if command -v curl >/dev/null 2>&1; then
      curl --proto '=https' --tlsv1.2 -fL --retry 3 --connect-timeout 20 -o "$DEB_PATH" "$OWLY_URL"
    elif command -v wget >/dev/null 2>&1; then
      wget --https-only --secure-protocol=TLSv1_2 -O "$DEB_PATH" "$OWLY_URL"
    else
      die "curl or wget is required to download owly"
    fi
  fi

  verify_owly_deb "$DEB_PATH"
  DEB_PATH="$(realpath "$DEB_PATH")"

  printf 'Installing owly %s…\n' "$target_version"
  DEBIAN_FRONTEND=noninteractive apt-get install -y "${apt_flags[@]}" "$DEB_PATH"

  if [[ -d /run/systemd/system ]]; then
    systemctl daemon-reload || true
    systemctl enable --now owlyd.service ||
      printf 'warning: could not start owlyd; it should start on first use via D-Bus.\n' >&2
  fi
fi

install_wrapper "/usr/local/bin"

# Reload NetworkManager's conf.d so it ignores awdl0/owlymon0 (the owly
# package ships the rule; NM reads it only at startup or on reload).
if command -v nmcli >/dev/null 2>&1 && systemctl is-active --quiet NetworkManager 2>/dev/null; then
  nmcli general reload conf >/dev/null 2>&1 || true
fi

printf '\nChecking the radio (this does not take Wi-Fi down):\n'
owly doctor || true

cat <<'EOF'

Installed. Next steps:
  1. On the iPhone: Settings > General > AirDrop > "Everyone for 10 minutes".
     Unlock it and keep it nearby.
  2. Check this computer:
       parrotdrop doctor
  3. Send:
       parrotdrop send --to "Your iPhone" FILE
       parrotdrop send FILE            # browse and pick
       parrotdrop send --first FILE    # first receiver found

Note for Intel and active_monitor Wi-Fi cards: AirDrop takes Wi-Fi and
internet down while the radio is up and restores them when the command ends.
Run sends from the machine itself, not over SSH.
EOF